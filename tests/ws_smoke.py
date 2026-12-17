#!/usr/bin/env python3
"""WebSocket 转发端点的冒烟测试（纯标准库，配合 tests/mock_cdp.py 使用）。

用法：
  mkdir -p tests/tmp
  printf '9987\\n/devtools/browser/mock-uuid\\n' > tests/tmp/DevToolsActivePort
  python tests/mock_cdp.py 9987 &
  CDP_DEVTOOLS_PORT_FILE=tests/tmp/DevToolsActivePort python python/cdp_daemon.py --port 9481 &
  CDP_DEVTOOLS_PORT_FILE=tests/tmp/DevToolsActivePort node node/cdp-daemon.mjs --port 9482 &
  python tests/ws_smoke.py 9481
  python tests/ws_smoke.py 9482
"""
import base64
import hashlib
import json
import os
import socket
import struct
import sys
import time
import urllib.error
import urllib.request

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WSClient:
    """最小 WS 客户端：握手、发 masked 帧、收帧（含分片拼接 / ping→pong / close）。"""

    def __init__(self, host, port, path="/", headers=None, timeout=10):
        self.s = socket.create_connection((host, port), timeout=timeout)
        self.s.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
        )
        for k, v in (headers or {}).items():
            req += f"{k}: {v}\r\n"
        req += "\r\n"
        self.s.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            c = self.s.recv(4096)
            if not c:
                break
            buf += c
        head, _, rest = buf.partition(b"\r\n\r\n")
        self.head = head.decode("utf-8", "replace")
        self.buf = rest
        status = self.head.split("\r\n")[0] if self.head else ""
        if " 101 " not in status + " ":
            self.s.close()
            raise ConnectionError("handshake failed: " + status)
        acc = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        assert ("sec-websocket-accept: " + acc).lower() in self.head.lower(), self.head

    def send_frame(self, op, payload=b""):
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | op])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send_text(self, obj):
        if not isinstance(obj, str):
            obj = json.dumps(obj)
        self.send_frame(0x1, obj.encode("utf-8"))

    def _read_exact(self, n):
        while len(self.buf) < n:
            c = self.s.recv(65536)
            if not c:
                raise ConnectionError("connection closed")
            self.buf += c
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _read_frame(self):
        b1, b2 = self._read_exact(2)
        fin, op, masked, n = b1 & 0x80, b1 & 0x0F, b2 & 0x80, b2 & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._read_exact(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._read_exact(8))[0]
        mask = self._read_exact(4) if masked else None
        payload = self._read_exact(n) if n else b""
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return bool(fin), op, payload

    def recv(self):
        parts = []
        while True:
            fin, op, payload = self._read_frame()
            if op == 0x9:
                self.send_frame(0xA, payload)
                continue
            if op in (0x8, 0xA):
                return op, payload
            parts.append(payload)
            if fin:
                return op, b"".join(parts)

    def recv_json(self):
        op, payload = self.recv()
        if op == 0x8:
            raise ConnectionError("server closed: " + repr(payload))
        return json.loads(payload.decode("utf-8"))

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def http_json(port, path, headers=None, timeout=30):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        try:
            obj = json.loads(body)
        except ValueError:
            obj = body
        return e.code, obj


def http_post_json(port, path, obj, headers=None, timeout=30):
    data = json.dumps(obj).encode("utf-8")
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        try:
            o = json.loads(body)
        except ValueError:
            o = body
        return e.code, o


