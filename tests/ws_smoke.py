#!/usr/bin/env python3
"""标准 CDP 接口冒烟测试（纯标准库，配合 tests/mock_cdp.py 使用）。

验证 daemon 暴露的接口与浏览器调试端口完全一致（不多不少）、Bearer 鉴权、上游 WS 永不重连：
  - HTTP /json/version、/json/list、/json、/json/protocol、/、/json/new、
    /json/activate/<id>、/json/close/<id> 透明透传，URL 改写为 daemon 地址；
    旧的自定义接口（/status、/js、/targets 等）不存在（404）。
  - WS /devtools/browser/mock-uuid 与 /devtools/page/<targetId>：标准 CDP 消息收发、
    事件、大帧、ping/pong、多客户端并发、各自断开互不影响。
  - 上游 WS 连接数始终为 1（Mock.getConnCount），上游断开后 daemon 退出而不是重连。

用法（设置 CDP_DAEMON_TOKEN 时请求会自动带上 Authorization: Bearer）：
  mkdir -p tests/tmp
  printf '9987\\n/devtools/browser/mock-uuid\\n' > tests/tmp/DevToolsActivePort
  export CDP_DAEMON_TOKEN=testtoken123
  python tests/mock_cdp.py 9987 &
  CDP_DEVTOOLS_PORT_FILE=tests/tmp/DevToolsActivePort python python/cdp_daemon.py --port 9481 &
  python tests/ws_smoke.py 9481
"""
import base64
import hashlib
import http.client
import json
import os
import socket
import struct
import sys
import time

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_PATH = "/devtools/browser/mock-uuid"
AUTH_TOKEN = os.environ.get("CDP_DAEMON_TOKEN", "").strip()


def _with_auth(headers):
    h = dict(headers or {})
    if AUTH_TOKEN and not any(k.lower() == "authorization" for k in h):
        h["Authorization"] = f"Bearer {AUTH_TOKEN}"
    return h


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
        for k, v in _with_auth(headers).items():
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


def http_req(port, path, method="GET", body=None, headers=None, timeout=15):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        data = body.encode("utf-8") if isinstance(body, str) else body
        h = _with_auth(headers)
        if data is not None and "Content-Length" not in h:
            h["Content-Length"] = str(len(data))
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        raw = r.read()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, raw
    finally:
        conn.close()


def recv_until_id(c, wanted):
    events = []
    while True:
        m = c.recv_json()
        if m.get("id") == wanted:
            return m, events
        if "id" not in m:
            events.append(m)


