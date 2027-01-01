#!/usr/bin/env python3
"""标准 CDP 接口冒烟测试（纯标准库，配合 tests/mock_cdp.py 使用）。

验证 daemon 暴露的接口与浏览器调试端口完全一致（不多不少）、Bearer 鉴权、上游 WS 永不重连：
  - HTTP /json/version、/json/list、/json、/json/protocol、/、/json/new、
    /json/activate/<id>、/json/close/<id> 透明透传，URL 改写为 daemon 地址；
    旧的自定义接口（/status、/js、/targets 等）不存在（404）。
  - WS /devtools/browser/mock-uuid 与 /devtools/page/<targetId>：标准 CDP 消息收发、
    事件、大帧、ping/pong、多客户端并发、各自断开互不影响。
  - 上游 WS 连接数始终为 1（Mock.getConnCount）；上游断开后：
    Python/Node 参考实现直接退出（默认，reconnect=False）；
    C++ 实现自动重连并继续服务（reconnect=True：下游收到 1011，重连后 upstream 连接数 +1）。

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


def raw_http(port, raw_bytes, timeout=5):
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.settimeout(timeout)
    try:
        s.sendall(raw_bytes)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        lines = head.decode("utf-8", "replace").split("\r\n")
        status_line = lines[0] if lines else ""
        parts = status_line.split(" ", 2)
        code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        hdrs = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        cl = int(hdrs.get("content-length", "0") or 0)
        while len(rest) < cl:
            chunk = s.recv(4096)
            if not chunk:
                break
            rest += chunk
        return code, hdrs, rest[:cl] if cl else rest
    finally:
        s.close()


def recv_until_id(c, wanted):
    events = []
    while True:
        m = c.recv_json()
        if m.get("id") == wanted:
            return m, events
        if "id" not in m:
            events.append(m)


def run(port, reconnect=False):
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
    assert st == 200 and "html" in h.get("content-type", "").lower(), (st, h, b)
    if "x-cdp-daemon-auth" in h:
        # Python/Node 参考实现仍注入鉴权 banner（C++ 已对齐浏览器空 body）
        if AUTH_TOKEN:
            assert h.get("x-cdp-daemon-auth") == "on", h
            assert b"Auth: ON" in b, b
        else:
            assert h.get("x-cdp-daemon-auth") == "off", h
            assert b"Auth: OFF" in b, b
        assert b"--token" in b and b"CDP_DAEMON_TOKEN" in b and b"Authorization: Bearer" in b, b
    else:
        # C++ 与 Chrome/Edge 一致：200 text/html; charset=UTF-8 空 body，无 daemon 自定义头
        assert h.get("content-type") == "text/html; charset=UTF-8" and b == b"", (st, h, b)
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
    st, h, b = http_req(port, "/nope")
    assert st == 404 and b == b"" and h.get("content-type") == "text/html", (st, h, b)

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


    # ---------- 安全门禁（HTTP + WS）：401 / 403 / 421 / 重复头 / 非法端口 ----------
    if AUTH_TOKEN:
        # 无 Authorization -> 401，且 GET / 的 401 响应体也提示 auth 开启及传参位置
        code, hdrs, body401 = raw_http(port, (
            f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
        ).encode())
        assert code == 401 and "bearer" in hdrs.get("www-authenticate", "").lower(), (code, hdrs)
        assert hdrs.get("x-cdp-daemon-auth") == "on", hdrs
        assert b"auth is ON" in body401 and b"Authorization: Bearer" in body401 and b"--token" in body401, body401
        # 错误 token -> 401
        code, _, _ = raw_http(port, (
            f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Authorization: Bearer wrong-token\r\nConnection: close\r\n\r\n"
        ).encode())
        assert code == 401, code
        # 带 Origin -> 403（即使 token 正确）
        code, _, _ = raw_http(port, (
            f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {AUTH_TOKEN}\r\nOrigin: https://evil.example\r\nConnection: close\r\n\r\n"
        ).encode())
        assert code == 403, code
        # 默认 0.0.0.0 模式下合法非回环 Host -> 200 且改写 webSocketDebuggerUrl
        code, _, b_lan = raw_http(port, (
            f"GET /json/version HTTP/1.1\r\nHost: 192.168.1.50:{port}\r\n"
            f"Authorization: Bearer {AUTH_TOKEN}\r\nConnection: close\r\n\r\n"
        ).encode())
        assert code == 200 and f"ws://192.168.1.50:{port}{WS_PATH}".encode() in b_lan, (code, b_lan)
        # IPv6 回环越界端口 [::1]:99999 -> 421
        code, _, _ = raw_http(port, (
            f"GET /json/version HTTP/1.1\r\nHost: [::1]:99999\r\n"
            f"Authorization: Bearer {AUTH_TOKEN}\r\nConnection: close\r\n\r\n"
        ).encode())
        assert code == 421, code
        # IPv6 合法回环 [::1]:<port> -> 200
        code, _, _ = raw_http(port, (
            f"GET /json/version HTTP/1.1\r\nHost: [::1]:{port}\r\n"
            f"Authorization: Bearer {AUTH_TOKEN}\r\nConnection: close\r\n\r\n"
        ).encode())
        assert code == 200, code
        # 重复 Host 头 -> 421
        code, _, _ = raw_http(port, (
            f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nHost: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {AUTH_TOKEN}\r\nConnection: close\r\n\r\n"
        ).encode())
        assert code == 421, code
        # 重复 Authorization 头 -> 401
        code, _, _ = raw_http(port, (
            f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {AUTH_TOKEN}\r\nAuthorization: Bearer {AUTH_TOKEN}\r\n"
            "Connection: close\r\n\r\n"
        ).encode())
        assert code == 401, code
        # WS 握手安全门禁：Origin -> 403, 无 token -> 401, 非回环 Host -> 421
        ws_key = base64.b64encode(os.urandom(16)).decode()
        code, _, _ = raw_http(port, (
            f"GET {WS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {AUTH_TOKEN}\r\nOrigin: https://evil.example\r\n\r\n"
        ).encode())
        assert code == 403, code
        code, _, _ = raw_http(port, (
            f"GET {WS_PATH} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode())
        assert code == 401, code
        code, _, _ = raw_http(port, (
            f"GET {WS_PATH} HTTP/1.1\r\nHost: [::1]:99999\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {AUTH_TOKEN}\r\n\r\n"
        ).encode())
        assert code == 421, code

    # ---------- HTTP body 限制（413 / 400）与 chunked 请求体转发 ----------
    code, _, _ = raw_http(port, (
        f"POST /json/echo HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        f"Authorization: Bearer {AUTH_TOKEN}\r\nContent-Length: 70000000\r\nConnection: close\r\n\r\n"
    ).encode())
    assert code == 413, code
    code, _, _ = raw_http(port, (
        f"POST /json/echo HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        f"Authorization: Bearer {AUTH_TOKEN}\r\nContent-Length: 3\r\nContent-Length: 3\r\n"
        "Connection: close\r\n\r\nabc"
    ).encode())
    assert code == 400, code
    # Chunked 请求体
    s_ch = socket.create_connection(("127.0.0.1", port), timeout=5)
    s_ch.settimeout(5)
    try:
        s_ch.sendall((
            f"POST /json/echo HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {AUTH_TOKEN}\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
            "5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
        ).encode())
        raw_resp = b""
        while True:
            ch = s_ch.recv(4096)
            if not ch:
                break
            raw_resp += ch
        _, _, ch_body = raw_resp.partition(b"\r\n\r\n")
        echo_obj = json.loads(ch_body.decode("utf-8"))
        assert echo_obj["body"] == "hello world" and echo_obj["len"] == 11, echo_obj
    finally:
        s_ch.close()

    # ---------- Browser.close 本地拦截（含无 id 绕过防护）与深层 JSON ----------
    c.send_text({"id": 500, "method": "Mock.resetStats"})
    recv_until_id(c, 500)
    c.send_text({"id": 501, "method": "Browser.close"})
    r, _ = recv_until_id(c, 501)
    assert r == {"id": 501, "result": {}}, r
    # 发送不带 id 的 Browser.close，不得绕过拦截
    c.send_text({"method": "Browser.close"})
    c.send_text({"id": 502, "method": "Mock.getState"})
    r, _ = recv_until_id(c, 502)
    assert r["result"]["browser_close_count"] == 0, r

    # 深层嵌套 JSON（>250 层，验证 C++ JSON 深度放宽）
    c.send_text({"id": 503, "method": "Mock.echoDeep", "params": {"depth": 260}})
    r, _ = recv_until_id(c, 503)
    node = r["result"]
    for _ in range(260):
        node = node["n"]
    assert node == {"leaf": "ok"}, node

    # ---------- 断开自动清理 BrowserContext & Session（含在途响应竞态） ----------
    cc = WSClient("127.0.0.1", port, WS_PATH)
    cc.send_text({"id": 1, "method": "Target.createBrowserContext"})
    r, _ = recv_until_id(cc, 1)
    cid1 = r["result"]["browserContextId"]
    cc.send_text({"id": 2, "method": "Target.attachToTarget",
                  "params": {"targetId": "T1", "flatten": True}})
    r, _ = recv_until_id(cc, 2)
    sid1 = r["result"]["sessionId"]
    cc.close()
    time.sleep(0.3)
    c.send_text({"id": 510, "method": "Mock.getState"})
    st_r, _ = recv_until_id(c, 510)
    assert cid1 not in st_r["result"]["contexts"], st_r
    assert sid1 not in st_r["result"]["sessions"], st_r
    base_contexts = set(st_r["result"]["contexts"])
    base_sessions = set(st_r["result"]["sessions"])

    # 在途 createBrowserContext & attachToTarget 期间客户端立即断开 -> 孤儿资源自动清理
    cc_race = WSClient("127.0.0.1", port, WS_PATH)
    cc_race.send_text({"id": 1, "method": "Target.createBrowserContext", "params": {"delay_ms": 250}})
    cc_race.send_text({"id": 2, "method": "Target.attachToTarget",
                       "params": {"targetId": "T1", "flatten": True, "delay_ms": 250}})
    time.sleep(0.05)
    cc_race.close()
    time.sleep(0.6)
    c.send_text({"id": 511, "method": "Mock.getState"})
    st_r, _ = recv_until_id(c, 511)
    assert set(st_r["result"]["contexts"]) == base_contexts, st_r
    # 确认与测试前基线一致，没有新增孤儿 session（兼容多 daemon 共享同一 mock_cdp.py 的 CI 场景）
    assert set(st_r["result"]["sessions"]) == base_sessions, st_r

    # ---------- 多 browser 客户端并发 Target.setAutoAttach 隔离与断开清理 ----------
    ca = WSClient("127.0.0.1", port, WS_PATH)
    cb = WSClient("127.0.0.1", port, WS_PATH)
    ca.send_text({"id": 1, "method": "Target.setAutoAttach",
                  "params": {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True}})
    recv_until_id(ca, 1)
    ca.send_text({"id": 2, "method": "Mock.triggerAutoAttach"})
    r_auto, evs_a = recv_until_id(ca, 2)
    auto_sid = r_auto["result"]["sessionId"]
    assert any(e.get("method") == "Target.attachedToTarget"
               and (e.get("params") or {}).get("sessionId") == auto_sid for e in evs_a), evs_a
    assert any(e.get("method") == "Runtime.consoleAPICalled"
               and e.get("sessionId") == auto_sid for e in evs_a), evs_a
    # cb 不应收到属于 ca 的 auto-attach 事件
    cb.send_text({"id": 9, "method": "Browser.getVersion"})
    r_b, evs_b = recv_until_id(cb, 9)
    assert r_b["result"]["product"] == "MockEdge/1.0", r_b
    assert not any(e.get("sessionId") == auto_sid for e in evs_b), evs_b
    ca.close()
    cb.close()
    time.sleep(0.3)
    c.send_text({"id": 512, "method": "Mock.getState"})
    st_r, _ = recv_until_id(c, 512)
    assert auto_sid not in st_r["result"]["sessions"], st_r

    # ---------- WS 协议错误：未知 opcode -> 1002，超限帧头(>128MB) -> 1009 ----------
    c_bad_op = WSClient("127.0.0.1", port, WS_PATH)
    c_bad_op.send_frame(0x3, b"bad")
    op, payload = c_bad_op.recv()
    assert op == 0x8 and len(payload) >= 2 and struct.unpack(">H", payload[:2])[0] == 1002, (op, payload)
    c_bad_op.close()

    c_big_hdr = WSClient("127.0.0.1", port, WS_PATH)
    # 仅发声称长度 128MB+1 的帧头，不实际发 128MB 载荷，服务端应立即返回 close 1009
    oversize_hdr = bytes([0x81, 0x80 | 127]) + struct.pack(">Q", 128 * 1024 * 1024 + 1) + b"\x00\x00\x00\x00"
    c_big_hdr.s.sendall(oversize_hdr)
    op, payload = c_big_hdr.recv()
    assert op == 0x8 and len(payload) >= 2 and struct.unpack(">H", payload[:2])[0] == 1009, (op, payload)
    c_big_hdr.close()

    if reconnect:
        # 上游断开 → cpp daemon 用 1011 关掉下游客户端，然后自动重连（进程不退出，upstream 连接数 +1）
        c.send_text({"id": 99, "method": "Mock.closeUpstream"})
        got_close = False
        try:
            for _ in range(10):
                op, payload = c.recv()
                if op == 0x8:
                    got_close = len(payload) >= 2 and struct.unpack(">H", payload[:2])[0] == 1011
                    break
        except Exception:  # noqa: BLE001
            pass
        c.close()
        assert got_close, "downstream client should be closed with 1011 when upstream drops"

        deadline = time.time() + 10
        conns_after = None
        while time.time() < deadline:
            try:
                nc = WSClient("127.0.0.1", port, WS_PATH)
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
                continue
            try:
                nc.send_text({"id": 1, "method": "Mock.getConnCount"})
                r, _ = recv_until_id(nc, 1)
                conns_after = r["result"]["count"]
            except Exception:  # noqa: BLE001
                conns_after = None
            finally:
                nc.close()
            if conns_after and conns_after > base_conns:
                break
            time.sleep(0.2)
        assert conns_after == base_conns + 1, (conns_after, base_conns)

        # 重连后服务正常：新客户端走一次标准 WS 往返
        nc = WSClient("127.0.0.1", port, WS_PATH)
        try:
            nc.send_text({"id": 2, "method": "Browser.getVersion"})
            r2, _ = recv_until_id(nc, 2)
            assert r2["result"]["product"] == "MockEdge/1.0", r2
        finally:
            nc.close()
        st, _, b = http_req(port, "/json/version")
        assert st == 200 and json.loads(b)["Browser"] == "MockEdge/1.0", (st, b)
    else:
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
        raise SystemExit("usage: python tests/ws_smoke.py <port> [--reconnect]")
    run(int(sys.argv[1]), reconnect="--reconnect" in sys.argv[2:])