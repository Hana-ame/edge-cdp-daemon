#!/usr/bin/env python3
"""本地假 CDP 服务，用来验证 Python / Node 两个守护进程，不必再触发 Edge 的确认弹窗。

同一端口同时模拟浏览器的调试 HTTP 接口（/json/version、/json/list、/json/new、
/json/activate、/json/close、/json/protocol、/）与浏览器级 WebSocket
（/devtools/browser/mock-uuid），并支持几个仅测试用的 Mock.* 方法。
"""
import base64
import hashlib
import json
import os
import re
import socket
import struct
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 9987
WS_PATH = "/devtools/browser/mock-uuid"
STATE_LOCK = threading.Lock()
STATE = {
    "targets": [{"targetId": "T1", "type": "page", "title": "Mock Page",
                 "url": "https://mock.local/",
                 "faviconUrl": "https://mock.local/favicon.ico",
                 "parentId": "P0"}],
    "seq": 1,
    "session_seq": 0,
    "sessions": {},
    "context_seq": 0,
    "contexts": set(),
    "conns": 0,
    "browser_close_count": 0,
    "activate_count": 0,
    "http_activate_count": 0,
    "last_create_target_params": None,
    "browser_version": None,
}
PNG = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c6360000002000100 05fe02fea7d4b0a90000000049454e44ae426082".replace(" ", "")
)).decode()


class MockHang(Exception):
    """测试用：不回复这条命令。"""


