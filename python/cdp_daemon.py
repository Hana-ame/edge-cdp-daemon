#!/usr/bin/env python3
"""edge-cdp-daemon (Python 版, 零依赖, 单文件)

复用一条已授权的 Edge / Chrome 调试 WebSocket，通过本地 HTTP 提供命令接口，
并在同一端口提供 WebSocket 转发端点（Upgrade），让 Playwright / Puppeteer 等
标准 CDP 客户端也能直接复用这条连接，
避免每次自动化都新建连接（新版浏览器对默认 profile 的每条调试连接都要人工确认）。

前置：
  edge://inspect -> Remote debugging -> 勾选 "Allow remote debugging for this browser instance"
  （勾选后浏览器会在 user-data-dir 写 DevToolsActivePort：第 1 行端口，第 2 行 /devtools/browser/<uuid>）

用法：
  python cdp_daemon.py
  python cdp_daemon.py --public --token your-secret
  python cdp_daemon.py --host 0.0.0.0 --token your-secret --allow-ips 127.0.0.1,172.16.0.0/12
  curl "http://127.0.0.1:9411/status"
  curl "http://127.0.0.1:9411/open?url=https://example.com&shot=a.png"
  curl --get --data-urlencode "expr=document.title" "http://127.0.0.1:9411/js"
  curl "http://127.0.0.1:9411/quit"

WebSocket 转发（标准 CDP 客户端直连，独占模式：同一时刻只允许一个 WS 客户端，
期间除 /status、/quit 外的 HTTP 命令接口返回 409；客户端断开不会断上游连接）：
  ws://127.0.0.1:9411/            # 任意路径均可，如 /devtools/browser/edge-cdp-daemon
  curl "http://127.0.0.1:9411/json/version"   # 返回 webSocketDebuggerUrl，供 connectOverCDP 发现

环境变量（命令行 flag 优先级高于环境变量）：
  CDP_DAEMON_HOST         监听地址，默认 127.0.0.1（--host）
  CDP_ALLOW_LAN           设为 1/true 时监听 0.0.0.0（--public / --listen-all）
  CDP_DAEMON_PORT         HTTP 端口，默认 9411（--port）
  CDP_DAEMON_TOKEN        访问令牌，非本机监听时强制要求（--token）
  CDP_ALLOW_IPS           来源 IP/CIDR 白名单，逗号分隔（--allow-ips）
  CDP_SHOT_DIR            截图输出目录限制，非本机监听时默认当前目录（--shot-dir）
  CDP_INSECURE_NO_AUTH    设为 1/true 允许非本机无令牌监听，慎用（--no-auth）
  CDP_DEVTOOLS_PORT_FILE  DevToolsActivePort 文件路径，默认 Edge 稳定版默认目录
  CDP_CONNECT_TIMEOUT     握手等待人工确认的秒数，默认 0 = 永久等待（不超时）；>0 才限时
"""
import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import select
import socket
import socketserver
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# 本地代理会让 127.0.0.1 连接被转发出去
for _k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(_k, None)

DEFAULT_PORT_FILE = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
    "Microsoft", "Edge", "User Data", "DevToolsActivePort",
)


