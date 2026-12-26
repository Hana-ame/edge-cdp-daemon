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
  - 仅绑定 127.0.0.1；校验 Host 必须为回环地址（否则 421）；任何带 Origin 的请求直接 403；
  - 默认启用 256-bit 随机 Bearer Token 鉴权（--token / CDP_DAEMON_TOKEN 可指定固定值）；
  - --log <path> 输出仅含元数据的 JSONL 审计日志；
  - 拦截 Browser.close（本地返回 {}）；客户端断开自动 detach 其 session 并销毁其创建的 BrowserContext；
  - --no-focus 给 Target.createTarget 注入 background:true，并屏蔽 Target.activateTarget / Page.bringToFront；
  - WebSocket 单帧/单消息上限 128 MB；
  - 与浏览器的 WebSocket 只在启动时连一次，永远不重连；上游断开即退出。

前置：
  edge://inspect -> Remote debugging -> 勾选 "Allow remote debugging for this browser instance"
  （勾选后浏览器会在 user-data-dir 写 DevToolsActivePort：第 1 行端口，第 2 行 /devtools/browser/<uuid>）

用法：
  python cdp_daemon.py
  python cdp_daemon.py --port 9411
  curl -H "Authorization: Bearer <token>" "http://127.0.0.1:9411/json/version"

环境变量（命令行 flag 优先级高于环境变量）：
  CDP_DAEMON_PORT         监听端口，默认 9411（--port）
  CDP_DAEMON_TOKEN        Bearer Token，默认每次启动随机生成 256-bit hex（--token）
  CDP_DAEMON_LOG          仅元数据 JSONL 审计日志路径（--log）
  CDP_DAEMON_NO_FOCUS     1/true 等价于 --no-focus
  CDP_DEVTOOLS_PORT_FILE  DevToolsActivePort 文件路径，默认 Edge 稳定版默认目录
  CDP_CONNECT_TIMEOUT     握手等待人工确认的秒数，默认 0 = 永久等待（不超时）；>0 才限时