def wait_not_borrowed(port, headers=None, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        _, obj = http_json(port, "/status", headers)
        if obj.get("borrowed") is False:
            return True
        time.sleep(0.1)
    return False


def run(port, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    ws_path = "/devtools/browser/edge-cdp-daemon" + (f"?token={token}" if token else "")

    st, obj = http_json(port, "/status", headers)
    assert st == 200 and obj["ok"] and obj.get("borrowed") is False, (st, obj)
    st, ver = http_json(port, "/json/version", headers)
    assert st == 200 and ver["webSocketDebuggerUrl"].startswith(f"ws://127.0.0.1:{port}/"), (st, ver)

    # GET /：入口说明，且列出的入口覆盖所有 HTTP 接口与 WS 转发端点
    st, idx = http_json(port, "/", headers)
    assert st == 200 and idx.get("ok") is True and idx.get("name") == "edge-cdp-daemon", (st, idx)
    assert idx["websocket"]["url"].startswith(f"ws://127.0.0.1:{port}/"), idx.get("websocket")
    listed = {e["path"] for e in idx["endpoints"]}
    for must in ("/", "/status", "/json/version", "/targets", "/use", "/session", "/open",
                 "/nav", "/js", "/cdp", "/shot", "/cookies", "/quit"):
        assert must in listed, (must, listed)

    # Python / Node 两版行为对齐的 HTTP 接口
    st, ts = http_json(port, "/targets?all=1", headers)
    assert st == 200 and ts["targets"] and "type" in ts["targets"][0] \
        and "attached" in ts["targets"][0], (st, ts)
    st, s = http_json(port, "/session", headers)
    assert st == 200 and s.get("session") and s.get("target"), (st, s)
    st, ck = http_json(port, "/cookies?full=1", headers)
    assert st == 200 and isinstance(ck.get("cookies"), list) and ck.get("total") == 3, (st, ck)
    st, r = http_json(port, "/cdp?method=Browser.getVersion", headers)
    assert st == 200 and r.get("ok") and r["result"]["product"] == "MockEdge/1.0", (st, r)
    st, r = http_post_json(port, "/cdp", {"method": "Browser.getVersion"}, headers)
    assert st == 200 and r.get("ok") and r["result"]["product"] == "MockEdge/1.0", (st, r)
    st, r = http_post_json(port, "/js", {"expr": "1"}, headers)
    assert st == 200 and r.get("ok") and r.get("value") == 2, (st, r)

    # 先让守护进程建一个自己的 session（验证借出前会 detach，收回后能自动重新 attach）
    st, js = http_json(port, "/js?expr=1", headers)
    assert st == 200 and js["ok"], (st, js)

    c = WSClient("127.0.0.1", port, ws_path, headers=headers)
    c.send_text({"id": 1, "method": "Browser.getVersion"})
    r = c.recv_json()
    assert r.get("id") == 1 and r["result"]["product"] == "MockEdge/1.0", r

    c.send_text({"id": 2, "method": "Target.attachToTarget",
                 "params": {"targetId": "T1", "flatten": True}})
    r = c.recv_json()
    sid = r["result"]["sessionId"]
    assert r.get("id") == 2 and sid == "S-T1", r

    # 事件（无 id）与响应顺序转发
    c.send_text({"id": 3, "method": "Runtime.evaluate",
                 "params": {"expression": "__event__"}, "sessionId": sid})
    got_event, resp = None, None
    while resp is None:
        m = c.recv_json()
        if "id" not in m:
            got_event = m
        elif m.get("id") == 3:
            resp = m
    assert got_event and got_event.get("method") == "Runtime.consoleAPICalled" \
        and got_event.get("sessionId") == sid, got_event
    assert resp["result"]["result"]["value"] == 2, resp

    # 大消息双向：70KB 表达式（客户端→上游）与 70KB 返回值（上游→客户端）
    big_expr = "1" + "+0" * 35000
    c.send_text({"id": 4, "method": "Runtime.evaluate",
                 "params": {"expression": big_expr}, "sessionId": sid})
    assert c.recv_json().get("id") == 4
    c.send_text({"id": 5, "method": "Runtime.evaluate",
                 "params": {"expression": "__big__"}, "sessionId": sid})
    r = c.recv_json()
    assert r.get("id") == 5 and len(r["result"]["result"]["value"]) == 70000, r

    # ping → pong
    c.send_frame(0x9, b"ping!")
    op, payload = c.recv()
    assert op == 0xA and payload == b"ping!", (op, payload)

    # 独占期间：HTTP 命令 409，/status、/json/version 仍可用；第二个 WS 客户端被拒 409
    st, js = http_json(port, "/js?expr=1", headers)
    assert st == 409, (st, js)
    st, obj = http_json(port, "/status", headers)
    assert st == 200 and obj.get("borrowed") is True, (st, obj)
    st, ver = http_json(port, "/json/version", headers)
    assert st == 200, (st, ver)
    st, idx2 = http_json(port, "/", headers)
    assert st == 200 and idx2.get("ok") is True and idx2.get("state") == "up", (st, idx2)
    try:
        WSClient("127.0.0.1", port, ws_path, headers=headers)
        raise AssertionError("second ws client should be rejected with 409")
    except ConnectionError as e:
        assert " 409 " in str(e) + " ", e

    # 客户端断开 → 借用结束，HTTP 恢复，上游 WS 不断（重连会再弹 Edge 确认）
    c.close()
    assert wait_not_borrowed(port, headers), "borrow should end after ws client closes"
    st, js = http_json(port, "/js?expr=1", headers)
    assert st == 200 and js["ok"], (st, js)

    # 粗暴断开（直接关 socket）也应恢复
    c2 = WSClient("127.0.0.1", port, ws_path, headers=headers)
    c2.send_text({"id": 1, "method": "Browser.getVersion"})
    assert c2.recv_json().get("id") == 1
    c2.close()
    assert wait_not_borrowed(port, headers), "borrow should end after abrupt ws close"
    st, js = http_json(port, "/js?expr=1", headers)
    assert st == 200 and js["ok"], (st, js)
    print(f"[ws_smoke] port {port}: OK")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("usage: python tests/ws_smoke.py <port> [token]")
    run(int(sys.argv[1]), sys.argv[2] if len(sys.argv) > 2 else None)