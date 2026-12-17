#!/usr/bin/env python3
"""edge-cdp-daemon (Python 版, 零依赖, 单文件)

把一条已授权的 Edge / Chrome 调试 WebSocket 原样暴露为标准 CDP 接口，
不多不少，跟浏览器调试端口完全一致：
  - HTTP  /json/version、/json/list、/json、/json/protocol、/json/new、
          /json/activate/<id>、/json/close/<id>、/ 等接口：透明代理到浏览器
          调试端口，响应里的 WebSocket URL 改写为守护进程自己的地址；
  - WS    /devtools/browser/<uuid>、/devtools/page/<targetId>：标准 CDP
          WebSocket 端点，消息格式与定义与浏览器完全一致（支持多个客户端）。

特性：
  - 公开、匿名：不设 token、IP 白名单或任何鉴权；默认监听 0.0.0.0；
  - 与浏览器的 WebSocket 只在启动时连一次，永远不重连；上游断开即退出。

前置：
  edge://inspect -> Remote debugging -> 勾选 "Allow remote debugging for this browser instance"
  （勾选后浏览器会在 user-data-dir 写 DevToolsActivePort：第 1 行端口，第 2 行 /devtools/browser/<uuid>）

用法：
  python cdp_daemon.py
  python cdp_daemon.py --host 127.0.0.1 --port 9411
  curl "http://127.0.0.1:9411/json/version"

环境变量（命令行 flag 优先级高于环境变量）：
  CDP_DAEMON_HOST         监听地址，默认 0.0.0.0（--host）
  CDP_DAEMON_PORT         监听端口，默认 9411（--port）
  CDP_DEVTOOLS_PORT_FILE  DevToolsActivePort 文件路径，默认 Edge 稳定版默认目录
  CDP_CONNECT_TIMEOUT     握手等待人工确认的秒数，默认 0 = 永久等待（不超时）；>0 才限时
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
import select
import socket
import socketserver
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

# 本地代理会让 127.0.0.1 连接被转发出去
for _k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(_k, None)

DEFAULT_PORT_FILE = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
    "Microsoft", "Edge", "User Data", "DevToolsActivePort",
)


def _log(msg, stream=None):
    """Windows 重定向 stdout 时默认编码可能是 cp1252，中文日志不能把守护进程搞崩。"""
    stream = stream or sys.stdout
    try:
        stream.write(str(msg) + "\n")
        stream.flush()
    except Exception:  # noqa: BLE001
        try:
            buf = getattr(stream, "buffer", None)
            if buf is not None:
                buf.write((str(msg) + "\n").encode("utf-8", "replace"))
                buf.flush()
        except Exception:  # noqa: BLE001
            pass


def _log_err(msg):
    _log(msg, sys.stderr)


def _parse_connect_timeout(raw):
    """握手等待人工确认的超时（秒）。0 / 负数 / inf / forever / 留空 → None = 永久等待。"""
    s = (raw or "").strip().lower()
    if s in ("", "0", "inf", "infinity", "forever", "never", "none"):
        return None
    try:
        v = float(s)
    except ValueError:
        raise SystemExit(f"无效的 CDP_CONNECT_TIMEOUT: {raw!r}（秒数，0 或留空表示永久等待）")
    return v if v > 0 else None


def _parse_config(argv=None):
    p = argparse.ArgumentParser(
        prog="cdp_daemon.py",
        description="把已授权的 Edge/Chrome 调试 WebSocket 原样暴露为标准 CDP 接口（公开、匿名、从不重连）",
    )
    p.add_argument("--host", default=None,
                   help="监听地址（默认 0.0.0.0；覆盖 CDP_DAEMON_HOST）")
    p.add_argument("--port", type=int, default=None,
                   help="监听端口（默认 9411 或 CDP_DAEMON_PORT）")
    args = p.parse_args(argv)
    host = args.host.strip() if args.host is not None else (os.environ.get("CDP_DAEMON_HOST", "").strip() or "0.0.0.0")
    port = args.port if args.port is not None else int(os.environ.get("CDP_DAEMON_PORT", "9411"))
    if not (1 <= port <= 65535):
        p.error(f"无效端口: {port}")
    return {
        "port_file": os.environ.get("CDP_DEVTOOLS_PORT_FILE", DEFAULT_PORT_FILE),
        "host": host,
        "port": port,
        "connect_timeout": _parse_connect_timeout(os.environ.get("CDP_CONNECT_TIMEOUT")),
    }


PORT_FILE = os.environ.get("CDP_DEVTOOLS_PORT_FILE", DEFAULT_PORT_FILE)
LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = int(os.environ.get("CDP_DAEMON_PORT", "9411"))
BROWSER_PORT = 0
BROWSER_WS_PATH = ""
CONNECT_TIMEOUT = _parse_connect_timeout(os.environ.get("CDP_CONNECT_TIMEOUT"))
upstream = None

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WS:
    """极简 WebSocket 客户端（daemon → browser 上游）：只支持文本帧，够 CDP 用。"""

    def __init__(self, ws_url, timeout=30):
        rest = ws_url.split("://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port = hostport.rsplit(":", 1) if ":" in hostport else (hostport, "80")
        self.s = socket.create_connection((host, int(port)), timeout=timeout)
        self.buf = b""
        self.wlock = threading.Lock()
        key = base64.b64encode(os.urandom(16)).decode()
        # 注意：不能带 Origin 头，否则浏览器 403 拒绝
        req = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.s.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.s.recv(4096)
            if not chunk:
                raise ConnectionError("握手期间连接被关闭")
            head += chunk
        head, self.buf = head.split(b"\r\n\r\n", 1)
        status = head.split(b"\r\n")[0].decode("utf-8", "replace")
        if " 101 " not in status + " ":
            raise ConnectionError("握手失败: " + head.decode("utf-8", "replace")[:300])
        # 握手完成后取消读超时：连接可能长时间空闲，不能因 idle 被 drop
        self.s.settimeout(None)

    def _send_frame(self, opcode, payload=b""):
        data = payload
        n, mask = len(data), os.urandom(4)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        with self.wlock:
            self.s.sendall(head + mask + masked)

    def send_text(self, text):
        self._send_frame(0x1, text.encode())

    def send_pong(self, payload=b""):
        self._send_frame(0xA, payload)

    def _decode_frame(self):
        """从缓冲里切出一个完整帧；数据不够就返回 None（剩余字节保留在 self.buf）。"""
        b = self.buf
        if len(b) < 2:
            return None
        b1, b2 = b[0], b[1]
        fin, opcode, n = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
        idx = 2
        if n == 126:
            if len(b) < 4:
                return None
            n = struct.unpack(">H", b[2:4])[0]
            idx = 4
        elif n == 127:
            if len(b) < 10:
                return None
            n = struct.unpack(">Q", b[2:10])[0]
            idx = 10
        if len(b) < idx + n:
            return None
        payload = b[idx:idx + n]
        self.buf = b[idx + n:]
        return fin, opcode, payload

    def recv_text(self, timeout=None):
        """读取一条完整文本消息。timeout 秒内没读到则抛 TimeoutError，已缓存半帧不丢。"""
        parts = []
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            while True:
                fr = self._decode_frame()
                if fr is None:
                    break
                fin, opcode, payload = fr
                if opcode == 0x8:
                    raise ConnectionError("收到关闭帧")
                if opcode == 0x9:
                    try:
                        self.send_pong(payload)
                    except OSError:
                        pass
                    continue
                if opcode == 0xA:
                    continue
                if opcode in (0x0, 0x1, 0x2):
                    parts.append(payload)
                if fin:
                    return b"".join(parts).decode("utf-8", "replace")
            if deadline is None:
                chunk = self.s.recv(65536)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                r, _, _ = select.select([self.s], [], [], remaining)
                if not r:
                    raise TimeoutError()
                chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("连接已关闭")
            self.buf += chunk

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def _ws_parse_frame(buf):
    """从 buf 切出一个完整帧（客户端 → 服务端方向可能带 mask）。不完整返回 None。"""
    if len(buf) < 2:
        return None
    b1, b2 = buf[0], buf[1]
    fin, opcode, masked, n = b1 & 0x80, b1 & 0x0F, bool(b2 & 0x80), b2 & 0x7F
    idx = 2
    if n == 126:
        if len(buf) < 4:
            return None
        n = struct.unpack(">H", buf[2:4])[0]
        idx = 4
    elif n == 127:
        if len(buf) < 10:
            return None
        n = struct.unpack(">Q", buf[2:10])[0]
        idx = 10
    mask = None
    if masked:
        if len(buf) < idx + 4:
            return None
        mask = buf[idx:idx + 4]
        idx += 4
    if len(buf) < idx + n:
        return None
    payload = buf[idx:idx + n]
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return fin, opcode, payload, buf[idx + n:]


def _frame_bytes(opcode, payload=b""):
    n = len(payload)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack(">H", n)
    else:
        head += bytes([127]) + struct.pack(">Q", n)
    return head + payload


class WSConn:
    """下游 WS 客户端连接（服务端方向）：发 unmasked 帧（带写锁），收帧用 _ws_parse_frame 解 mask。"""

    def __init__(self, sock):
        self.sock = sock
        self.wlock = threading.Lock()
        self.closed = False

    def _send(self, opcode, payload=b""):
        data = _frame_bytes(opcode, payload)
        with self.wlock:
            if self.closed:
                return
            try:
                self.sock.sendall(data)
            except OSError:
                self.closed = True

    def send_text(self, text):
        self._send(0x1, text.encode("utf-8"))

    def send_pong(self, payload=b""):
        self._send(0xA, payload)

    def close(self, code=1000, reason=""):
        payload = struct.pack(">H", code) + reason.encode("utf-8")[:120]
        data = _frame_bytes(0x8, payload)
        with self.wlock:
            if self.closed:
                return
            self.closed = True
            try:
                self.sock.sendall(data)
            except OSError:
                pass
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class Client:
    """一个下游 CDP 客户端连接：browser 级（共享上游顶层通道）或 page 级（独占一个 session）。"""

    def __init__(self, wsconn, kind, main_session=None):
        self.wsconn = wsconn
        self.kind = kind  # "browser" | "page"
        self.main_session = main_session
        self.owned = set()  # 归属本客户端的 sessionId 集合
        self.closed = False

    def send_json(self, obj):
        if self.closed:
            return
        try:
            self.wsconn.send_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
        except Exception:  # noqa: BLE001
            pass


class Upstream:
    """唯一一条 daemon → browser 的已授权 WebSocket；把多个下游 CDP 客户端复用到这条连接上。
    上游断开就退出进程，永远不重连。"""

    def __init__(self, ws_url):
        self.ws = WS(ws_url, timeout=CONNECT_TIMEOUT)
        self.lock = threading.RLock()
        self.next_id = 0
        self.pending = {}
        self.clients = set()
        self.browser_clients = set()
        self.session_owner = {}
        self.closed = False
        threading.Thread(target=self._reader_loop, daemon=True).start()

    # ---------- 上游读取与分发 ----------
    def _reader_loop(self):
        try:
            while True:
                raw = self.ws.recv_text(None)
                self._on_upstream_text(raw)
        except Exception as e:  # noqa: BLE001
            self._dead(f"{type(e).__name__}: {e}")

    def _dead(self, why):
        if self.closed:
            return
        self.closed = True
        try:
            _log(f"[daemon] upstream closed: {why}; exiting (never reconnect)")
            with self.lock:
                clients = list(self.clients)
                self.clients.clear()
                self.browser_clients.clear()
            for c in clients:
                try:
                    c.wsconn.close(1011, "upstream closed")
                except Exception:  # noqa: BLE001
                    pass
            self.ws.close()
        finally:
            os._exit(1)

    def _write_ws(self, raw_text):
        if self.closed:
            return
        try:
            self.ws.send_text(raw_text)
        except Exception as e:  # noqa: BLE001
            self._dead(f"send failed: {type(e).__name__}: {e}")

    def send_fire(self, method, params=None):
        """发送内部 CDP 命令，不关心响应（例如 detachFromTarget）。"""
        with self.lock:
            if self.closed:
                return
            self.next_id += 1
            iid = self.next_id
            self.pending[iid] = {"internal": True, "event": None}
        self._write_ws(json.dumps({"id": iid, "method": method, "params": params or {}},
                                  ensure_ascii=False, separators=(",", ":")))

    def invoke(self, method, params=None, timeout=30.0):
        """发送内部 CDP 命令并等待响应（用于 /devtools/page/<id> 建立 session）。"""
        ev = threading.Event()
        entry = {"internal": True, "event": ev, "result": None, "error": None}
        with self.lock:
            if self.closed:
                raise ConnectionError("upstream closed")
            self.next_id += 1
            iid = self.next_id
            self.pending[iid] = entry
        self._write_ws(json.dumps({"id": iid, "method": method, "params": params or {}},
                                  ensure_ascii=False, separators=(",", ":")))
        if not ev.wait(timeout):
            with self.lock:
                self.pending.pop(iid, None)
            raise TimeoutError(f"{method} timeout")
        if entry["error"] is not None:
            raise RuntimeError(f"{method} -> {entry['error']}")
        return entry["result"] or {}

    def _register_session(self, sid, conn):
        self.session_owner[sid] = conn
        conn.owned.add(sid)

    def add_client(self, conn):
        with self.lock:
            self.clients.add(conn)
            if conn.kind == "browser":
                self.browser_clients.add(conn)

    def cleanup_client(self, conn):
        if conn.closed:
            return
        conn.closed = True
        with self.lock:
            self.clients.discard(conn)
            self.browser_clients.discard(conn)
            for iid in [i for i, p in self.pending.items() if p.get("conn") is conn]:
                self.pending.pop(iid, None)
            owned = [sid for sid, oc in self.session_owner.items() if oc is conn]
            for sid in owned:
                self.session_owner.pop(sid, None)
            conn.owned.clear()
        if not self.closed:
            for sid in owned:
                self.send_fire("Target.detachFromTarget", {"sessionId": sid})

    def _broadcast_browser(self, msg):
        with self.lock:
            targets = list(self.browser_clients)
        for c in targets:
            c.send_json(msg)

    def _on_upstream_text(self, raw):
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("id") is not None:
            with self.lock:
                p = self.pending.pop(msg["id"], None)
            if p is None:
                return
            if p.get("internal"):
                if p.get("event") is not None:
                    p["result"] = msg.get("result") or {}
                    p["error"] = msg.get("error")
                    p["event"].set()
                return
            conn = p["conn"]
            if conn is None or conn.closed:
                return
            out = dict(msg)
            out["id"] = p["orig_id"]
            if p.get("wrapped_main") and out.get("sessionId") == p["wrapped_main"]:
                out.pop("sessionId", None)
            if "error" not in msg:
                result = out.get("result")
                if isinstance(result, dict):
                    rsid = result.get("sessionId")
                    if isinstance(rsid, str):
                        with self.lock:
                            self._register_session(rsid, conn)
            conn.send_json(out)
            return

        # 事件（无 id）
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        sid = msg.get("sessionId")
        if sid is not None:
            with self.lock:
                owner = self.session_owner.get(sid)
                if method == "Target.attachedToTarget":
                    child = params.get("sessionId")
                    if isinstance(child, str) and owner is not None:
                        self._register_session(child, owner)
                elif method == "Target.detachedFromTarget":
                    child = params.get("sessionId")
                    if isinstance(child, str):
                        oc = self.session_owner.pop(child, None)
                        if oc is not None:
                            oc.owned.discard(child)
            if owner is not None:
                if owner.kind == "page" and sid == owner.main_session:
                    out = dict(msg)
                    out.pop("sessionId", None)
                    owner.send_json(out)
                else:
                    owner.send_json(msg)
            else:
                self._broadcast_browser(msg)
            return

        # 浏览器顶层事件（无 sessionId）
        with self.lock:
            if method == "Target.attachedToTarget":
                child = params.get("sessionId")
                if isinstance(child, str) and len(self.browser_clients) == 1:
                    self._register_session(child, next(iter(self.browser_clients)))
            elif method == "Target.detachedFromTarget":
                child = params.get("sessionId")
                if isinstance(child, str):
                    oc = self.session_owner.pop(child, None)
                    if oc is not None:
                        oc.owned.discard(child)
        self._broadcast_browser(msg)

    def handle_client_text(self, conn, raw):
        if conn.closed or self.closed:
            return
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("id") is None:
            # CDP 客户端不会发事件；原样透传（保持透明）
            self._write_ws(raw)
            return
        out = dict(msg)
        with self.lock:
            self.next_id += 1
            iid = self.next_id
            wrapped_main = None
            if conn.kind == "page" and out.get("sessionId") is None:
                wrapped_main = conn.main_session
                out["sessionId"] = wrapped_main
            out["id"] = iid
            self.pending[iid] = {"conn": conn, "orig_id": msg.get("id"), "wrapped_main": wrapped_main}
        self._write_ws(json.dumps(out, ensure_ascii=False, separators=(",", ":")))


class QuietHTTPServer(ThreadingHTTPServer):
    """短连接客户端提前断开（RST/管道关闭）属正常现象，吞掉这类 traceback 噪音。"""

    def server_bind(self):
        # HTTPServer.server_bind() calls socket.getfqdn(), which needs the "idna"
        # codec; PyInstaller onefile builds do not ship that codec, so binding
        # fails with LookupError. server_name is only informational here.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _plain(self, code, text):
        body = text.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass

    def _proxy_http(self):
        """透明代理到浏览器调试 HTTP 端口；仅把响应里的 WebSocket/调试 URL 改写到本机地址。"""
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else None
        headers = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in ("host", "connection", "proxy-connection", "keep-alive",
                      "transfer-encoding", "te", "trailer", "upgrade", "accept-encoding"):
                continue
            headers[k] = v
        headers["Host"] = f"127.0.0.1:{BROWSER_PORT}"
        conn = http.client.HTTPConnection("127.0.0.1", BROWSER_PORT, timeout=60)
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            status, reason, resp_headers = resp.status, resp.reason, resp.getheaders()
        except Exception as e:  # noqa: BLE001
            self._plain(502, f"upstream debug port error: {e}")
            return
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

        fallback_host = f"127.0.0.1:{LISTEN_PORT}"
        req_host = (self.headers.get("Host") or fallback_host).strip()
        rewritten = data
        for old in (f"127.0.0.1:{BROWSER_PORT}", f"localhost:{BROWSER_PORT}", f"[::1]:{BROWSER_PORT}"):
            old_b = old.encode()
            if old_b in rewritten:
                rewritten = rewritten.replace(old_b, req_host.encode("utf-8"))
        try:
            self.send_response_only(status, reason)
            for k, v in resp_headers:
                if k.lower() in ("transfer-encoding", "content-length", "connection", "keep-alive"):
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(rewritten)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(rewritten)
        except OSError:
            pass

    # ---- HTTP 方法：全部透明代理（浏览器调试端口有的接口这里都有，没有的也没有） ----
    def do_GET(self):
        if self.headers.get("Upgrade", "").strip().lower() == "websocket":
            return self.handle_ws()
        self._proxy_http()

    def do_HEAD(self):
        self._proxy_http()

    def do_POST(self):
        self._proxy_http()

    def do_PUT(self):
        self._proxy_http()

    def do_PATCH(self):
        self._proxy_http()

    def do_DELETE(self):
        self._proxy_http()

    def do_OPTIONS(self):
        self._proxy_http()

    # ---- WebSocket：标准 CDP 端点 ----
    def handle_ws(self):
        u = urlparse(self.path)
        key = self.headers.get("Sec-WebSocket-Key", "").strip()
        if not key:
            return self._plain(400, "missing Sec-WebSocket-Key")

        kind, main_session = None, None
        if u.path == BROWSER_WS_PATH:
            kind = "browser"
        elif u.path.startswith("/devtools/page/") and len(u.path) > len("/devtools/page/"):
            target_id = unquote(u.path[len("/devtools/page/"):])
            try:
                res = upstream.invoke("Target.attachToTarget",
                                      {"targetId": target_id, "flatten": True}, timeout=30.0)
                main_session = res.get("sessionId")
                if not isinstance(main_session, str) or not main_session:
                    raise RuntimeError("attachToTarget returned no sessionId")
            except Exception as e:  # noqa: BLE001
                return self._plain(404, f"no such target: {target_id} ({e})")
            kind = "page"
        else:
            return self._plain(404, "unknown websocket path")

        acc = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        conn = None
        try:
            self.wfile.write((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {acc}\r\n\r\n").encode())
            self.wfile.flush()
            self.close_connection = True
            conn = Client(WSConn(self.connection), kind, main_session)
            upstream.add_client(conn)
            if main_session:
                with upstream.lock:
                    upstream._register_session(main_session, conn)
            self._read_client_ws(conn)
        except Exception:  # noqa: BLE001
            pass
        finally:
            if conn is not None:
                upstream.cleanup_client(conn)

    def _read_client_ws(self, conn):
        parts = []
        buf = b""
        while not conn.closed:
            try:
                chunk = self.rfile.read1(65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while True:
                fr = _ws_parse_frame(buf)
                if fr is None:
                    break
                fin, opcode, payload, buf = fr
                if opcode == 0x8:
                    conn.wsconn.close(1000)
                    return
                if opcode == 0x9:
                    conn.wsconn.send_pong(payload)
                    continue
                if opcode == 0xA:
                    continue
                if opcode in (0x0, 0x1, 0x2):
                    parts.append(payload)
                    if fin:
                        raw = b"".join(parts).decode("utf-8", "replace")
                        parts.clear()
                        upstream.handle_client_text(conn, raw)


def main():
    global PORT_FILE, LISTEN_HOST, LISTEN_PORT, BROWSER_PORT, BROWSER_WS_PATH, CONNECT_TIMEOUT, upstream
    cfg = _parse_config()
    PORT_FILE = cfg["port_file"]
    LISTEN_HOST = cfg["host"]
    LISTEN_PORT = cfg["port"]
    CONNECT_TIMEOUT = cfg["connect_timeout"]

    try:
        with open(PORT_FILE, encoding="utf-8") as f:
            lines = [l.strip() for l in f.read().splitlines() if l.strip()]
        BROWSER_PORT = int(lines[0])
        BROWSER_WS_PATH = lines[1]
        if not BROWSER_WS_PATH.startswith("/"):
            raise ValueError("invalid websocket path")
    except Exception as e:  # noqa: BLE001
        _log_err(f"[daemon] cannot read DevToolsActivePort {PORT_FILE}: {e}")
        sys.exit(1)

    _log(f"[daemon] connecting ws://127.0.0.1:{BROWSER_PORT}{BROWSER_WS_PATH} ...")
    try:
        upstream = Upstream(f"ws://127.0.0.1:{BROWSER_PORT}{BROWSER_WS_PATH}")
    except Exception as e:  # noqa: BLE001
        _log_err(f"[daemon] connect failed: {type(e).__name__}: {e}")
        sys.exit(1)

    _log(
        f"[daemon] connected (never reconnects); listening http://{LISTEN_HOST}:{LISTEN_PORT} "
        "(public, anonymous)"
    )
    try:
        QuietHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()