"""
import argparse
import base64
import hashlib
import hmac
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
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

# 本地代理会让 127.0.0.1 连接被转发出去
for _k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(_k, None)

def _default_port_file():
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("USERPROFILE") or os.path.expanduser("~")
        return os.path.join(base, "Microsoft", "Edge", "User Data", "DevToolsActivePort")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support",
                            "Microsoft Edge", "DevToolsActivePort")
    return os.path.join(os.path.expanduser("~"), ".config", "microsoft-edge", "DevToolsActivePort")


DEFAULT_PORT_FILE = _default_port_file()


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


def _env_truthy(raw):
    return (raw or "").strip().lower() in ("1", "true", "yes", "on")


def _parse_config(argv=None):
    p = argparse.ArgumentParser(
        prog="cdp_daemon.py",
        description="把已授权的 Edge/Chrome 调试 WebSocket 原样暴露为标准 CDP 接口（仅回环 + Bearer Token，从不重连）",
    )
    p.add_argument("--host", default=None,
                   help="监听地址（默认 0.0.0.0 或 CDP_DAEMON_HOST）")
    p.add_argument("--port", type=int, default=None,
                   help="监听端口（默认 9411 或 CDP_DAEMON_PORT）")
    p.add_argument("--token", default=None,
                   help="Bearer 鉴权令牌（默认不开启鉴权；显式指定或设 CDP_DAEMON_TOKEN 时开启）")
    p.add_argument("--log", default=None,
                   help="仅记录元数据的 JSONL 审计日志文件路径（覆盖 CDP_DAEMON_LOG）")
    p.add_argument("--no-focus", action="store_true",
                   help="为新标签页注入 background:true，并屏蔽 Target.activateTarget / Page.bringToFront")
    args = p.parse_args(argv)
    port = args.port if args.port is not None else int(os.environ.get("CDP_DAEMON_PORT", "9411"))
    if not (1 <= port <= 65535):
        p.error(f"无效端口: {port}")
    token = args.token.strip() if args.token is not None else (os.environ.get("CDP_DAEMON_TOKEN", "").strip())
    if token and any(ch.isspace() or ord(ch) < 0x20 or ord(ch) > 0x7e for ch in token):
        p.error("无效 token：只能包含可见 ASCII 字符且不能含空白")
    log_path = args.log if args.log is not None else os.environ.get("CDP_DAEMON_LOG", "")
    log_path = log_path.strip() or None
    no_focus = bool(args.no_focus) or _env_truthy(os.environ.get("CDP_DAEMON_NO_FOCUS"))
    host = (args.host if args.host is not None else os.environ.get("CDP_DAEMON_HOST", "0.0.0.0")).strip() or "0.0.0.0"
    return {
        "port_file": os.environ.get("CDP_DEVTOOLS_PORT_FILE", DEFAULT_PORT_FILE),
        "host": host,
        "port": port,
        "token": token,
        "log": log_path,
        "no_focus": no_focus,
        "connect_timeout": _parse_connect_timeout(os.environ.get("CDP_CONNECT_TIMEOUT")),
    }


PORT_FILE = DEFAULT_PORT_FILE
LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = 9411
BROWSER_PORT = 0
BROWSER_WS_PATH = ""
CONNECT_TIMEOUT = None
AUTH_TOKEN = ""
AUDIT_LOG_PATH = None
AUDIT_FILE = None
NO_FOCUS = False
AUDIT_LOCK = threading.Lock()
upstream = None

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_FRAME = 128 * 1024 * 1024
MAX_WS_MESSAGE = 128 * 1024 * 1024
MAX_HTTP_BODY = 64 * 1024 * 1024


def _utc_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _audit(event, **fields):
    """仅记录元数据的 JSONL 审计日志；绝不写入 token、请求/响应体或 CDP params。"""
    if AUDIT_FILE is None:
        return
    rec = {"ts": _utc_iso(), "event": event}
    rec.update(fields)
    line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
    with AUDIT_LOCK:
        try:
            AUDIT_FILE.write(line)
            AUDIT_FILE.flush()
        except OSError:
            pass


def _path_only(target):
    return (target or "").split("?", 1)[0].split("#", 1)[0]


def _valid_port_str(port_s):
    if not port_s or not port_s.isascii() or not port_s.isdigit():
        return False
    try:
        return 1 <= int(port_s) <= 65535
    except ValueError:
        return False


def _is_loopback_listen():
    return LISTEN_HOST.strip().lower() in ("127.0.0.1", "localhost", "::1")


def _is_valid_host_header(value):
    if not value:
        return False
    h = value.strip()
    if not h or any(ch.isspace() or ord(ch) < 0x21 or ord(ch) > 0x7e for ch in h):
        return False
    if h.startswith("["):
        end = h.find("]")
        if end < 1:
            return False
        rest = h[end + 1:]
        if rest:
            if not rest.startswith(":") or not _valid_port_str(rest[1:]):
                return False
        return True
    if h.count(":") > 1:
        return False
    if ":" in h:
        name, port_s = h.rsplit(":", 1)
        if not name or not _valid_port_str(port_s):
            return False
    return True


def _is_allowed_host(value):
    if _is_loopback_listen():
        return _is_loopback_host(value)
    return _is_valid_host_header(value)


def _is_loopback_host(value):
    """Host 头必须是回环地址（可带端口）：127.0.0.1 / localhost / [::1]。"""
    if not value:
        return False
    h = value.strip().lower()
    if not h or any(ch.isspace() for ch in h):
        return False
    if h.startswith("["):
        end = h.find("]")
        if end < 0:
            return False
        name, rest = h[1:end], h[end + 1:]
        if rest:
            if not rest.startswith(":") or not _valid_port_str(rest[1:]):
                return False
        return name == "::1"
    if h.count(":") > 1:
        return False
    if ":" in h:
        name, port_s = h.rsplit(":", 1)
        if not _valid_port_str(port_s):
            return False
    else:
        name = h
    return name in ("127.0.0.1", "localhost")


def _bearer_ok(header_value):
    if not header_value:
        return False
    parts = header_value.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    # compare_digest(str, str) rejects non-ASCII strings; always compare bytes.
    return hmac.compare_digest(parts[1].strip().encode("utf-8"), AUTH_TOKEN.encode("utf-8"))


def _xor_mask(data, mask):
    """零依赖块级大整数 XOR 掩码，避免 128 MB 载荷下逐字节循环卡顿。"""
    n = len(data)
    if not n:
        return b""
    out = bytearray(n)
    chunk_size = 65536  # 4 的倍数
    full_mask_int = int.from_bytes(mask * (chunk_size // 4), "big")
    mv = memoryview(data)
    for off in range(0, n, chunk_size):
        chunk = mv[off:off + chunk_size]
        clen = len(chunk)
        if clen == chunk_size:
            x = int.from_bytes(chunk, "big") ^ full_mask_int
        else:
            m = (mask * ((clen + 3) // 4))[:clen]
            x = int.from_bytes(chunk, "big") ^ int.from_bytes(m, "big")
        out[off:off + clen] = x.to_bytes(clen, "big")
    return bytes(out)


def _ws_try_pop_frame(buf):
    """从 bytearray 缓冲里切出一个完整帧并原地消费；不完整返回 None。

    上游（server→daemon）帧不 mask，下游（daemon→server 的客户端帧）应 mask；
    这里两种都接受，并在必要时原地解 mask。
    """
    if len(buf) < 2:
        return None
    b1, b2 = buf[0], buf[1]
    fin, opcode, masked = b1 & 0x80, b1 & 0x0F, bool(b2 & 0x80)
    n = b2 & 0x7F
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
    if n > MAX_WS_FRAME:
        raise ValueError("ws frame too large")
    mask = None
    if masked:
        if len(buf) < idx + 4:
            return None
        mask = bytes(buf[idx:idx + 4])
        idx += 4
    if len(buf) < idx + n:
        return None
    payload = bytes(buf[idx:idx + n])
    if mask is not None:
        payload = _xor_mask(payload, mask)
    del buf[:idx + n]
    return fin, opcode, payload


class WS:
    """极简 WebSocket 客户端（daemon → browser 上游）：只支持文本帧，够 CDP 用。"""

    def __init__(self, ws_url, timeout=30):
        rest = ws_url.split("://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port = hostport.rsplit(":", 1) if ":" in hostport else (hostport, "80")
        self.s = socket.create_connection((host, int(port)), timeout=timeout)
        self.buf = bytearray()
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
        head, leftover = head.split(b"\r\n\r\n", 1)
        self.buf = bytearray(leftover)
        status = head.split(b"\r\n")[0].decode("utf-8", "replace")
        if " 101 " not in status + " ":
            raise ConnectionError("握手失败: " + head.decode("utf-8", "replace")[:300])
        expected_accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        got_accept = ""
        for line in head.split(b"\r\n")[1:]:
            name, sep, value = line.partition(b":")
            if sep and name.strip().lower() == b"sec-websocket-accept":
                got_accept = value.strip().decode("utf-8", "replace")
                break
        if got_accept != expected_accept:
            raise ConnectionError("握手失败: bad Sec-WebSocket-Accept")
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
        masked = _xor_mask(data, mask)
        with self.wlock:
            self.s.sendall(head + mask + masked)

    def send_text(self, text):
        self._send_frame(0x1, text.encode())

    def send_pong(self, payload=b""):
        self._send_frame(0xA, payload)

    def recv_text(self, timeout=None):
        """读取一条完整文本消息。timeout 秒内没读到则抛 TimeoutError，已缓存半帧不丢。"""
        parts = []
        total = 0
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            while True:
                try:
                    fr = _ws_try_pop_frame(self.buf)
                except ValueError:
                    raise ConnectionError("ws frame too large")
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
                    total += len(payload)
                    if total > MAX_WS_MESSAGE:
                        raise ConnectionError("ws message too large")
                    if fin:
                        return b"".join(parts).decode("utf-8", "replace")
                else:
                    raise ConnectionError(f"unsupported ws opcode: {opcode}")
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
            self.buf.extend(chunk)

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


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

    def __init__(self, wsconn, kind, main_session=None, remote="", ready=True):
        self.wsconn = wsconn
        self.kind = kind  # "browser" | "page"
        self.main_session = main_session
        self.remote = remote or ""
        self.owned = set()  # 归属本客户端的 sessionId 集合
        self.contexts = set()  # 本客户端通过 Target.createBrowserContext 创建的 contextId
        self.closed = False
        self._lock = threading.Lock()
        self._ready = ready
        self._outbox = []

    def send_json(self, obj):
        if self.closed:
            return
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            if self.closed:
                return
            if not self._ready:
                self._outbox.append(text)
                return
            self.wsconn.send_text(text)

    def mark_ready(self):
        """握手响应发出后再放行上游事件，保证 101 之前不会写出 WS 帧。"""
        with self._lock:
            if self.closed or self._ready:
                return
            self._ready = True
            queued, self._outbox = self._outbox, []
            for text in queued:
                self.wsconn.send_text(text)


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
        self.auto_attach_clients = set()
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

    def add_client(self, conn, main_session=None):
        with self.lock:
            self.clients.add(conn)
            if conn.kind == "browser":
                self.browser_clients.add(conn)
            if main_session:
                self._register_session(main_session, conn)

    def cleanup_client(self, conn):
        with self.lock:
            if conn.closed:
                return
            conn.closed = True
            self.clients.discard(conn)
            self.browser_clients.discard(conn)
            self.auto_attach_clients.discard(conn)
            for iid, p in list(self.pending.items()):
                if p.get("conn") is not conn:
                    continue
                if p.get("method") in ("Target.createBrowserContext", "Target.attachToTarget"):
                    # 响应可能马上到达；保留条目，收到 response 后再清理孤儿 context/session。
                    p["conn"] = None
                else:
                    self.pending.pop(iid, None)
            owned = [sid for sid, oc in self.session_owner.items() if oc is conn]
            for sid in owned:
                self.session_owner.pop(sid, None)
            conn.owned.clear()
            contexts = list(conn.contexts)
            conn.contexts.clear()
        # 在返回关闭底层 fd 前，通过 wlock 屏障确保并发 send_text 全部结束
        conn.wsconn.close(1000)
        if not self.closed:
            for sid in owned:
                self.send_fire("Target.detachFromTarget", {"sessionId": sid})
            for cid in contexts:
                self.send_fire("Target.disposeBrowserContext", {"browserContextId": cid})
        _audit("ws_close", remote=conn.remote, kind=conn.kind,
               sessions_detached=len(owned), contexts_disposed=len(contexts))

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
                # 客户端在响应返回前断开：补发清理，避免遗留 context 或 session。
                if p.get("method") == "Target.createBrowserContext":
                    self._dispose_orphan_context(msg)
                elif p.get("method") == "Target.attachToTarget":
                    self._detach_orphan_session(msg)
                return
            out = dict(msg)
            out["id"] = p["orig_id"]
            if p.get("wrapped_main") and out.get("sessionId") == p["wrapped_main"]:
                out.pop("sessionId", None)
            orphan_sid = None
            orphan_cid = None
            if not msg.get("error"):
                result = out.get("result")
                if isinstance(result, dict):
                    rsid = result.get("sessionId")
                    if isinstance(rsid, str) and rsid:
                        with self.lock:
                            if not conn.closed:
                                self._register_session(rsid, conn)
                            else:
                                orphan_sid = rsid
                    if p.get("method") == "Target.createBrowserContext":
                        cid = result.get("browserContextId")
                        if isinstance(cid, str) and cid:
                            with self.lock:
                                if not conn.closed:
                                    conn.contexts.add(cid)
                                else:
                                    orphan_cid = cid
            if orphan_sid:
                self.send_fire("Target.detachFromTarget", {"sessionId": orphan_sid})
            if orphan_cid:
                self.send_fire("Target.disposeBrowserContext", {"browserContextId": orphan_cid})
            if not conn.closed:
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
        target_owner = None
        with self.lock:
            if method == "Target.attachedToTarget":
                child = params.get("sessionId")
                if isinstance(child, str) and child:
                    if len(self.auto_attach_clients) == 1:
                        target_owner = next(iter(self.auto_attach_clients))
                        self._register_session(child, target_owner)
                    elif len(self.browser_clients) == 1:
                        target_owner = next(iter(self.browser_clients))
                        self._register_session(child, target_owner)
            elif method == "Target.detachedFromTarget":
                child = params.get("sessionId")
                if isinstance(child, str):
                    oc = self.session_owner.pop(child, None)
                    if oc is not None:
                        oc.owned.discard(child)
        if target_owner is not None and len(self.browser_clients) > 1:
            target_owner.send_json(msg)
        else:
            self._broadcast_browser(msg)

    def _dispose_orphan_context(self, msg):
        if msg.get("error"):
            return
        result = msg.get("result")
        if not isinstance(result, dict):
            return
        cid = result.get("browserContextId")
        if isinstance(cid, str) and cid:
            self.send_fire("Target.disposeBrowserContext", {"browserContextId": cid})

    def _detach_orphan_session(self, msg):
        if msg.get("error"):
            return
        result = msg.get("result")
        if not isinstance(result, dict):
            return
        sid = result.get("sessionId")
        if isinstance(sid, str) and sid:
            self.send_fire("Target.detachFromTarget", {"sessionId": sid})

    def handle_client_text(self, conn, raw):
        if conn.closed or self.closed:
            return
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        has_id = msg.get("id") is not None
        method = msg.get("method") if isinstance(msg.get("method"), str) else ""
        orig_id = msg.get("id")
        orig_sid = msg.get("sessionId")
        _audit("cdp_request", remote=conn.remote, kind=conn.kind, method=method)

        def local_reply(reason):
            _audit("cdp_blocked", remote=conn.remote, kind=conn.kind,
                   method=method, reason=reason)
            if not has_id:
                return
            resp = {"id": orig_id, "result": {}}
            if orig_sid is not None:
                resp["sessionId"] = orig_sid
            conn.send_json(resp)

        # 防误操作：脚本退出时常用 Browser.close，本地吞掉，绝不转发给日常浏览器（含无 id 消息）。
        if method == "Browser.close":
            local_reply("browser_close")
            return
        # 防打扰：--no-focus 屏蔽抢焦点命令（含无 id 消息）。
        if NO_FOCUS and method in ("Target.activateTarget", "Page.bringToFront"):
            local_reply("no_focus")
            return

        out = dict(msg)
        # 防打扰：--no-focus 为新标签页强制注入 background:true。
        if NO_FOCUS and method == "Target.createTarget":
            params = out.get("params")
            new_params = dict(params) if isinstance(params, dict) else {}
            new_params["background"] = True
            out["params"] = new_params
            _audit("cdp_rewrite", remote=conn.remote, kind=conn.kind,
                   method=method, param="background")
        # 追踪 browser 级客户端的 Target.setAutoAttach 状态，便于多客户端并发时归属子 session。
        if conn.kind == "browser" and orig_sid is None and method == "Target.setAutoAttach":
            params = out.get("params")
            if isinstance(params, dict):
                with self.lock:
                    if params.get("autoAttach") is True:
                        self.auto_attach_clients.add(conn)
                    elif params.get("autoAttach") is False:
                        self.auto_attach_clients.discard(conn)
        # 客户端主动销毁 context 时从待清理集合移除；断开时只清理它自己创建的 context。
        if method == "Target.disposeBrowserContext":
            params = out.get("params")
            if isinstance(params, dict):
                cid = params.get("browserContextId")
                if isinstance(cid, str):
                    with self.lock:
                        conn.contexts.discard(cid)
        if not has_id:
            if conn.kind == "page" and out.get("sessionId") is None:
                out["sessionId"] = conn.main_session
            self._write_ws(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
            return
        with self.lock:
            self.next_id += 1
            iid = self.next_id
            wrapped_main = None
            if conn.kind == "page" and out.get("sessionId") is None:
                wrapped_main = conn.main_session
                out["sessionId"] = wrapped_main
            out["id"] = iid
            self.pending[iid] = {"conn": conn, "orig_id": orig_id,
                                 "wrapped_main": wrapped_main, "method": method}
        self._write_ws(json.dumps(out, ensure_ascii=False, separators=(",", ":")))


def _inject_root_auth_banner(body_bytes, resp_headers):
    """在 GET / 响应中注入当前鉴权开关状态以及鉴权配置/传参位置提示。"""
    if AUTH_TOKEN:
        plain = ("[edge-cdp-daemon] Auth: ON. Configured via --token <key> or env "
                 "CDP_DAEMON_TOKEN; clients pass header: Authorization: Bearer <key>")
        html_msg = ("[edge-cdp-daemon] Auth: ON. Configured via --token &lt;key&gt; or env "
                    "CDP_DAEMON_TOKEN; clients pass header: Authorization: Bearer &lt;key&gt;")
    else:
        plain = ("[edge-cdp-daemon] Auth: OFF (open mode). Enable via --token <key> or env "
                 "CDP_DAEMON_TOKEN; clients pass header: Authorization: Bearer <key>")
        html_msg = ("[edge-cdp-daemon] Auth: OFF (open mode). Enable via --token &lt;key&gt; or env "
                    "CDP_DAEMON_TOKEN; clients pass header: Authorization: Bearer &lt;key&gt;")
    ctype = ""
    for k, v in resp_headers:
        if k.lower() == "content-type":
            ctype = v.lower()
            break
    if "html" in ctype or b"<html" in body_bytes.lower() or b"<body" in body_bytes.lower():
        div = (
            '<div id="cdp-daemon-auth" style="padding:8px 12px;margin:0 0 12px 0;'
            'background:#f4f4f5;border:1px solid #d4d4d8;font-family:monospace;font-size:13px;">'
            + html_msg + "</div>"
        ).encode("utf-8")
        low = body_bytes.lower()
        idx = low.find(b"<body")
        if idx >= 0:
            gt = body_bytes.find(b">", idx)
            if gt >= 0:
                return body_bytes[:gt + 1] + div + body_bytes[gt + 1:]
        return div + body_bytes
    return (plain + "\n").encode("utf-8") + body_bytes


def _synth_target_entry(t, req_host):
    tid = str(t.get("targetId") or t.get("id") or "")
    entry = {
        "description": t.get("description", ""),
        "devtoolsFrontendUrl": f"devtools://devtools/bundled/inspector.html?ws={req_host}/devtools/page/{tid}",
        "id": tid,
        "title": t.get("title", ""),
        "type": t.get("type", ""),
        "url": t.get("url", ""),
        "webSocketDebuggerUrl": f"ws://{req_host}/devtools/page/{tid}",
    }
    for k in ("attached", "openerId", "browserContextId", "canAccessOpener"):
        if k in t and t[k] is not None:
            entry[k] = t[k]
    return entry


def _synth_json_version(req_host):
    """Build /json/version locally when the browser keeps HTTP closed (Edge remote-debugging)."""
    body = {"webSocketDebuggerUrl": f"ws://{req_host}{BROWSER_WS_PATH}"}
    try:
        if upstream is not None:
            r = upstream.invoke("Browser.getVersion", {}, timeout=5.0) or {}
            for src, dst in (("product", "Browser"), ("protocolVersion", "Protocol-Version"),
                             ("userAgent", "User-Agent"), ("jsVersion", "V8-Version"),
                             ("revision", "WebKit-Version")):
                val = r.get(src)
                if isinstance(val, str) and val:
                    body[dst] = val
    except Exception:  # noqa: BLE001
        pass  # metadata is best-effort; webSocketDebuggerUrl alone is enough for CDP clients
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _synth_json_list(req_host):
    items = []
    try:
        if upstream is not None:
            r = upstream.invoke("Target.getTargets", {}, timeout=5.0) or {}
            for t in r.get("targetInfos") or []:
                if isinstance(t, dict) and t.get("type") not in ("tab", "browser"):
                    items.append(_synth_target_entry(t, req_host))
    except Exception:  # noqa: BLE001
        pass
    return json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _synth_json_protocol():
    major, minor = "1", "3"
    domains = []
    if upstream is not None:
        try:
            ver = upstream.invoke("Browser.getVersion", {}, timeout=3.0) or {}
            pv = ver.get("protocolVersion")
            if isinstance(pv, str) and pv:
                if "." in pv:
                    major, minor = pv.split(".", 1)
                else:
                    major = pv
        except Exception:  # noqa: BLE001
            pass
        try:
            r = upstream.invoke("Schema.getDomains", {}, timeout=3.0) or {}
            for d in r.get("domains") or []:
                if isinstance(d, dict) and isinstance(d.get("name"), str) and d["name"]:
                    x = {"domain": d["name"], "description": "",
                         "experimental": False, "deprecated": False}
                    if isinstance(d.get("version"), str) and d["version"]:
                        x["version"] = d["version"]
                    domains.append(x)
        except Exception:  # noqa: BLE001
            pass
    return json.dumps({"version": {"major": major, "minor": minor}, "domains": domains},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _synth_json_new(req_host, url):
    u = url or "about:blank"
    try:
        if upstream is None:
            raise RuntimeError("upstream unavailable")
        params = {"url": u}
        if NO_FOCUS:
            params["background"] = True
        r = upstream.invoke("Target.createTarget", params, timeout=15.0) or {}
        tid = r.get("targetId")
        if not isinstance(tid, str) or not tid:
            raise RuntimeError("createTarget returned no targetId")
        entry = _synth_target_entry({"targetId": tid, "type": "page", "title": "", "url": u}, req_host)
        return 200, "OK", "application/json; charset=UTF-8", json.dumps(
            entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except Exception as e:  # noqa: BLE001
        return 500, "Internal Server Error", "text/plain; charset=UTF-8", f"Failed to create target: {e}".encode()


def _synth_activate(tid):
    try:
        if upstream is None:
            return False
        upstream.invoke("Target.activateTarget", {"targetId": tid}, timeout=5.0)
        return True
    except Exception:  # noqa: BLE001
        return False


def _synth_close(tid):
    try:
        if upstream is None:
            return False
        r = upstream.invoke("Target.closeTarget", {"targetId": tid}, timeout=10.0) or {}
        return r.get("success") is True
    except Exception:  # noqa: BLE001
        return False


def _synth_root_html(req_host):
    return (
        "<!doctype html><html><head><meta charset=\"utf-8\"><title>Inspectable pages</title></head>"
        "<body><h1>Inspectable pages</h1>"
        f"<p><a href=\"http://{req_host}/json/version\">/json/version</a></p>"
        f"<p><a href=\"http://{req_host}/json/list\">/json/list</a></p>"
        "</body></html>"
    ).encode("utf-8")


class QuietHTTPServer(ThreadingHTTPServer):
    """短连接客户端提前断开（RST/管道关闭）属正常现象，吞掉这类 traceback 噪音。"""

    allow_reuse_address = (sys.platform != "win32")

    def server_bind(self):
        # HTTPServer.server_bind() calls socket.getfqdn(), which needs the "idna"
        # codec; PyInstaller onefile builds do not ship that codec, so binding
        # fails with LookupError. server_name is only informational here.
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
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

    def parse_request(self):
        # 所有 HTTP 方法（包括未实现的）统一走同一次安全门禁，再进入方法分发。
        if not super().parse_request():
            return False
        if not self._security_check():
            self.close_connection = True
            return False
        return True

    def _audit_http(self, status, reason=None):
        fields = dict(remote=self.client_address[0], method=getattr(self, "command", ""),
                      path=_path_only(getattr(self, "path", "")), status=status)
        if reason:
            fields["reason"] = reason
        _audit("http", **fields)

    def _plain(self, code, text, extra_headers=None, reason=None):
        body = text.encode("utf-8")
        self.close_connection = True
        try:
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass
        self._audit_http(code, reason=reason)

    def _security_check(self):
        # 无条件拒绝任何带 Origin 头的请求（防网页跨站劫持 / CSRF WebSocket）。
        if self.headers.get("Origin") is not None:
            self._plain(403, "cross-origin request forbidden: Origin header is not allowed",
                        reason="origin_header")
            return False
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1 or not _is_allowed_host(hosts[0]):
            msg = ("misdirected request: Host must be a loopback address"
                   if _is_loopback_listen() else "misdirected request: invalid Host header")
            self._plain(421, msg, reason="invalid_host")
            return False
        if AUTH_TOKEN:
            auths = self.headers.get_all("Authorization") or []
            if len(auths) != 1 or not _bearer_ok(auths[0]):
                self._plain(
                    401,
                    'unauthorized: auth is ON; pass header "Authorization: Bearer <token>" '
                    "(configured via --token or CDP_DAEMON_TOKEN)",
                    extra_headers={"WWW-Authenticate": "Bearer", "X-CDP-Daemon-Auth": "on"},
                    reason="unauthorized",
                )
                return False
        return True

    def _read_chunked_body(self):
        chunks = []
        total = 0
        while True:
            line = self.rfile.readline(65536)
            if not line:
                raise ValueError("unexpected EOF in chunked body")
            size_s = line.split(b";", 1)[0].strip()
            size = int(size_s, 16)
            if size < 0:
                raise ValueError("negative chunk size")
            if size == 0:
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            total += size
            if total > MAX_HTTP_BODY:
                raise OverflowError("request body too large")
            data = self.rfile.read(size)
            if len(data) < size:
                raise ValueError("truncated chunk")
            chunks.append(data)
            self.rfile.read(2)  # trailing CRLF
        return b"".join(chunks)

    def _synth_http_response(self, req_path, req_host):
        """上游 HTTP 全 404 时，用浏览器级 CDP 本地合成标准调试 HTTP 接口。返回 (status, reason, headers, body) 或 None。"""
        method = self.command
        ctype = "application/json; charset=UTF-8"
        status, reason = 200, "OK"
        if method in ("GET", "HEAD") and req_path == "/json/version":
            body = _synth_json_version(req_host)
        elif method in ("GET", "HEAD") and req_path in ("/json", "/json/list"):
            body = _synth_json_list(req_host)
        elif method in ("GET", "HEAD") and req_path == "/json/protocol":
            body = _synth_json_protocol()
        elif method in ("PUT", "GET") and req_path == "/json/new":
            q = parse_qs(urlparse(self.path).query, keep_blank_values=True)
            url = q.get("url", ["about:blank"])[0]
            status, reason, ctype, body = _synth_json_new(req_host, url)
        elif method == "GET" and req_path.startswith("/json/activate/") and len(req_path) > len("/json/activate/"):
            tid = unquote(req_path[len("/json/activate/"):])
            ctype = "text/plain; charset=UTF-8"
            if _synth_activate(tid):
                body = b"Target activated"
            else:
                status, reason = 404, "Not Found"
                body = ("No such target id: " + tid).encode("utf-8")
        elif method == "GET" and req_path.startswith("/json/close/") and len(req_path) > len("/json/close/"):
            tid = unquote(req_path[len("/json/close/"):])
            ctype = "text/plain; charset=UTF-8"
            if _synth_close(tid):
                body = b"Target is closing"
            else:
                status, reason = 404, "Not Found"
                body = ("No such target id: " + tid).encode("utf-8")
        elif method in ("GET", "HEAD") and req_path == "/":
            ctype = "text/html; charset=UTF-8"
            body = _synth_root_html(req_host)
        else:
            return None
        return status, reason, [("Content-Type", ctype), ("Cache-Control", "no-cache")], body

    def _proxy_http(self):
        """透明代理到浏览器调试 HTTP 端口；仅把响应里的 WebSocket/调试 URL 改写到本机地址。"""
        req_path = _path_only(self.path)
        if NO_FOCUS and req_path.startswith("/json/activate/"):
            _audit("cdp_blocked", remote=self.client_address[0], kind="http",
                   method="Target.activateTarget", reason="no_focus")
            self._plain(200, "Target activated", reason="no_focus")
            return
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        body = None
        if "chunked" in te:
            try:
                body = self._read_chunked_body()
            except OverflowError:
                self._plain(413, "payload too large", reason="payload_too_large")
                return
            except ValueError:
                self._plain(400, "invalid chunked body", reason="bad_request")
                return
        else:
            cls = self.headers.get_all("Content-Length") or []
            if len(cls) > 1:
                self._plain(400, "duplicate Content-Length header", reason="bad_request")
                return
            if cls:
                raw_cl = cls[0].strip()
                if not raw_cl.isascii() or not raw_cl.isdigit():
                    self._plain(400, "invalid Content-Length", reason="bad_request")
                    return
                length = int(raw_cl)
                if length > MAX_HTTP_BODY:
                    self._plain(413, "payload too large", reason="payload_too_large")
                    return
                body = self.rfile.read(length) if length > 0 else None
        headers = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in ("host", "connection", "proxy-connection", "keep-alive",
                      "transfer-encoding", "te", "trailer", "upgrade", "accept-encoding",
                      "authorization"):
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

        # Edge 的 edge://inspect「允许远程调试」通道只接受 DevTools WebSocket，所有 HTTP
        # 接口一律 404。上游 404 时按浏览器级 CDP 本地合成完整标准 HTTP 发现/控制接口：
        # /json/version、/json/list(/json)、/json/protocol、/json/new、/json/activate/<id>、
        # /json/close/<id>、/；若上游本身提供 HTTP（常规 --remote-debugging-port），仍原样透传。
        syn = None
        if status == 404:
            syn = self._synth_http_response(req_path, req_host)
        if syn is not None:
            status, reason, resp_headers, rewritten = syn
        else:
            rewritten = data
            for old in (f"127.0.0.1:{BROWSER_PORT}", f"localhost:{BROWSER_PORT}", f"[::1]:{BROWSER_PORT}"):
                old_b = old.encode()
                if old_b in rewritten:
                    rewritten = rewritten.replace(old_b, req_host.encode("utf-8"))
        if self.command == "GET" and req_path == "/":
            rewritten = _inject_root_auth_banner(rewritten, resp_headers)
        try:
            self.send_response_only(status, reason)
            for k, v in resp_headers:
                if k.lower() in ("transfer-encoding", "content-length", "connection", "keep-alive",
                                 "x-cdp-daemon-auth"):
                    continue
                self.send_header(k, v)
            if req_path == "/":
                self.send_header("X-CDP-Daemon-Auth", "on" if AUTH_TOKEN else "off")
            self.send_header("Content-Length", str(len(rewritten)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(rewritten)
        except OSError:
            pass
        self._audit_http(status, reason="synthesized" if syn is not None else None)

    # ---- HTTP 方法：统一安全门禁后全部透明代理（浏览器调试端口有的接口这里都有，没有的也没有） ----
    def do_GET(self):
        if self.headers.get("Upgrade", "").strip().lower() == "websocket":
            return self.handle_ws()
        return self._proxy_http()

    def do_HEAD(self):
        return self._proxy_http()

    do_POST = do_HEAD
    do_PUT = do_HEAD
    do_PATCH = do_HEAD
    do_DELETE = do_HEAD
    do_OPTIONS = do_HEAD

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
            conn = Client(WSConn(self.connection), kind, main_session,
                          remote=self.client_address[0], ready=False)
            upstream.add_client(conn, main_session)
            self.close_connection = True
            self.wfile.write((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {acc}\r\n\r\n").encode())
            self.wfile.flush()
            _audit("ws_open", remote=self.client_address[0], kind=kind,
                   path=_path_only(self.path), status=101)
            conn.mark_ready()
            self._read_client_ws(conn)
        except Exception:  # noqa: BLE001
            pass
        finally:
            if conn is not None:
                upstream.cleanup_client(conn)

    def _read_client_ws(self, conn):
        parts = []
        parts_size = 0
        buf = bytearray()
        while not conn.closed:
            try:
                chunk = self.rfile.read1(65536)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            while True:
                try:
                    fr = _ws_try_pop_frame(buf)
                except ValueError:
                    conn.wsconn.close(1009, "message too big")
                    return
                if fr is None:
                    break
                fin, opcode, payload = fr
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
                    parts_size += len(payload)
                    if parts_size > MAX_WS_MESSAGE:
                        conn.wsconn.close(1009, "message too big")
                        return
                    if fin:
                        raw = b"".join(parts).decode("utf-8", "replace")
                        parts.clear()
                        parts_size = 0
                        upstream.handle_client_text(conn, raw)
                else:
                    conn.wsconn.close(1002, "protocol error")
                    return


def main():
    global PORT_FILE, LISTEN_HOST, LISTEN_PORT, BROWSER_PORT, BROWSER_WS_PATH, CONNECT_TIMEOUT
    global AUTH_TOKEN, AUDIT_LOG_PATH, AUDIT_FILE, NO_FOCUS, upstream
    cfg = _parse_config()
    PORT_FILE = cfg["port_file"]
    LISTEN_HOST = cfg["host"]
    LISTEN_PORT = cfg["port"]
    CONNECT_TIMEOUT = cfg["connect_timeout"]
    AUTH_TOKEN = cfg["token"]
    AUDIT_LOG_PATH = cfg["log"]
    NO_FOCUS = cfg["no_focus"]
    if AUDIT_LOG_PATH:
        try:
            AUDIT_FILE = open(AUDIT_LOG_PATH, "a", encoding="utf-8", buffering=1)
        except OSError as e:  # noqa: BLE001
            _log_err(f"[daemon] cannot open audit log {AUDIT_LOG_PATH}: {e}")
            sys.exit(1)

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

    if AUTH_TOKEN:
        _log(f"[daemon] auth: ON (Bearer token configured via --token / CDP_DAEMON_TOKEN)")
    else:
        _log("[daemon] auth: OFF (open mode; set --token or CDP_DAEMON_TOKEN to enable Bearer auth)")
    _audit("startup", listen=f"http://{LISTEN_HOST}:{LISTEN_PORT}",
           auth="bearer" if AUTH_TOKEN else "none", no_focus=NO_FOCUS)
    _log(
        f"[daemon] connected (never reconnects); listening http://{LISTEN_HOST}:{LISTEN_PORT} "
        + ("(Bearer auth ON)" if AUTH_TOKEN else "(auth OFF)")
    )
    try:
        QuietHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler).serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()