def _env_bool(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _is_loopback_host(host):
    h = host.strip().lower()
    if h in ("localhost", "::1"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _parse_allow_ips(raw):
    nets = []
    if not raw:
        return nets
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        nets.append(ipaddress.ip_network(item, strict=False))
    return nets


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
        description="复用已授权 Edge/Chrome 调试 WebSocket 的本地 HTTP 守护进程",
    )
    p.add_argument("--host", default=None, help="监听地址（默认 127.0.0.1；覆盖 CDP_DAEMON_HOST 与 --public）")
    p.add_argument("--public", "--listen-all", dest="public", action="store_true",
                   help="监听 0.0.0.0（等价于 CDP_ALLOW_LAN=1）")
    p.add_argument("--port", type=int, default=None, help="HTTP 端口（默认 9411 或 CDP_DAEMON_PORT）")
    p.add_argument("--token", default=None, help="访问令牌（覆盖 CDP_DAEMON_TOKEN）")
    p.add_argument("--allow-ips", dest="allow_ips", default=None,
                   help="来源 IP/CIDR 白名单，逗号分隔（覆盖 CDP_ALLOW_IPS）")
    p.add_argument("--shot-dir", dest="shot_dir", default=None,
                   help="限制截图输出目录（覆盖 CDP_SHOT_DIR；非本机监听时默认当前目录）")
    p.add_argument("--no-auth", dest="no_auth", action="store_true",
                   help="显式允许非本机地址无令牌监听（危险，仅限隔离内网）")
    args = p.parse_args(argv)

    env_host = os.environ.get("CDP_DAEMON_HOST", "").strip()
    allow_lan = args.public or _env_bool("CDP_ALLOW_LAN")
    if args.host is not None:
        host = args.host.strip()
    elif env_host:
        host = env_host
    elif allow_lan:
        host = "0.0.0.0"
    else:
        host = "127.0.0.1"

    port = args.port if args.port is not None else int(os.environ.get("CDP_DAEMON_PORT", "9411"))
    token = args.token if args.token is not None else os.environ.get("CDP_DAEMON_TOKEN", "")
    allow_ips_raw = args.allow_ips if args.allow_ips is not None else os.environ.get("CDP_ALLOW_IPS", "")
    no_auth = args.no_auth or _env_bool("CDP_INSECURE_NO_AUTH")
    shot_dir_raw = args.shot_dir if args.shot_dir is not None else os.environ.get("CDP_SHOT_DIR", "").strip()

    try:
        allow_nets = _parse_allow_ips(allow_ips_raw)
    except ValueError as e:
        p.error(f"无效的 --allow-ips / CDP_ALLOW_IPS: {e}")

    is_loopback = _is_loopback_host(host)
    if not is_loopback and not token and not no_auth:
        print(
            f"[daemon] 拒绝启动：监听非本机地址 {host} 时必须设置访问令牌，防止局域网未授权接管浏览器。\n"
            "  推荐用法：python cdp_daemon.py --public --token <你的密钥>\n"
            "  或设置环境变量：CDP_ALLOW_LAN=1 CDP_DAEMON_TOKEN=<你的密钥>\n"
            "  如确需在隔离内网免密监听，请显式追加 --no-auth（或 CDP_INSECURE_NO_AUTH=1）。",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(2)

    shot_dir = os.path.realpath(shot_dir_raw) if shot_dir_raw else (None if is_loopback else os.path.realpath(os.getcwd()))

    return {
        "port_file": os.environ.get("CDP_DEVTOOLS_PORT_FILE", DEFAULT_PORT_FILE),
        "host": host,
        "port": port,
        "connect_timeout": _parse_connect_timeout(os.environ.get("CDP_CONNECT_TIMEOUT")),
        "token": token,
        "allow_nets": allow_nets,
        "allow_ips_raw": allow_ips_raw,
        "no_auth": no_auth,
        "is_loopback": is_loopback,
        "shot_dir": shot_dir,
    }


PORT_FILE = os.environ.get("CDP_DEVTOOLS_PORT_FILE", DEFAULT_PORT_FILE)
HTTP_HOST = "127.0.0.1"
HTTP_PORT = int(os.environ.get("CDP_DAEMON_PORT", "9411"))
CONNECT_TIMEOUT = _parse_connect_timeout(os.environ.get("CDP_CONNECT_TIMEOUT"))
def _ms_env(name, default_ms):
    """与 Node 版一致：环境变量用毫秒；0/负数/留空表示不超时。返回秒。"""
    try:
        v = float(os.environ.get(name, "") or default_ms)
    except ValueError:
        v = float(default_ms)
    return 0.0 if v <= 0 else v / 1000.0


COMMAND_TIMEOUT = _ms_env("CDP_COMMAND_TIMEOUT", 15000)
JS_TIMEOUT = _ms_env("CDP_JS_TIMEOUT", 20000)
AUTH_TOKEN = ""
ALLOW_NETS = []
SHOT_DIR = None


class BadRequestError(ValueError):
    pass


class CdpProtocolError(RuntimeError):
    """CDP 协议层错误（JSON-RPC error 响应）：WebSocket 本身仍然健康，不应触发 drop/重连。"""

    def __init__(self, method, error):
        self.method = method
        self.code = error.get("code") if isinstance(error, dict) else None
        self.cdp_message = str(error.get("message", "")) if isinstance(error, dict) else str(error)
        super().__init__(f"{method} -> {json.dumps(error, ensure_ascii=False)}")
        # 选中的标签被关掉后 sessionId 失效：重新 attach 到存活标签即可，不需要重连
        self.session_lost = self.code == -32001 or bool(
            re.search(r"session with given id not found|no target with given id|target closed",
                      self.cdp_message, re.I))


class CdpTimeout(TimeoutError):
    """单条 CDP 命令等待响应超时。不关闭 WebSocket（关掉重连会再弹一次授权确认）。"""


class CdpBusy(RuntimeError):
    """WebSocket 客户端正在独占这条上游连接：HTTP 命令接口暂时不可用（返回 409）。"""


# 守护进程内部 CDP 请求 id 从这里开始编号，与 WebSocket 客户端自己的 1,2,3... 错开，
# 这样超时后迟到的响应转给 WS 客户端时不会和客户端自己的 id 撞号。
CDP_ID_BASE = 1_000_000_000
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WS:
    """极简 WebSocket 客户端：只支持文本帧，够 CDP 用。"""

    def __init__(self, ws_url, timeout=30):
        rest = ws_url.split("://", 1)[1]
        hostport, path = rest.split("/", 1)
        host, port = hostport.rsplit(":", 1) if ":" in hostport else (hostport, "80")
        self.s = socket.create_connection((host, int(port)), timeout=timeout)
        self.buf = b""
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
        # 握手完成后取消读超时：连接可能长时间空闲，不能因 idle 被 drop（drop 重连会再弹确认）
        self.s.settimeout(None)

    def send_text(self, text):
        data = text.encode()
        n, mask = len(data), os.urandom(4)
        head = b"\x81"
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _decode_frame(self):
        """从缓冲里切出一个完整帧；数据不够就返回 None（剩余字节保留在 self.buf，超时后可续读）。"""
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
        """读取一条完整文本消息。timeout 秒内没读到则抛 CdpTimeout，已缓存的半帧数据不丢。"""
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
                if opcode in (0x9, 0xA):
                    continue  # ping/pong 忽略
                if opcode in (0x0, 0x1, 0x2):
                    parts.append(payload)
                if fin:
                    return b"".join(parts).decode("utf-8", "replace")
            if deadline is None:
                chunk = self.s.recv(65536)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CdpTimeout()
                r, _, _ = select.select([self.s], [], [], remaining)
                if not r:
                    raise CdpTimeout()
                chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("连接已关闭")
            self.buf += chunk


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


class WSConn:
    """下游 WS 客户端连接（服务端方向）：发 unmasked 帧（带写锁），收帧用 _ws_parse_frame 解 mask。"""

    def __init__(self, sock):
        self.sock = sock
        self.wlock = threading.Lock()
        self.closed = False

    def _send(self, opcode, payload=b""):
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([n])
        elif n < 65536:
            head += bytes([126]) + struct.pack(">H", n)
        else:
            head += bytes([127]) + struct.pack(">Q", n)
        with self.wlock:
            try:
                self.sock.sendall(head + payload)
            except OSError:
                pass

    def send_text(self, text):
        if not self.closed:
            self._send(0x1, text.encode("utf-8"))

    def send_pong(self, payload=b""):
        if not self.closed:
            self._send(0xA, payload)

    def send_close(self, code=1000, reason=""):
        if self.closed:
            return
        self.closed = True
        self._send(0x8, struct.pack(">H", code) + reason.encode("utf-8")[:120])


def _ws_bridge(cdp, rfile, conn):
    """双向原样转发：客户端帧 → 上游 WS；上游消息 → 客户端帧。
    客户端断开只结束借用，绝不关闭上游连接（关掉重连会再让 Edge 弹一次人工确认）。"""
    ws = cdp.ws
    stop = threading.Event()

    def upstream_to_client():
        parts = []
        try:
            while not stop.is_set():
                while True:
                    fr = ws._decode_frame()
                    if fr is None:
                        break
                    fin, opcode, payload = fr
                    if opcode == 0x8:
                        raise ConnectionError("收到上游关闭帧")
                    if opcode in (0x9, 0xA):
                        continue
                    if opcode in (0x0, 0x1, 0x2):
                        parts.append(payload)
                        if fin:
                            raw = b"".join(parts).decode("utf-8", "replace")
                            parts.clear()
                            try:
                                m = json.loads(raw)
                            except ValueError:
                                m = None
                            # 丢弃守护进程自己的迟到响应（id 从 CDP_ID_BASE 起），避免和客户端的 id 串号
                            if (isinstance(m, dict) and "method" not in m
                                    and isinstance(m.get("id"), int) and m["id"] >= CDP_ID_BASE):
                                continue
                            conn.send_text(raw)
                r, _, _ = select.select([ws.s], [], [], 0.5)
                if not r:
                    continue
                chunk = ws.s.recv(65536)
                if not chunk:
                    raise ConnectionError("上游连接已关闭")
                ws.buf += chunk
        except Exception as e:  # noqa: BLE001
            if not stop.is_set():
                conn.send_close(1011, "upstream closed")
                try:
                    conn.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            stop.set()
            if cdp.ws is ws and isinstance(e, (ConnectionError, OSError)):
                cdp.drop(f"ws bridge: {e}")

    t = threading.Thread(target=upstream_to_client, daemon=True)
    t.start()
    parts, buf = [], b""
    try:
        while not stop.is_set():
            chunk = rfile.read1(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                fr = _ws_parse_frame(buf)
                if fr is None:
                    break
                fin, opcode, payload, buf = fr
                if opcode == 0x8:
                    conn.send_close(1000)
                    stop.set()
                    break
                if opcode == 0x9:
                    conn.send_pong(payload)
                    continue
                if opcode == 0xA:
                    continue
                if opcode in (0x0, 0x1, 0x2):
                    parts.append(payload)
                    if fin:
                        raw = b"".join(parts).decode("utf-8", "replace")
                        parts.clear()
                        ws.send_text(raw)
    except Exception:  # noqa: BLE001
        pass
    finally:
        stop.set()
        t.join(timeout=2)


class CDP:
    def __init__(self):
        self.lock = threading.RLock()
        self.ws = None
        self.id = CDP_ID_BASE
        self.session = None
        self.target = None
        self.state = "connecting"
        self.err = ""
        self.ready = threading.Event()
        self.borrowed = False       # 上游连接正被一个 WS 客户端独占借用
        self.version_info = {}      # Browser.getVersion 的结果，/json/version 用
        threading.Thread(target=self._connect_loop, daemon=True).start()

    def _connect_loop(self):
        while True:
            if self.ws is not None:
                time.sleep(1)
                continue
            self.state, self.err = "connecting", ""
            try:
                lines = [l.strip() for l in
                         open(PORT_FILE, encoding="utf-8").read().splitlines() if l.strip()]
                ws = WS(f"ws://127.0.0.1:{lines[0]}{lines[1]}", timeout=CONNECT_TIMEOUT)
                with self.lock:
                    self.ws, self.session, self.target = ws, None, None
                v = self.send("Browser.getVersion")
                self.version_info = v if isinstance(v, dict) else {}
                self.state = "up"
                self.ready.set()
                print(f"[daemon] connected: {v.get('product')} @ port {lines[0]}", flush=True)
            except Exception as e:  # noqa: BLE001
                self.state, self.err = "down", f"{type(e).__name__}: {e}"
                self.ready.clear()
                print(f"[daemon] connect failed: {self.err}", flush=True)
                time.sleep(5)

    def drop(self, why):
        self.ready.clear()
        with self.lock:
            if self.ws is not None:
                try:
                    self.ws.s.close()
                except OSError:
                    pass
            self.ws = None
            self.state, self.err = "down", why
        print(f"[daemon] dropped: {why}", flush=True)

    def send(self, method, params=None, session=None, timeout=None):
        timeout = COMMAND_TIMEOUT if timeout is None else timeout
        with self.lock:
            if self.borrowed:
                raise CdpBusy("busy: WebSocket 客户端正在独占这条连接（断开 WS 后恢复 HTTP）")
            if self.ws is None:
                raise RuntimeError("尚未连接到浏览器（等待人工确认）")
            self.id += 1
            msg = {"id": self.id, "method": method, "params": params or {}}
            if session:
                msg["sessionId"] = session
            # 只有真正的传输层异常（断连 / 帧损坏）才 drop 并重连。
            # 浏览器返回的 JSON-RPC error（如 -32001 会话已失效）不关闭 WebSocket ——
            # 重连会新建连接，而 Edge 每条新连接都要人工点一次「允许」。
            try:
                self.ws.send_text(json.dumps(msg))
                deadline = None if not timeout or timeout <= 0 else time.monotonic() + timeout
                while True:
                    remain = None if deadline is None else deadline - time.monotonic()
                    if remain is not None and remain <= 0:
                        raise CdpTimeout(f"{method} 超时（{timeout:g}s 无响应）")
                    m = json.loads(self.ws.recv_text(timeout=remain))
                    if m.get("id") == self.id:
                        break
            except CdpTimeout as e:
                # 该命令的响应可能之后才到：不 drop，下一条命令会按 id 跳过迟到响应
                if not str(e):
                    raise CdpTimeout(f"{method} 超时（{timeout:g}s 无响应）") from None
                raise
            except (ConnectionError, OSError, ValueError) as e:
                self.drop(f"{type(e).__name__}: {e}")
                raise
            if "error" in m:
                err = CdpProtocolError(method, m["error"])
                if session and session == self.session and err.session_lost:
                    self.session = None
                    self.target = None
                raise err
            return m.get("result", {})

    def begin_borrow(self):
        """把上游连接借给一个 WS 客户端：先 detach 自己的 session 再独占，借出期间 HTTP 命令一律 409。"""
        with self.lock:
            if self.borrowed or self.ws is None:
                return False
            sid = self.session
            self.session = self.target = None
            if sid:
                try:
                    self.send("Target.detachFromTarget", {"sessionId": sid}, timeout=5)
                except Exception:  # noqa: BLE001
                    pass
            self.borrowed = True
            return True

    def end_borrow(self):
        with self.lock:
            self.borrowed = False
            # 下游客户端可能改过 target / session，清掉让下一次 HTTP 命令重新 attach
            self.session = None
            self.target = None

    # ---------- 高层操作 ----------
    def attach(self, target_id):
        self.target = target_id
        try:
            self.session = self.send("Target.attachToTarget",
                                     {"targetId": target_id, "flatten": True})["sessionId"]
            self.send("Page.enable", session=self.session)
            self.send("Runtime.enable", session=self.session)
        except CdpProtocolError:
            self.session, self.target = None, None
            raise
        return self.session

    def use(self, target_id=None):
        if target_id:
            return self.attach(target_id)
        if not self.session:
            pages = [t for t in self.send("Target.getTargets")["targetInfos"] if t["type"] == "page"]
            self.attach(pages[0]["targetId"] if pages
                        else self.send("Target.createTarget", {"url": "about:blank"})["targetId"])
        return self.session

    def with_session(self, fn):
        """带 session 执行命令；若选中的标签刚好被关掉（-32001 会话失效），
        清掉失效 session 并自动 attach 到一个还活着的标签重试一次 —— 全程复用同一条 WebSocket。"""
        s = self.use()
        try:
            return fn(s)
        except CdpProtocolError as e:
            if not e.session_lost:
                raise
            if self.session == s:
                self.session = self.target = None
            return fn(self.use())

    def wait_ready(self, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self.with_session(lambda s: self.send(
                        "Runtime.evaluate",
                        {"expression": "document.readyState", "returnByValue": True},
                        session=s)["result"].get("value") == "complete"):
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.4)
        return False

    def meta(self):
        expr = ("JSON.stringify({url:location.href,title:document.title,"
                "chars:document.body?document.body.innerText.length:0,"
                "text:document.body?document.body.innerText.replace(/\\s+/g,' ').slice(0,300):''})")
        r = self.with_session(lambda s: self.send(
            "Runtime.evaluate", {"expression": expr, "returnByValue": True}, session=s))
        return json.loads(r["result"]["value"])

    def _resolve_shot_path(self, path):
        if SHOT_DIR is None:
            return os.path.abspath(path)
        candidate = path if os.path.isabs(path) else os.path.join(SHOT_DIR, path)
        resolved = os.path.realpath(candidate)
        try:
            common = os.path.commonpath([SHOT_DIR, resolved])
        except ValueError:
            raise BadRequestError("shot path outside allowed directory")
        if common != SHOT_DIR or resolved == SHOT_DIR:
            raise BadRequestError("shot path outside allowed directory")
        return resolved

    def shot(self, path):
        out = self._resolve_shot_path(path)
        data = self.with_session(lambda s: self.send(
            "Page.captureScreenshot", {"format": "png"}, session=s))["data"]
        with open(out, "wb") as f:
            f.write(base64.b64decode(data))
        return out


cdp = None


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

    def _reply(self, obj, code=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _check_access(self, query_token=""):
        if ALLOW_NETS:
            raw_ip = self.client_address[0]
            ip = raw_ip[7:] if raw_ip.startswith("::ffff:") else raw_ip
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                self._reply({"ok": False, "error": "forbidden"}, 403)
                return False
            if not any(addr in net for net in ALLOW_NETS):
                self._reply({"ok": False, "error": "forbidden"}, 403)
                return False

        if AUTH_TOKEN:
            auth = self.headers.get("Authorization", "")
            if auth[:7].lower() == "bearer ":
                tok = auth[7:].strip()
            else:
                tok = self.headers.get("X-CDP-Token", "").strip()
            ok = hmac.compare_digest(tok.encode("utf-8"), AUTH_TOKEN.encode("utf-8"))
            if not ok and query_token:
                # WS 握手的浏览器端 WebSocket 不能自定义 header，允许 ?token= 传令牌
                ok = hmac.compare_digest(query_token.encode("utf-8"), AUTH_TOKEN.encode("utf-8"))
            if not ok:
                self._reply({"ok": False, "error": "unauthorized"}, 401, {"WWW-Authenticate": "Bearer"})
                return False
        return True

    def do_GET(self):
        if self.headers.get("Upgrade", "").strip().lower() == "websocket":
            return self.handle_ws()
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length > 2 * 1024 * 1024:
            raise BadRequestError("request body too large")
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw.strip():
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise BadRequestError("invalid JSON body") from None

    def _handle(self, method):
        if not self._check_access():
            return
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            body = self._read_json_body() if method == "POST" else None
            # 文档类入口（/、/status）不阻塞等待浏览器确认
            if u.path not in ("/status", "/") and not cdp.ready.wait(timeout=float(q.get("wait", 240))):
                return self._reply({"ok": False, "state": cdp.state,
                                    "error": "等待浏览器确认超时：" + cdp.err}, 503)
            res = self.route(u.path, q, method, body)
            code = 404 if res.get("error") == "unknown path" else 200
            self._reply(res, code)
        except CdpBusy as e:
            self._reply({"ok": False, "error": str(e)}, 409)
        except CdpTimeout as e:
            self._reply({"ok": False, "timeout": True, "state": cdp.state, "error": str(e)}, 504)
        except BadRequestError as e:
            self._reply({"ok": False, "error": str(e)}, 400)
        except Exception as e:  # noqa: BLE001
            self._reply({"ok": False, "state": cdp.state, "error": f"{type(e).__name__}: {e}"}, 500)

    def handle_ws(self):
        """HTTP Upgrade → 本地 WS 转发端点：把这条已授权的上游 WS 独占借给一个标准 CDP 客户端。"""
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if not self._check_access(query_token=q.get("token", "")):
            return
        key = self.headers.get("Sec-WebSocket-Key", "").strip()
        if not key:
            return self._reply({"ok": False, "error": "missing Sec-WebSocket-Key"}, 400)
        busy_msg = "busy: 已有 WebSocket 客户端在独占这条连接（断开后自动恢复）"
        if cdp.borrowed:
            return self._reply({"ok": False, "error": busy_msg}, 409)
        try:
            wait = float(q.get("wait", 240))
        except ValueError:
            wait = 240.0
        if not cdp.ready.wait(timeout=wait):
            return self._reply({"ok": False, "state": cdp.state,
                                "error": "等待浏览器确认超时：" + cdp.err}, 503)
        if not cdp.begin_borrow():
            if cdp.ws is None:
                return self._reply({"ok": False, "state": cdp.state, "error": "上游未连接"}, 503)
            return self._reply({"ok": False, "error": busy_msg}, 409)
        acc = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        try:
            self.wfile.write((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {acc}\r\n\r\n").encode())
            self.wfile.flush()
            self.close_connection = True
            _ws_bridge(cdp, self.rfile, WSConn(self.connection))
        finally:
            cdp.end_borrow()

    def _index(self):
        host = self.headers.get("Host") or f"{HTTP_HOST}:{HTTP_PORT}"
        return {
            "ok": True,
            "name": "edge-cdp-daemon",
            "description": "复用一条已授权的 Edge / Chrome 调试 WebSocket；同一端口提供 HTTP 命令接口与 WebSocket 转发端点。",
            "state": cdp.state,
            "websocket": {
                "url": f"ws://{host}/",
                "path": "任意路径均可（如 / 或 /devtools/browser/edge-cdp-daemon）",
                "mode": "独占借用：同一时刻只允许一个 WS 客户端；借用期间除 /、/status、/quit、/json/version 外的 HTTP 命令接口返回 409；客户端断开只结束借用，上游不断（不触发新的 Edge 确认）",
                "discovery": "GET /json/version 返回标准发现 JSON（含 webSocketDebuggerUrl）",
                "query": {"wait": "握手前等待浏览器确认的最长秒数（默认 240；超时返回 503）"},
                "auth": "沿用 --token / --allow-ips；握手支持 Authorization: Bearer、X-CDP-Token 或 ?token=<令牌>",
                "protocol": "双向原样透传 CDP JSON-RPC 文本消息；支持 ping/pong、close、分片帧",
            },
            "endpoints": [
                {"method": "GET", "path": "/", "desc": "本说明：所有入口一览（不阻塞；借用期间也可用）"},
                {"method": "GET", "path": "/status", "desc": "连接状态 + 当前标签 targetId + 页面列表 + borrowed（不阻塞）"},
                {"method": "GET", "path": "/json/version", "desc": "CDP 发现端点：Browser 信息与 webSocketDebuggerUrl"},
                {"method": "GET", "path": "/targets", "desc": "列出 page target（id / type / title / url / attached）",
                 "query": {"all": "1 = 列出所有 target 类型（含非 page）"}},
                {"method": "GET", "path": "/use", "desc": "切换后续命令作用的标签页并返回 sessionId",
                 "query": {"target": "targetId；缺省沿用当前 session，没有则自动 attach 第一个 page"}},
                {"method": "GET", "path": "/session", "desc": "返回当前 sessionId 与 targetId",
                 "query": {"target": "可选：先切换到该 targetId"}},
                {"method": "GET", "path": "/open", "desc": "新开标签 → 导航 → 等加载完成 → 返回页面元信息",
                 "query": {"url": "目标 URL（默认 about:blank）", "shot": "可选：截图输出文件名"}},
                {"method": "GET", "path": "/nav", "desc": "当前标签导航 → 等加载完成 → 返回页面元信息",
                 "query": {"url": "目标 URL（默认 about:blank）", "shot": "可选：截图输出文件名"}},
                {"method": "GET|POST", "path": "/js",
                 "desc": "在当前标签执行 JS（Runtime.evaluate，returnByValue + awaitPromise）",
                 "query": {"expr": "JS 表达式（POST 用 JSON body：{\"expr\":..,\"timeout\":秒,\"awaitPromise\":bool}）",
                           "timeout": "超时秒数（默认 CDP_JS_TIMEOUT / 20s，上限 300s）"}},
                {"method": "GET|POST", "path": "/cdp",
                 "desc": "万能透传：任意 CDP 方法原样转发（无白名单），走同一条已授权 WS",
                 "query": {"method": "CDP 方法名（必填），如 Input.dispatchMouseEvent",
                           "params": "JSON 参数对象",
                           "sessionId": "可选：复用 /use、/session 返回的 sessionId",
                           "target": "可选：页面 targetId，自动 attach 拿 session",
                           "timeoutMs": "可选：超时毫秒（POST 也可用 timeout 秒），上限 600s"}},
                {"method": "GET", "path": "/shot", "desc": "当前标签截图（PNG 写入文件）",
                 "query": {"path": "输出文件路径（默认 shot.png）"}},
                {"method": "GET", "path": "/cookies", "desc": "浏览器级 cookie 统计（总数 / 域名数 / Top 20 域名）",
                 "query": {"full": "1 = 返回全部 cookie 明细"}},
                {"method": "GET", "path": "/quit", "desc": "退出守护进程"},
            ],
            "notes": "除 / 与 /status 外的接口在浏览器未就绪时最多等待 ?wait=<秒>（默认 240），超时返回 503。",
        }

    def route(self, path, q, method="GET", body=None):
        if path == "/":
            return self._index()
        if path == "/status":
            pages = []
            if cdp.ws is not None:
                try:
                    pages = [{"title": t.get("title"), "url": t.get("url")}
                             for t in cdp.send("Target.getTargets")["targetInfos"]
                             if t["type"] == "page"]
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": cdp.state == "up", "state": cdp.state, "error": cdp.err,
                    "current": cdp.target, "pages": pages, "borrowed": cdp.borrowed}
        if path == "/json/version":
            v = cdp.version_info or {}
            host = self.headers.get("Host") or f"{HTTP_HOST}:{HTTP_PORT}"
            return {
                "Browser": v.get("product", "edge-cdp-daemon"),
                "Protocol-Version": v.get("protocolVersion", "1.3"),
                "User-Agent": v.get("userAgent", ""),
                "V8-Version": v.get("jsVersion", ""),
                "WebKit-Version": "",
                "webSocketDebuggerUrl": f"ws://{host}/devtools/browser/edge-cdp-daemon",
            }
        if path == "/targets":
            ts = cdp.send("Target.getTargets")["targetInfos"]
            if not q.get("all"):
                ts = [t for t in ts if t["type"] == "page"]
            return {"ok": True, "targets": [
                {"id": t["targetId"], "type": t.get("type"), "title": t.get("title"),
                 "url": t.get("url"), "attached": bool(t.get("attached"))} for t in ts]}
        if path == "/use":
            return {"ok": True, "session": cdp.use(q.get("target"))}
        if path == "/session":
            sid = cdp.use(q.get("target"))
            return {"ok": True, "session": sid, "target": cdp.target}
        if path in ("/open", "/nav"):
            url = q.get("url", "about:blank")
            if path == "/open":
                cdp.attach(cdp.send("Target.createTarget", {"url": "about:blank"})["targetId"])
            cdp.with_session(lambda s: cdp.send("Page.navigate", {"url": url}, session=s))
            cdp.wait_ready()
            time.sleep(0.6)
            meta = cdp.meta()
            if q.get("shot"):
                meta["shot"] = cdp.shot(q["shot"])
            return {"ok": True, **meta}
        if path == "/js":
            b = body if isinstance(body, dict) else {}
            expr = b.get("expr") if b.get("expr") is not None else q.get("expr", "1")
            raw_to = b.get("timeout") if b.get("timeout") is not None else q.get("timeout")
            to = JS_TIMEOUT
            if raw_to is not None and raw_to != "":
                try:
                    to = min(300.0, max(1.0, float(raw_to)))
                except (TypeError, ValueError):
                    raise BadRequestError("timeout 应为数字（秒）") from None
            if b.get("awaitPromise") is not None:
                await_promise = bool(b.get("awaitPromise"))
            else:
                await_promise = q.get("await", "1") != "0"
            t0 = time.time()
            r = cdp.with_session(lambda s: cdp.send(
                "Runtime.evaluate",
                {"expression": expr, "returnByValue": True,
                 "awaitPromise": await_promise}, session=s, timeout=to))["result"]
            return {"ok": True, "value": r.get("value"), "type": r.get("type"),
                    "desc": r.get("description"),
                    "elapsedMs": int((time.time() - t0) * 1000)}
        if path == "/cdp":
            payload = body if isinstance(body, dict) else None
            if payload is None:
                payload = {
                    "method": q.get("method"),
                    "params": json.loads(q["params"]) if q.get("params") else {},
                    "sessionId": q.get("sessionId") or q.get("session"),
                    "target": q.get("target"),
                    "timeoutMs": q.get("timeoutMs"),
                    "timeout": q.get("timeout"),
                }
            m = payload.get("method")
            if not m:
                raise BadRequestError("missing method")
            params = payload.get("params") or {}
            sid = payload.get("sessionId") or payload.get("session") or None
            target = payload.get("target") or None
            if not sid and target:
                sid = cdp.send("Target.attachToTarget",
                               {"targetId": target, "flatten": True})["sessionId"]
            raw_to = payload.get("timeoutMs") if payload.get("timeoutMs") not in (None, "") else payload.get("timeout")
            to = max(COMMAND_TIMEOUT, 30.0)
            if raw_to not in (None, ""):
                try:
                    n = float(raw_to)
                except (TypeError, ValueError):
                    raise BadRequestError("timeout 应为数字") from None
                if n > 0:
                    sec = n / 1000.0 if payload.get("timeoutMs") not in (None, "") else n
                    to = min(600.0, max(0.5, sec))
            try:
                r = cdp.send(m, params, sid, to)
                return {"ok": True, "result": r}
            except CdpProtocolError as e:
                return {"ok": False, "cdpError": {"code": e.code, "message": e.cdp_message}}
        if path == "/shot":
            return {"ok": True, "path": cdp.shot(q.get("path") or "shot.png")}
        if path == "/cookies":
            cs = cdp.send("Storage.getCookies").get("cookies", [])
            if q.get("full"):
                return {"ok": True, "total": len(cs), "cookies": cs}
            dom = {}
            for c in cs:
                d = c["domain"].lstrip(".")
                dom[d] = dom.get(d, 0) + 1
            return {"ok": True, "total": len(cs), "domains": len(dom),
                    "top": sorted(dom.items(), key=lambda x: -x[1])[:20]}
        if path == "/quit":
            threading.Thread(target=lambda: (time.sleep(0.2), os._exit(0)), daemon=True).start()
            return {"ok": True, "bye": True}
        return {"ok": False, "error": "unknown path"}


def main():
    global PORT_FILE, HTTP_HOST, HTTP_PORT, CONNECT_TIMEOUT, AUTH_TOKEN, ALLOW_NETS, SHOT_DIR, cdp
    cfg = _parse_config()
    PORT_FILE = cfg["port_file"]
    HTTP_HOST = cfg["host"]
    HTTP_PORT = cfg["port"]
    CONNECT_TIMEOUT = cfg["connect_timeout"]
    AUTH_TOKEN = cfg["token"]
    ALLOW_NETS = cfg["allow_nets"]
    SHOT_DIR = cfg["shot_dir"]

    cdp = CDP()
    if not cfg["is_loopback"]:
        auth_desc = "token" if AUTH_TOKEN else "DISABLED (--no-auth)"
        ips_desc = cfg["allow_ips_raw"] or "*"
        print(
            f"[WARN] listening on non-loopback {HTTP_HOST}:{HTTP_PORT} "
            f"(auth={auth_desc}, allow_ips={ips_desc}, shot_dir={SHOT_DIR})",
            flush=True,
        )
    print(f"[daemon] http://{HTTP_HOST}:{HTTP_PORT}  DevToolsActivePort={PORT_FILE}", flush=True)
    QuietHTTPServer((HTTP_HOST, HTTP_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