class MockError(Exception):
    """CDP 协议层错误响应的模拟。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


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


def send_frame(sock, opcode, data=b""):
    n = len(data)
    if n < 126:
        head = bytes([0x80 | opcode, n])
    elif n < 65536:
        head = bytes([0x80 | opcode, 126]) + struct.pack(">H", n)
    else:
        head = bytes([0x80 | opcode, 127]) + struct.pack(">Q", n)
    sock.sendall(head + data)


def send_text(sock, text):
    send_frame(sock, 0x1, text.encode("utf-8"))


def target_json(t):
    tid = t["targetId"]
    return {
        "id": tid,
        "type": t["type"],
        "title": t["title"],
        "url": t["url"],
        "webSocketDebuggerUrl": f"ws://127.0.0.1:{PORT}/devtools/page/{tid}",
        "devtoolsFrontendUrl": (
            f"devtools://devtools/bundled/inspector.html?ws=127.0.0.1:{PORT}/devtools/page/{tid}"
        ),
    }


def new_target(url, ttype="page"):
    STATE["seq"] += 1
    tid = f"T{STATE['seq']}"
    STATE["targets"].append({"targetId": tid, "type": ttype, "title": "New Tab", "url": url})
    return next(t for t in STATE["targets"] if t["targetId"] == tid)


def json_response(obj, status=200, ctype="application/json; charset=utf-8"):
    return status, ctype, json.dumps(obj, ensure_ascii=False).encode("utf-8")


def text_response(text, status=200, ctype="text/plain; charset=utf-8"):
    return status, ctype, text.encode("utf-8")


def handle_http(method, raw_path, headers, body):
    if os.environ.get("MOCK_HTTP_404") == "1":
        # Mimic Edge's edge://inspect remote-debugging channel: WebSocket only, HTTP always 404.
        return text_response("HTTP endpoints are disabled on this remote debugging channel", 404)
    host = headers.get("host", "")
    # 模拟真实 Chrome 调试端口的 Host 校验：只接受 localhost / IP 字面量
    if host and not re.match(r"^(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$", host):
        return text_response("Host header is specified and is not an IP address or localhost.", 403)
    u = urlparse(raw_path)
    path = u.path
    q = parse_qs(u.query)
    if path == "/json/version":
        return json_response({
            "Browser": "MockEdge/1.0",
            "Protocol-Version": "1.3",
            "User-Agent": "MockUA/1.0",
            "V8-Version": "11.0",
            "WebKit-Version": "537.36",
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{PORT}{WS_PATH}",
        })
    if path in ("/json", "/json/list"):
        return json_response([target_json(t) for t in STATE["targets"]])
    if path == "/json/protocol":
        return json_response({"version": {"major": "1", "minor": "3"}})
    if path == "/json/new":
        url = q.get("url", ["about:blank"])[0]
        return json_response(target_json(new_target(url)))
    if path.startswith("/json/activate/"):
        tid = path[len("/json/activate/"):]
        if any(t["targetId"] == tid for t in STATE["targets"]):
            with STATE_LOCK:
                STATE["http_activate_count"] += 1
            return text_response("Target activated")
        return text_response("No such target id: " + tid, 404)
    if path == "/json/echo":
        return json_response({"method": method, "len": len(body), "body": body.decode("utf-8", "replace")})
    if path.startswith("/json/close/"):
        tid = path[len("/json/close/"):]
        before = len(STATE["targets"])
        STATE["targets"] = [t for t in STATE["targets"] if t["targetId"] != tid]
        if len(STATE["targets"]) != before:
            return text_response("Target is closing")
        return text_response("No such target id: " + tid, 404)
    if path == "/":
        # Chrome/Edge: 200 text/html; charset=UTF-8 with an empty body.
        return 200, "text/html; charset=UTF-8", b""
    # Chrome/Edge unknown path: 404 text/html with an empty body.
    return 404, "text/html", b""


def handle(msg):
    m, p = msg.get("method"), msg.get("params", {}) or {}
    sid = msg.get("sessionId")
    # 模拟真实浏览器：session 绑定的标签被关掉或 detach 后，后续带该 session 的命令返回 -32001
    if sid is not None and STATE["sessions"].get(sid) not in {
            t["targetId"] for t in STATE["targets"]}:
        raise MockError(-32001, "Session with given id not found.")
    if m == "Browser.close":
        with STATE_LOCK:
            STATE["browser_close_count"] += 1
        return {}
    if m == "Target.activateTarget":
        if not any(t["targetId"] == p.get("targetId") for t in STATE["targets"]):
            raise MockError(-32000, "No target with given id")
        with STATE_LOCK:
            STATE["activate_count"] += 1
        return {}
    if m == "Page.bringToFront":
        with STATE_LOCK:
            STATE["activate_count"] += 1
        return {}
    if m == "Browser.getVersion":
        with STATE_LOCK:
            bv = STATE.get("browser_version")
        if bv:
            return dict(bv)
        return {"product": "MockEdge/1.0", "protocolVersion": "1.3"}
    if m == "Target.getTargets":
        return {"targetInfos": STATE["targets"]}
    if m == "Target.getTargetInfo":
        tid = p.get("targetId")
        for t in STATE["targets"]:
            if t["targetId"] == tid:
                return {"targetInfo": t}
        raise MockError(-32602, "No target with given id found")
    if m == "Target.createTarget":
        with STATE_LOCK:
            STATE["last_create_target_params"] = dict(p)
        ttype = "tab" if p.get("forTab") else "page"
        raw_url = p.get("url", "about:blank")
        # Mimic Chrome/Edge: tab targets report url "", and a raw query like
        # "url=https%3A..." (legacy /json/new?url= form) is an invalid URL -> about:blank.
        if ttype == "tab":
            turl = ""
        elif not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", raw_url):
            turl = "about:blank"
        else:
            turl = raw_url
        t = new_target(turl, ttype)
        return {"targetId": t["targetId"]}
    if m == "Target.createBrowserContext":
        delay_ms = p.get("delay_ms", 0)
        if isinstance(delay_ms, (int, float)) and delay_ms > 0:
            time.sleep(min(delay_ms, 5000) / 1000.0)
        with STATE_LOCK:
            STATE["context_seq"] += 1
            cid = f"CTX-{STATE['context_seq']}"
            STATE["contexts"].add(cid)
        return {"browserContextId": cid}
    if m == "Target.disposeBrowserContext":
        cid = p.get("browserContextId")
        with STATE_LOCK:
            STATE["contexts"].discard(cid)
        return {}
    if m == "Target.setAutoAttach":
        return {}
    if m == "Target.attachToTarget":
        tid = p.get("targetId", "?")
        delay_ms = p.get("delay_ms", 0)
        if isinstance(delay_ms, (int, float)) and delay_ms > 0:
            time.sleep(min(delay_ms, 5000) / 1000.0)
        if not any(t["targetId"] == tid for t in STATE["targets"]):
            raise MockError(-32000, "No target with given id")
        with STATE_LOCK:
            STATE["session_seq"] += 1
            new_sid = f"S-{tid}-{STATE['session_seq']}"
            STATE["sessions"][new_sid] = tid
        return {"sessionId": new_sid}
    if m == "Target.detachFromTarget":
        with STATE_LOCK:
            STATE["sessions"].pop(p.get("sessionId"), None)
        return {}
    if m == "Mock.getState":
        with STATE_LOCK:
            return {
                "browser_close_count": STATE["browser_close_count"],
                "activate_count": STATE["activate_count"],
                "http_activate_count": STATE["http_activate_count"],
                "last_create_target_params": STATE["last_create_target_params"],
                "sessions": sorted(STATE["sessions"].keys()),
                "contexts": sorted(STATE["contexts"]),
            }
    if m == "Mock.resetStats":
        with STATE_LOCK:
            STATE["browser_close_count"] = 0
            STATE["activate_count"] = 0
            STATE["http_activate_count"] = 0
            STATE["last_create_target_params"] = None
        return {}
    if m == "Mock.setBrowserVersion":
        with STATE_LOCK:
            STATE["browser_version"] = dict(p) if p else None
        return {}
    if m == "Mock.echoDeep":
        depth = int(p.get("depth", 250))
        obj = {"leaf": "ok"}
        for _ in range(depth):
            obj = {"n": obj}
        return obj
    if m == "Target.closeTarget":
        tid = p.get("targetId")
        found = any(t["targetId"] == tid for t in STATE["targets"])
        STATE["targets"] = [t for t in STATE["targets"] if t["targetId"] != tid]
        return {"success": found}
    if m == "Page.navigate":
        tid = STATE["sessions"].get(sid)
        for t in STATE["targets"]:
            if t["targetId"] == tid:
                t["url"] = p.get("url", "")
                t["title"] = "Navigated"
        return {}
    if m in ("Page.enable", "Runtime.enable", "Runtime.runIfWaitingForDebugger"):
        return {}
    if m == "Runtime.evaluate":
        e = p.get("expression", "")
        if e == "__hang__":  # 测试用：永不回复
            raise MockHang()
        if e == "__slow__":
            time.sleep(3)
            return {"result": {"type": "number", "value": 99}}
        if e == "__big__":  # 测试用：返回 >64KB 的字符串，验证大帧（127 长度）双向转发
            return {"result": {"type": "string", "value": "x" * 70000}}
        if e == "__close__":  # 测试用：关掉本 session 绑定的标签
            tid = STATE["sessions"].get(sid)
            STATE["targets"] = [t for t in STATE["targets"] if t["targetId"] != tid]
            return {"result": {"type": "undefined"}}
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


def serve_ws(sock, headers, leftover=b""):
    try:
        STATE["conns"] += 1
        print(f"[mock] ws connection #{STATE['conns']}", flush=True)
        key = headers.get("sec-websocket-key", "")
        acc = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                      "Connection: Upgrade\r\nSec-WebSocket-Accept: " + acc + "\r\n\r\n").encode())
        while True:
            op, data = recv_frame(sock)
            if op == 0x8:
                return
            if op == 0x9:
                send_frame(sock, 0xA, data)
                continue
            if op not in (0x1, 0x2):
                continue
            try:
                msg = json.loads(data)
            except ValueError:
                continue
            m = msg.get("method")
            if m == "Mock.closeUpstream":
                # 测试用：直接关闭这条上游 WS（python/node daemon 应退出；cpp daemon 应自动重连）
                try:
                    send_frame(sock, 0x8, struct.pack(">H", 1000))
                except OSError:
                    pass
                return
            if m == "Mock.getConnCount":
                out = {"id": msg["id"], "result": {"count": STATE["conns"]}}
                if msg.get("sessionId") is not None:
                    out["sessionId"] = msg.get("sessionId")
                send_text(sock, json.dumps(out))
                continue
            if m == "Mock.triggerAutoAttach":
                with STATE_LOCK:
                    STATE["session_seq"] += 1
                    auto_sid = f"S-AUTO-{STATE['session_seq']}"
                    STATE["sessions"][auto_sid] = "T1"
                send_text(sock, json.dumps({
                    "method": "Target.attachedToTarget",
                    "params": {"sessionId": auto_sid, "targetInfo": STATE["targets"][0]},
                }))
                send_text(sock, json.dumps({
                    "method": "Runtime.consoleAPICalled",
                    "sessionId": auto_sid,
                    "params": {"type": "auto", "args": []},
                }))
                out = {"id": msg["id"], "result": {"sessionId": auto_sid}}
                send_text(sock, json.dumps(out))
                continue
            if msg.get("id") is None:
                try:
                    handle(msg)
                except Exception:
                    pass
                continue
            if (m == "Runtime.evaluate"
                    and (msg.get("params") or {}).get("expression") == "__event__"):
                # 测试用：先推一条事件（无 id），再回正常响应，验证事件转发与顺序
                ev = {
                    "method": "Runtime.consoleAPICalled",
                    "params": {"type": "log", "args": []},
                }
                if msg.get("sessionId") is not None:
                    ev["sessionId"] = msg.get("sessionId")
                send_text(sock, json.dumps(ev))
            try:
                result = handle(msg)
                out = {"id": msg["id"], "result": result}
            except MockHang:
                continue
            except MockError as e:
                out = {"id": msg["id"], "error": {"code": e.code, "message": str(e)}}
            if msg.get("sessionId") is not None:
                out["sessionId"] = msg.get("sessionId")
            send_text(sock, json.dumps(out))
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass


def serve(sock):
    try:
        buf = b""
        while b"\r\n\r\n" not in buf:
            c = sock.recv(4096)
            if not c:
                return
            buf += c
        head, rest = buf.split(b"\r\n\r\n", 1)
        lines = head.decode("utf-8", "replace").split("\r\n")
        parts = lines[0].split(" ")
        method = parts[0] if parts else "GET"
        raw_path = parts[1] if len(parts) > 1 else "/"
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("upgrade", "").lower() == "websocket":
            serve_ws(sock, headers, rest)
            return
        length = int(headers.get("content-length", "0") or 0)
        body = rest
        while len(body) < length:
            c = sock.recv(min(65536, length - len(body)))
            if not c:
                break
            body += c
        body = body[:length]
        status, ctype, resp_body = handle_http(method, raw_path, headers, body)
        reason = {200: "OK", 403: "Forbidden", 404: "Not Found"}.get(status, "OK")
        out_body = b"" if method == "HEAD" else resp_body
        sock.sendall((
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {ctype}\r\n"
            f"Content-Length: {len(resp_body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode() + out_body)
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass


srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", PORT))
srv.listen(16)
print(f"[mock] http://127.0.0.1:{PORT}/json/version  ws://127.0.0.1:{PORT}{WS_PATH}", flush=True)
while True:
    c, _ = srv.accept()
    threading.Thread(target=serve, args=(c,), daemon=True).start()