def run(port):
    # ---------- HTTP：与浏览器调试端口一致 ----------
    st, _, b = http_req(port, "/json/version")
    assert st == 200, (st, b)
    ver = json.loads(b)
    assert ver["Browser"] == "MockEdge/1.0" and ver["Protocol-Version"] == "1.3", ver
    assert ver["User-Agent"] == "MockUA/1.0" and ver["V8-Version"] == "11.0", ver
    assert ver["webSocketDebuggerUrl"] == f"ws://127.0.0.1:{port}{WS_PATH}", ver
    assert "127.0.0.1:9987" not in b.decode(), ver

    for p in ("/json/list", "/json"):
        st, _, b = http_req(port, p)
        assert st == 200, (p, st, b)
        arr = json.loads(b)
        assert isinstance(arr, list) and len(arr) >= 1, arr
        t = arr[0]
        assert set(t.keys()) == {"id", "type", "title", "url",
                                 "webSocketDebuggerUrl", "devtoolsFrontendUrl"}, t
        assert t["id"] == "T1" and t["type"] == "page", t
        assert t["title"] == "Mock Page" and t["url"] == "https://mock.local/", t
        assert t["webSocketDebuggerUrl"] == f"ws://127.0.0.1:{port}/devtools/page/T1", t
        assert f"127.0.0.1:{port}/devtools/page/T1" in t["devtoolsFrontendUrl"], t
        assert "127.0.0.1:9987" not in json.dumps(t), t

    st, _, b = http_req(port, "/json/protocol")
    assert st == 200 and json.loads(b) == {"version": {"major": "1", "minor": "3"}}, (st, b)

    st, h, b = http_req(port, "/")
    assert st == 200 and "html" in h.get("content-type", ""), (st, h, b)
    assert b"Inspectable pages" in b, b
    assert f"http://127.0.0.1:{port}/json/list".encode() in b, b
    assert b"127.0.0.1:9987" not in b, b

    st, _, b = http_req(port, "/json/new?url=https://new.example/", method="PUT")
    assert st == 200, (st, b)
    nt = json.loads(b)
    assert nt["url"] == "https://new.example/", nt
    new_id = nt["id"]
    assert new_id != "T1", nt
    assert nt["webSocketDebuggerUrl"] == f"ws://127.0.0.1:{port}/devtools/page/{new_id}", nt
    st, _, b = http_req(port, f"/json/activate/{new_id}")
    assert st == 200 and b == b"Target activated", (st, b)
    st, _, b = http_req(port, f"/json/close/{new_id}")
    assert st == 200 and b == b"Target is closing", (st, b)
    st, _, b = http_req(port, "/json/list")
    assert new_id not in [t["id"] for t in json.loads(b)], b

    # 旧的私有接口全部不存在：同一路径在浏览器调试端口上就是 404
    for p in ("/status", "/js?expr=1", "/targets", "/cdp?method=Browser.getVersion",
              "/cookies", "/open?url=about:blank", "/quit"):
        st, _, b = http_req(port, p)
        assert st == 404, (p, st, b)
    st, _, b = http_req(port, "/nope")
    assert st == 404 and b == b"Unknown path: /nope", (st, b)

    # ---------- WS：browser 级端点 ----------
    c = WSClient("127.0.0.1", port, WS_PATH)
    c.send_text({"id": 900, "method": "Mock.getConnCount"})
    r = c.recv_json()
    base_conns = r["result"]["count"]
    assert base_conns >= 1, r
    c.send_text({"id": 1, "method": "Browser.getVersion"})
    r = c.recv_json()
    assert r == {"id": 1, "result": {"product": "MockEdge/1.0", "protocolVersion": "1.3"}}, r

    c.send_text({"id": 2, "method": "Target.attachToTarget",
                 "params": {"targetId": "T1", "flatten": True}})
    r = c.recv_json()
    assert r.get("id") == 2 and r["result"].get("sessionId"), r
    sid = r["result"]["sessionId"]

    c.send_text({"id": 3, "method": "Runtime.evaluate",
                 "params": {"expression": "__event__"}, "sessionId": sid})
    resp, events = recv_until_id(c, 3)
    assert any(e.get("method") == "Runtime.consoleAPICalled" and e.get("sessionId") == sid
               for e in events), events
    assert resp["result"]["result"]["value"] == 2 and resp.get("sessionId") == sid, resp

    big_expr = "1" + "+0" * 35000
    c.send_text({"id": 4, "method": "Runtime.evaluate",
                 "params": {"expression": big_expr}, "sessionId": sid})
    r, _ = recv_until_id(c, 4)
    assert r["result"]["result"]["value"] == 2, r
    c.send_text({"id": 5, "method": "Runtime.evaluate",
                 "params": {"expression": "__big__"}, "sessionId": sid})
    r, _ = recv_until_id(c, 5)
    assert len(r["result"]["result"]["value"]) == 70000, r

    c.send_frame(0x9, b"ping!")
    op, payload = c.recv()
    assert op == 0xA and payload == b"ping!", (op, payload)

    # 第二个 browser 客户端并发（不再有独占/409），两边 id 互不串号
    c2 = WSClient("127.0.0.1", port, WS_PATH)
    c2.send_text({"id": 1, "method": "Browser.getVersion"})
    r = c2.recv_json()
    assert r.get("id") == 1 and r["result"]["product"] == "MockEdge/1.0", r
    c.send_text({"id": 1, "method": "Browser.getVersion"})
    r = c.recv_json()
    assert r.get("id") == 1 and r["result"]["product"] == "MockEdge/1.0", r

    # ---------- WS：page 级端点（独立 session，主 session 不带 sessionId） ----------
    p1 = WSClient("127.0.0.1", port, "/devtools/page/T1")
    p1.send_text({"id": 1, "method": "Runtime.evaluate", "params": {"expression": "1+1"}})
    r = p1.recv_json()
    assert r.get("id") == 1 and r["result"]["result"]["value"] == 2, r
    assert "sessionId" not in r, r
    p1.send_text({"id": 2, "method": "Runtime.evaluate", "params": {"expression": "__event__"}})
    resp, events = recv_until_id(p1, 2)
    assert any(e.get("method") == "Runtime.consoleAPICalled" for e in events), events
    assert all("sessionId" not in e for e in events), events
    assert "sessionId" not in resp and resp["result"]["result"]["value"] == 2, resp
    p1.send_text({"id": 3, "method": "Runtime.evaluate", "params": {"expression": "__big__"}})
    r = p1.recv_json()
    assert r.get("id") == 3 and len(r["result"]["result"]["value"]) == 70000, r

    p2 = WSClient("127.0.0.1", port, "/devtools/page/T1")
    p2.send_text({"id": 1, "method": "Runtime.evaluate", "params": {"expression": "1+1"}})
    r = p2.recv_json()
    assert r.get("id") == 1 and r["result"]["result"]["value"] == 2, r
    p1.send_text({"id": 4, "method": "Runtime.evaluate", "params": {"expression": "1+1"}})
    r = p1.recv_json()
    assert r.get("id") == 4 and r["result"]["result"]["value"] == 2, r

    # 所有客户端共享同一条上游 WS：连接数始终不变（重连会 +1）
    c.send_text({"id": 90, "method": "Mock.getConnCount"})
    r = c.recv_json()
    assert r.get("id") == 90 and r["result"]["count"] == base_conns, (r, base_conns)

    # 客户端断开只清理自己的连接/session，不关上游、不重连
    p1.close()
    p2.close()
    c2.close()
    time.sleep(0.3)
    c3 = WSClient("127.0.0.1", port, WS_PATH)
    c3.send_text({"id": 1, "method": "Mock.getConnCount"})
    r = c3.recv_json()
    assert r.get("id") == 1 and r["result"]["count"] == base_conns, (r, base_conns)
    c3.send_text({"id": 2, "method": "Browser.getVersion"})
    r = c3.recv_json()
    assert r.get("id") == 2 and r["result"]["product"] == "MockEdge/1.0", r
    c3.close()

    # 非标准 WS 路径不存在（与浏览器一致：404）
    for bad in ("/", "/devtools/browser/wrong", "/devtools/page/T999"):
        try:
            WSClient("127.0.0.1", port, bad)
            raise AssertionError("should be rejected: " + bad)
        except ConnectionError as e:
            assert " 404 " in str(e) + " ", (bad, e)

    # 上游断开 → daemon 退出，永不重连
    c.send_text({"id": 99, "method": "Mock.closeUpstream"})
    deadline = time.time() + 8
    dead = False
    while time.time() < deadline:
        try:
            http_req(port, "/json/version", timeout=1)
            time.sleep(0.15)
        except Exception:  # noqa: BLE001
            dead = True
            break
    c.close()
    assert dead, "daemon should exit (never reconnect) after upstream ws closes"
    print(f"[ws_smoke] port {port}: OK")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("usage: python tests/ws_smoke.py <port>")
    run(int(sys.argv[1]))