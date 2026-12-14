#!/usr/bin/env python3
"""本地假 CDP 服务，用来验证 Python / Node 两个守护进程，不必再触发 Edge 的确认弹窗。"""
import base64
import hashlib
import json
import os
import struct
import sys
import threading

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 9987
STATE = {"targets": [{"targetId": "T1", "type": "page", "title": "Mock Page",
                      "url": "https://mock.local/"}], "seq": 1}
PNG = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000002000100 05fe02fea7d4b0a90000000049454e44ae426082".replace(" ", "")
)).decode()


def read_exact(sock, n):
    buf = b""
    while len(buf) < n:
        c = sock.recv(n - len(buf))
        if not c:
            raise ConnectionError
        buf += c
    return buf


def recv_frame(sock):
    b1, b2 = read_exact(sock, 2)
    op, n = b1 & 0x0F, b2 & 0x7F
    if n == 126:
        n = struct.unpack(">H", read_exact(sock, 2))[0]
    elif n == 127:
        n = struct.unpack(">Q", read_exact(sock, 8))[0]
    mask = read_exact(sock, 4) if b2 & 0x80 else b"\0\0\0\0"
    data = read_exact(sock, n) if n else b""
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return op, data


def send_text(sock, text):
    data = text.encode()
    n = len(data)
    if n < 126:
        head = bytes([0x81, n])
    elif n < 65536:
        head = bytes([0x81, 126]) + struct.pack(">H", n)
    else:
        head = bytes([0x81, 127]) + struct.pack(">Q", n)
    sock.sendall(head + data)


def handle(msg):
    m, p = msg.get("method"), msg.get("params", {}) or {}
    if m == "Browser.getVersion":
        return {"product": "MockEdge/1.0", "protocolVersion": "1.3"}
    if m == "Target.getTargets":
        return {"targetInfos": STATE["targets"]}
    if m == "Target.createTarget":
        STATE["seq"] += 1
        tid = f"T{STATE['seq']}"
        STATE["targets"].append({"targetId": tid, "type": "page", "title": "New Tab",
                                 "url": "about:blank"})
        return {"targetId": tid}
    if m == "Target.attachToTarget":
        return {"sessionId": "S-" + p.get("targetId", "?")}
    if m in ("Page.enable", "Runtime.enable", "Page.navigate"):
        if m == "Page.navigate":
            STATE["targets"][-1]["url"] = p.get("url", "")
            STATE["targets"][-1]["title"] = "Navigated"
        return {}
    if m == "Runtime.evaluate":
        e = p.get("expression", "")
        if e == "document.readyState":
            return {"result": {"type": "string", "value": "complete"}}
        if e.startswith("JSON.stringify"):
            return {"result": {"type": "string", "value": json.dumps(
                {"url": "https://mock.local/", "title": "Mock Page", "chars": 12,
                 "text": "hello mock"})}}
        return {"result": {"type": "number", "value": 2}}
    if m == "Page.captureScreenshot":
        return {"data": PNG}
    if m == "Storage.getCookies":
        return {"cookies": [{"domain": ".a.com"}, {"domain": ".a.com"},
                            {"domain": "b.org"}]}
    return {}


def serve(sock):
    try:
        req = b""
        while b"\r\n\r\n" not in req:
            req += sock.recv(4096)
        key = ""
        for line in req.decode("utf-8", "replace").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        acc = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                      "Connection: Upgrade\r\nSec-WebSocket-Accept: " + acc + "\r\n\r\n").encode())
        while True:
            op, data = recv_frame(sock)
            if op == 0x8:
                return
            if op not in (0x1, 0x2):
                continue
            msg = json.loads(data)
            res = handle(msg)
            send_text(sock, json.dumps({"id": msg["id"], "result": res}))
    except Exception:  # noqa: BLE001
        pass
    finally:
        sock.close()


srv = __import__("socket").socket()
srv.setsockopt(__import__("socket").SOL_SOCKET, __import__("socket").SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", PORT))
srv.listen(8)
print(f"[mock] ws://127.0.0.1:{PORT}/devtools/browser/mock-uuid", flush=True)
while True:
    c, _ = srv.accept()
    threading.Thread(target=serve, args=(c,), daemon=True).start()
