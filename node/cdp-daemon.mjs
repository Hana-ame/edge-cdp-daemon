#!/usr/bin/env node
/**
 * edge-cdp-daemon (Node 版, 零依赖, 单文件)
 *
 * 把一条已授权的 Edge / Chrome 调试 WebSocket 原样暴露为标准 CDP 接口，
 * 不多不少，跟浏览器调试端口完全一致：
 *   - HTTP  /json/version、/json/list、/json、/json/protocol、/json/new、
 *           /json/activate/<id>、/json/close/<id>、/ 等接口：透明代理到浏览器
 *           调试端口，响应里的 WebSocket URL 改写为守护进程自己的地址；
 *   - WS    /devtools/browser/<uuid>、/devtools/page/<targetId>：标准 CDP
 *           WebSocket 端点，消息格式与定义与浏览器完全一致（支持多个客户端）。
 *
 * 特性：
 *   - 仅绑定 127.0.0.1；Host 必须回环（否则 421）；带 Origin 的请求直接 403；
 *   - 默认启用 256-bit 随机 Bearer Token 鉴权（--token / CDP_DAEMON_TOKEN 可指定）；
 *   - --log <path> 仅记录元数据的 JSONL 审计日志；
 *   - 拦截 Browser.close（本地返回 {}）；客户端断开自动 detach 其 session 并销毁其创建的 BrowserContext；
 *   - --no-focus 给 Target.createTarget 注入 background:true，并屏蔽 Target.activateTarget / Page.bringToFront；
 *   - WebSocket 单帧/单消息上限 128 MB；
 *   - 与浏览器的 WebSocket 只在启动时连一次，永远不重连；上游断开即退出。
 *
 * 前置: edge://inspect -> Remote debugging -> 勾选 "Allow remote debugging for this browser instance"
 *      浏览器会在 user-data-dir 写 DevToolsActivePort: 第 1 行端口, 第 2 行 /devtools/browser/<uuid>
 *
 * 用法:
 *   node cdp-daemon.mjs
 *   node cdp-daemon.mjs --port 9412
 *   curl -H "Authorization: Bearer <token>" "http://127.0.0.1:9412/json/version"
 *
 * 环境变量（命令行 flag 优先级高于环境变量）:
 *   CDP_DAEMON_PORT         监听端口, 默认 9412 (--port)
 *   CDP_DAEMON_TOKEN        Bearer Token, 默认每次启动随机生成 256-bit hex (--token)
 *   CDP_DAEMON_LOG          仅元数据 JSONL 审计日志路径 (--log)
 *   CDP_DAEMON_NO_FOCUS     1/true 等价于 --no-focus
 *   CDP_DEVTOOLS_PORT_FILE  DevToolsActivePort 路径, 默认 Edge 稳定版默认目录
 *   CDP_CONNECT_TIMEOUT     握手等待人工确认的秒数, 默认 0 = 永久等待; >0 才限时
 */
import net from "node:net";
import http from "node:http";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

function defaultPortFile() {
  if (process.platform === "win32") {
    const base = process.env.LOCALAPPDATA || process.env.USERPROFILE || os.homedir();
    return path.join(base, "Microsoft", "Edge", "User Data", "DevToolsActivePort");
  }
  if (process.platform === "darwin") {
    return path.join(os.homedir(), "Library", "Application Support", "Microsoft Edge", "DevToolsActivePort");
  }
  return path.join(os.homedir(), ".config", "microsoft-edge", "DevToolsActivePort");
}

const DEFAULT_PORT_FILE = defaultPortFile();
const WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

function printHelp() {
  console.log(
    "用法: node cdp-daemon.mjs [options]\n\n" +
    "选项:\n" +
    "  --host <host>         监听地址（默认 0.0.0.0 或 CDP_DAEMON_HOST）\n" +
    "  --port <port>         监听端口（默认 9412 或 CDP_DAEMON_PORT）\n" +
    "  --token <token>       Bearer 鉴权令牌（默认不开启鉴权；显式指定或设 CDP_DAEMON_TOKEN 时开启）\n" +
    "  --log <path>          仅记录元数据的 JSONL 审计日志（覆盖 CDP_DAEMON_LOG）\n" +
    "  --no-focus            新标签页注入 background:true，屏蔽 Target.activateTarget / Page.bringToFront\n" +
    "  -h, --help            显示此帮助信息\n",
  );
}

function parseArgs(argv) {
  const opts = { host: null, port: null, token: null, log: null, noFocus: false };
  const valueFlags = { "--host": "host", "--port": "port", "--token": "token", "--log": "log" };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "-h" || arg === "--help") {
      printHelp();
      process.exit(0);
    } else if (arg === "--no-focus") {
      opts.noFocus = true;
    } else if (arg.includes("=") && valueFlags[arg.slice(0, arg.indexOf("="))]) {
      const idx = arg.indexOf("=");
      opts[valueFlags[arg.slice(0, idx)]] = arg.slice(idx + 1);
    } else if (valueFlags[arg]) {
      if (i + 1 >= argv.length) {
        console.error(`[daemon] 缺少参数值: ${arg}`);
        process.exit(2);
      }
      opts[valueFlags[arg]] = argv[++i];
    } else {
      console.error(`[daemon] 未知参数: ${arg}（使用 --help 查看用法）`);
      process.exit(2);
    }
  }
  return opts;
}

function envTruthy(raw) {
  return ["1", "true", "yes", "on"].includes(String(raw ?? "").trim().toLowerCase());
}

/** 握手等待确认超时（转为毫秒供 socket 使用）。0 / 负数 / inf / forever / 留空 → 0 = 永久等待 */
function parseConnectTimeout(raw) {
  const s = String(raw ?? "").trim().toLowerCase();
  if (s === "" || s === "0" || s === "inf" || s === "infinity" || s === "forever" || s === "never" || s === "none") return 0;
  const n = Number(s);
  if (!Number.isFinite(n)) {
    console.error(`[daemon] 无效的 CDP_CONNECT_TIMEOUT: ${raw}（秒数，0 或留空表示永久等待）`);
    process.exit(2);
  }
  return n > 0 ? Math.max(1, Math.round(n * 1000)) : 0;
}

function loadConfig() {
  const args = parseArgs(process.argv.slice(2));
  const port = args.port !== null ? Number(args.port) : Number(process.env.CDP_DAEMON_PORT || 9412);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    console.error(`[daemon] 无效端口: ${args.port ?? process.env.CDP_DAEMON_PORT}`);
    process.exit(2);
  }
  const token = args.token !== null ? String(args.token).trim() : String(process.env.CDP_DAEMON_TOKEN || "").trim();
  if (token && !/^[\x21-\x7e]+$/.test(token)) {
    console.error("[daemon] 无效 token：只能包含可见 ASCII 字符且不能含空白");
    process.exit(2);
  }
  const rawLog = args.log !== null ? args.log : (process.env.CDP_DAEMON_LOG || "");
  const logPath = String(rawLog).trim() || null;
  const noFocus = Boolean(args.noFocus) || envTruthy(process.env.CDP_DAEMON_NO_FOCUS);
  const host = String(args.host !== null ? args.host : (process.env.CDP_DAEMON_HOST || "0.0.0.0")).trim() || "0.0.0.0";
  return {
    portFile: process.env.CDP_DEVTOOLS_PORT_FILE || DEFAULT_PORT_FILE,
    host,
    port,
    token,
    logPath,
    noFocus,
    connectTimeout: parseConnectTimeout(process.env.CDP_CONNECT_TIMEOUT),
  };
}

const cfg = loadConfig();
const PORT_FILE = cfg.portFile;
const LISTEN_HOST = cfg.host;
const LISTEN_PORT = cfg.port;
const AUTH_TOKEN = cfg.token;
const AUDIT_LOG_PATH = cfg.logPath;
let AUDIT_FD = null;
const NO_FOCUS = cfg.noFocus;
const CONNECT_TIMEOUT = cfg.connectTimeout;
const MAX_WS_FRAME = 128 * 1024 * 1024;
const MAX_WS_MESSAGE = 128 * 1024 * 1024;
const MAX_HTTP_BODY = 64 * 1024 * 1024;
let BROWSER_PORT = 0;
let BROWSER_WS_PATH = "";
let upstream = null;

function stripQuery(target) {
  const s = String(target || "");
  const i = s.search(/[?#]/);
  return i >= 0 ? s.slice(0, i) : s;
}

function audit(event, fields = {}) {
  if (AUDIT_FD === null) return;
  const rec = { ts: new Date().toISOString(), event, ...fields };
  try {
    fs.writeSync(AUDIT_FD, JSON.stringify(rec) + "\n");
  } catch { /* ignore */ }
}

function auditHttp(req, status, reason) {
  const fields = {
    remote: normalizeRemote(req.socket && req.socket.remoteAddress),
    method: req.method || "",
    path: stripQuery(req.url),
    status,
  };
  if (reason) fields.reason = reason;
  audit("http", fields);
}

function isLoopbackListen() {
  const lh = String(LISTEN_HOST || "").trim().toLowerCase();
  return lh === "127.0.0.1" || lh === "localhost" || lh === "::1";
}

function isValidHostHeader(value) {
  if (typeof value !== "string") return false;
  const h = value.trim();
  if (!h || !/^[\x21-\x7e]+$/.test(h)) return false;
  if (h.startsWith("[")) {
    const end = h.indexOf("]");
    if (end < 1) return false;
    const rest = h.slice(end + 1);
    if (rest) {
      if (!/^:\d+$/.test(rest)) return false;
      const p = Number(rest.slice(1));
      if (!(p >= 1 && p <= 65535)) return false;
    }
    return true;
  }
  if ((h.match(/:/g) || []).length > 1) return false;
  const colon = h.lastIndexOf(":");
  if (colon >= 0) {
    const name = h.slice(0, colon);
    const ps = h.slice(colon + 1);
    if (!name || !/^\d+$/.test(ps)) return false;
    const p = Number(ps);
    if (!(p >= 1 && p <= 65535)) return false;
  }
  return true;
}

function isAllowedHost(value) {
  return isLoopbackListen() ? isLoopbackHost(value) : isValidHostHeader(value);
}

function isLoopbackHost(value) {
  if (typeof value !== "string") return false;
  const h = value.trim().toLowerCase();
  if (!h || /\s/.test(h)) return false;
  if (h.startsWith("[")) {
    const end = h.indexOf("]");
    if (end < 0) return false;
    const name = h.slice(1, end);
    const rest = h.slice(end + 1);
    if (rest) {
      if (!/^:\d+$/.test(rest)) return false;
      const p = Number(rest.slice(1));
      if (!(p >= 1 && p <= 65535)) return false;
    }
    return name === "::1";
  }
  if ((h.match(/:/g) || []).length > 1) return false;
  let name = h;
  const colon = h.lastIndexOf(":");
  if (colon >= 0) {
    name = h.slice(0, colon);
    const p = h.slice(colon + 1);
    if (!/^\d+$/.test(p)) return false;
    const pn = Number(p);
    if (!(pn >= 1 && pn <= 65535)) return false;
  }
  return name === "127.0.0.1" || name === "localhost";
}

function bearerOk(headerValue) {
  if (typeof headerValue !== "string") return false;
  const m = headerValue.trim().match(/^Bearer[ \t]+(.+)$/i);
  if (!m) return false;
  const got = Buffer.from(m[1].trim(), "utf8");
  const want = Buffer.from(AUTH_TOKEN, "utf8");
  return got.length === want.length && crypto.timingSafeEqual(got, want);
}

function normalizeRemote(addr) {
  if (!addr) return "";
  return String(addr).replace(/^::ffff:/i, "");
}

function countRawHeader(rawHeaders, lowerName) {
  if (!Array.isArray(rawHeaders)) return -1;
  let n = 0;
  for (let i = 0; i < rawHeaders.length; i += 2) {
    if (String(rawHeaders[i]).toLowerCase() === lowerName) n += 1;
  }
  return n;
}

/** 返回 {status, message, headers?} 或 null；顺序：Origin 403 -> Host 421 -> Token 401。 */
function securityReject(headers, rawHeaders = null) {
  const originCount = countRawHeader(rawHeaders, "origin");
  if (originCount > 0 || Object.prototype.hasOwnProperty.call(headers, "origin")) {
    return { status: 403, message: "cross-origin request forbidden: Origin header is not allowed", reason: "origin_header" };
  }
  const hostCount = countRawHeader(rawHeaders, "host");
  if ((hostCount >= 0 && hostCount !== 1) || typeof headers.host !== "string" || !isAllowedHost(headers.host)) {
    return {
      status: 421,
      message: isLoopbackListen()
        ? "misdirected request: Host must be a loopback address"
        : "misdirected request: invalid Host header",
      reason: "invalid_host",
    };
  }
  if (AUTH_TOKEN) {
    const authCount = countRawHeader(rawHeaders, "authorization");
    if ((authCount >= 0 && authCount !== 1) || typeof headers.authorization !== "string" || !bearerOk(headers.authorization)) {
      return {
        status: 401,
        message: 'unauthorized: auth is ON; pass header "Authorization: Bearer <token>" (configured via --token or CDP_DAEMON_TOKEN)',
        reason: "unauthorized",
        headers: { "WWW-Authenticate": "Bearer", "X-CDP-Daemon-Auth": "on" },
      };
    }
  }
  return null;
}

/** 增量缓冲读取器：避免大帧（最大 128MB）反复 Buffer.concat 造成 O(n²) 拷贝。 */
class SocketReader {
  constructor(sock, initialBuf = Buffer.alloc(0), onClose = null) {
    this.sock = sock;
    this.chunks = [];
    this.size = 0;
    this.waiters = [];
    this.closed = false;
    this.onClose = onClose;
    if (initialBuf && initialBuf.length) {
      this.chunks.push(initialBuf);
      this.size = initialBuf.length;
    }
    sock.on("data", (d) => {
      if (this.closed || !d || !d.length) return;
      this.chunks.push(d);
      this.size += d.length;
      this._wake();
    });
    const done = () => {
      if (this.closed) return;
      this.closed = true;
      this._wake();
      if (this.onClose) this.onClose();
    };
    sock.on("close", done);
    sock.on("end", done);
    sock.on("error", done);
  }

  _wake() {
    const ws = this.waiters;
    this.waiters = [];
    ws.forEach((w) => w());
  }

  markClosed() {
    if (this.closed) return;
    this.closed = true;
    this._wake();
  }

  async readN(n) {
    if (n === 0) return Buffer.alloc(0);
    while (this.size < n) {
      if (this.closed) throw new Error("连接已关闭");
      await new Promise((r) => this.waiters.push(r));
    }
    const out = Buffer.allocUnsafe(n);
    let off = 0;
    while (off < n) {
      const c = this.chunks[0];
      const take = Math.min(c.length, n - off);
      c.copy(out, off, 0, take);
      off += take;
      if (take === c.length) this.chunks.shift();
      else this.chunks[0] = c.subarray(take);
    }
    this.size -= n;
    return out;
  }
}

function frameHeader(opcode, n, masked) {
  if (n < 126) return Buffer.from([0x80 | opcode, (masked ? 0x80 : 0) | n]);
  if (n < 65536) {
    const head = Buffer.alloc(4);
    head[0] = 0x80 | opcode;
    head[1] = (masked ? 0x80 : 0) | 126;
    head.writeUInt16BE(n, 2);
    return head;
  }
  const head = Buffer.alloc(10);
  head[0] = 0x80 | opcode;
  head[1] = (masked ? 0x80 : 0) | 127;
  head.writeBigUInt64BE(BigInt(n), 2);
  return head;
}

class WS {
  constructor(sock, initialBuf = Buffer.alloc(0)) {
    this.sock = sock;
    this.closed = false;
    this.reader = new SocketReader(sock, initialBuf, () => { this.closed = true; });
  }

  /** 建立连接并完成 WebSocket 握手 */
  static async connect(wsUrl, timeout) {
    const rest = wsUrl.split("://")[1];
    const slash = rest.indexOf("/");
    const hostport = rest.slice(0, slash);
    const urlPath = rest.slice(slash);
    const [host, port] = hostport.includes(":")
      ? [hostport.slice(0, hostport.lastIndexOf(":")), Number(hostport.slice(hostport.lastIndexOf(":") + 1))]
      : [hostport, 80];

    const sock = net.connect({ host, port });
    // timeout=0 表示永久等待（等人工确认可能几分钟也可能更久），不设任何定时器
    if (timeout > 0) sock.setTimeout(timeout);
    await new Promise((res, rej) => {
      sock.once("connect", res);
      sock.once("error", rej);
      if (timeout > 0) sock.once("timeout", () => rej(new Error("connect timeout")));
    });
    sock.setTimeout(0);

    try {
      const key = crypto.randomBytes(16).toString("base64");
      // 关键: 不带 Origin 头, 否则浏览器 403 拒绝
      sock.write(
        `GET ${urlPath} HTTP/1.1\r\n` +
        `Host: ${host}:${port}\r\n` +
        "Upgrade: websocket\r\n" +
        "Connection: Upgrade\r\n" +
        `Sec-WebSocket-Key: ${key}\r\n` +
        "Sec-WebSocket-Version: 13\r\n\r\n",
      );

      let acc = Buffer.alloc(0);
      const rest2 = await new Promise((res, rej) => {
        let settled = false;
        const cleanup = () => {
          if (timer) clearTimeout(timer);
          sock.off("data", onData);
          sock.off("error", onErr);
          sock.off("close", onClose);
        };
        const done = (fn, val) => {
          if (settled) return;
          settled = true;
          cleanup();
          fn(val);
        };
        const onData = (d) => {
          acc = Buffer.concat([acc, d]);
          const i = acc.indexOf("\r\n\r\n");
          if (i >= 0) done(res, [acc.subarray(0, i).toString("utf8"), acc.subarray(i + 4)]);
        };
        const onErr = (e) => done(rej, e);
        const onClose = () => done(rej, new Error("握手连接已关闭"));
        const timer = timeout > 0
          ? setTimeout(() => done(rej, new Error("handshake timeout")), timeout)
          : null;
        sock.on("data", onData);
        sock.once("error", onErr);
        sock.once("close", onClose);
      });
      const [head, leftover] = rest2;
      if (!/ 101 /.test(head)) throw new Error("握手失败: " + head.slice(0, 300));
      const acceptLine = head.split("\r\n").find((l) => /^sec-websocket-accept:/i.test(l));
      const expected = crypto.createHash("sha1").update(key + WS_GUID).digest("base64");
      if (!acceptLine || acceptLine.slice(acceptLine.indexOf(":") + 1).trim() !== expected) {
        throw new Error("握手失败: bad Sec-WebSocket-Accept");
      }
      return new WS(sock, leftover);
    } catch (e) {
      try { sock.destroy(); } catch { /* ignore */ }
      throw e;
    }
  }

  _writeFrame(opcode, payload = Buffer.alloc(0)) {
    if (this.closed) throw new Error("连接已关闭");
    const n = payload.length;
    const head = frameHeader(opcode, n, true);
    const mask = crypto.randomBytes(4);
    const body = Buffer.allocUnsafe(n);
    for (let i = 0; i < n; i += 1) body[i] = payload[i] ^ mask[i % 4];
    this.sock.write(head);
    this.sock.write(mask);
    if (n) this.sock.write(body);
  }

  sendText(text) {
    this._writeFrame(0x1, Buffer.from(text, "utf8"));
  }

  sendPong(payload = Buffer.alloc(0)) {
    this._writeFrame(0xa, payload);
  }

  async readN(n) {
    return this.reader.readN(n);
  }

  async recvText() {
    const parts = [];
    let total = 0;
    for (;;) {
      const h = await this.readN(2);
      const fin = (h[0] & 0x80) !== 0;
      const op = h[0] & 0x0f;
      const masked = (h[1] & 0x80) !== 0;
      let len = h[1] & 0x7f;
      if (len === 126) len = (await this.readN(2)).readUInt16BE(0);
      else if (len === 127) len = Number((await this.readN(8)).readBigUInt64BE(0));
      if (len > MAX_WS_FRAME) throw new Error("ws frame too large");
      const mask = masked ? await this.readN(4) : null;
      const payload = await this.readN(len);
      if (mask) {
        for (let i = 0; i < payload.length; i += 1) payload[i] ^= mask[i % 4];
      }
      if (op === 0x8) throw new Error("收到关闭帧");
      if (op === 0x9) { this.sendPong(payload); continue; } // ping → pong
      if (op === 0xa) continue; // pong 忽略
      if (op === 0x0 || op === 0x1 || op === 0x2) {
        total += payload.length;
        if (total > MAX_WS_MESSAGE) throw new Error("ws message too large");
        parts.push(payload);
        if (fin) return Buffer.concat(parts).toString("utf8");
      } else {
        throw new Error(`unsupported ws opcode: ${op}`);
      }
    }
  }

  close() {
    this.reader.markClosed();
    try { this.sock.destroy(); } catch { /* ignore */ }
  }
}

/** 下游 WS 客户端连接（服务端方向）：发 unmasked 帧，收 masked 帧，处理 ping/pong/close。 */
class WsServerConn {
  constructor(sock, initialBuf = Buffer.alloc(0)) {
    this.sock = sock;
    this.parts = [];
    this.partsBytes = 0;
    this.closed = false;
    this.reader = new SocketReader(sock, initialBuf, () => {
      if (this.closed) return;
      this.closed = true;
      try { sock.destroy(); } catch { /* ignore */ }
    });
  }

  sendFrame(opcode, payload = Buffer.alloc(0)) {
    if (this.closed) return;
    const n = payload.length;
    try {
      this.sock.write(frameHeader(opcode, n, false));
      if (n) this.sock.write(payload);
    } catch { /* ignore */ }
  }

  sendText(text) {
    this.sendFrame(0x1, Buffer.from(text, "utf8"));
  }

  close(code = 1000, reason = "") {
    if (this.closed) return;
    const rb = reason ? Buffer.from(String(reason), "utf8").subarray(0, 120) : Buffer.alloc(0);
    const p = Buffer.alloc(2 + rb.length);
    p.writeUInt16BE(code, 0);
    if (rb.length) rb.copy(p, 2);
    this.sendFrame(0x8, p);
    this.closed = true;
    this.reader.markClosed();
    try { this.sock.end(); } catch { /* ignore */ }
    const t = setTimeout(() => { try { this.sock.destroy(); } catch { /* ignore */ } }, 200);
    t.unref?.();
  }

  async readN(n) {
    return this.reader.readN(n);
  }

  async recvText() {
    for (;;) {
      const h = await this.readN(2);
      const fin = (h[0] & 0x80) !== 0;
      const op = h[0] & 0x0f;
      const masked = (h[1] & 0x80) !== 0;
      let len = h[1] & 0x7f;
      if (len === 126) len = (await this.readN(2)).readUInt16BE(0);
      else if (len === 127) len = Number((await this.readN(8)).readBigUInt64BE(0));
      if (len > MAX_WS_FRAME) {
        this.close(1009);
        throw new Error("ws frame too large");
      }
      const mask = masked ? await this.readN(4) : null;
      let payload = await this.readN(len);
      if (mask) {
        for (let i = 0; i < payload.length; i += 1) payload[i] ^= mask[i % 4];
      }
      if (op === 0x8) {
        this.close(1000);
        throw new Error("客户端关闭");
      }
      if (op === 0x9) { this.sendFrame(0xa, payload); continue; } // ping → pong
      if (op === 0xa) continue; // pong 忽略
      if (op === 0x0 || op === 0x1 || op === 0x2) {
        this.parts.push(payload);
        this.partsBytes += payload.length;
        if (this.partsBytes > MAX_WS_MESSAGE) {
          this.close(1009, "message too big");
          throw new Error("ws message too large");
        }
        if (fin) {
          const all = Buffer.concat(this.parts);
          this.parts = [];
          this.partsBytes = 0;
          return all.toString("utf8");
        }
      } else {
        this.close(1002, "protocol error");
        throw new Error(`unsupported ws opcode: ${op}`);
      }
    }
  }
}

/** 在升级前的原始 socket 上回一个普通 HTTP 错误响应（握手阶段还没有 HTTP 响应对象）。 */
function rawHttpError(socket, code, message, extraHeaders = {}) {
  const reason = ({ 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
    413: "Payload Too Large", 421: "Misdirected Request", 500: "Internal Server Error", 502: "Bad Gateway" })[code] || "Error";
  const body = Buffer.from(message || reason, "utf8");
  try {
    let head = `HTTP/1.1 ${code} ${reason}\r\n` +
      "Content-Type: text/plain; charset=utf-8\r\n" +
      `Content-Length: ${body.length}\r\n`;
    for (const [k, v] of Object.entries(extraHeaders || {})) head += `${k}: ${v}\r\n`;
    head += "Connection: close\r\n\r\n";
    socket.write(head);
    socket.write(body);
  } catch { /* ignore */ }
  try { socket.end(); } catch { /* ignore */ }
  const t = setTimeout(() => { try { socket.destroy(); } catch { /* ignore */ } }, 200);
  t.unref?.();
}

class Client {
  /** 一个下游 CDP 客户端连接：browser 级（共享上游顶层通道）或 page 级（独占一个 session）。 */
  constructor(owner, wsConn, kind, mainSession = null, remote = "") {
    this.upstream = owner;
    this.wsConn = wsConn;
    this.kind = kind;
    this.mainSession = mainSession;
    this.remote = remote || "";
    this.owned = new Set();
    this.contexts = new Set();
    this.closed = false;
  }

  sendJson(obj) {
    if (this.closed) return;
    try { this.wsConn.sendText(JSON.stringify(obj)); } catch { /* ignore */ }
  }

  async run() {
    try {
      for (;;) {
        const raw = await this.wsConn.recvText();
        if (this.closed) break;
        this.upstream.handleClientText(this, raw);
      }
    } catch { /* disconnected */ }
    finally {
      try { this.wsConn.close(1000); } catch { /* ignore */ }
      this.upstream.cleanupClient(this);
    }
  }
}

class Upstream {
  /** 唯一一条 daemon → browser 的已授权 WebSocket；上游断开即退出，永远不重连。 */
  constructor(ws) {
    this.ws = ws;
    this.nextId = 0;
    this.pending = new Map();
    this.clients = new Set();
    this.browserClients = new Set();
    this.autoAttachClients = new Set();
    this.sessionOwner = new Map();
    this.closed = false;
    this._readLoop();
  }

  async _readLoop() {
    try {
      for (;;) {
        const raw = await this.ws.recvText();
        this._onText(raw);
      }
    } catch (e) {
      this._dead(`${e && e.name ? e.name : "Error"}: ${e && e.message ? e.message : e}`);
    }
  }

  _dead(why) {
    if (this.closed) return;
    this.closed = true;
    console.log(`[daemon] upstream closed: ${why}; exiting (never reconnect)`);
    try { server.close(); } catch { /* ignore */ }
    for (const c of [...this.clients]) {
      try { c.wsConn.close(1011, "upstream closed"); } catch { /* ignore */ }
    }
    this.clients.clear();
    this.browserClients.clear();
    this.autoAttachClients.clear();
    try { this.ws.close(); } catch { /* ignore */ }
    setTimeout(() => process.exit(1), 80);
  }

  _write(obj) {
    if (this.closed) return false;
    try {
      this.ws.sendText(JSON.stringify(obj));
      return true;
    } catch (e) {
      this._dead(`${e.name}: ${e.message}`);
      return false;
    }
  }

  sendFire(method, params = {}) {
    if (this.closed) return;
    const id = ++this.nextId;
    this.pending.set(id, { internal: true });
    this._write({ id, method, params });
  }

  invoke(method, params = {}, timeoutMs = 30000) {
    if (this.closed) return Promise.reject(new Error("upstream closed"));
    const id = ++this.nextId;
    return new Promise((resolve, reject) => {
      const entry = { internal: true, resolve, reject, timer: null };
      if (timeoutMs > 0) {
        entry.timer = setTimeout(() => {
          if (this.pending.get(id) !== entry) return;
          this.pending.delete(id);
          reject(new Error(`${method} timeout`));
        }, timeoutMs);
        entry.timer.unref?.();
      }
      this.pending.set(id, entry);
      if (!this._write({ id, method, params })) {
        if (entry.timer) clearTimeout(entry.timer);
        this.pending.delete(id);
        reject(new Error("upstream closed"));
      }
    });
  }

  _registerSession(sid, conn) {
    this.sessionOwner.set(sid, conn);
    conn.owned.add(sid);
  }

  addClient(conn, mainSession = null) {
    this.clients.add(conn);
    if (conn.kind === "browser") this.browserClients.add(conn);
    if (mainSession) this._registerSession(mainSession, conn);
  }

  cleanupClient(conn) {
    if (conn.closed) return;
    conn.closed = true;
    this.clients.delete(conn);
    this.browserClients.delete(conn);
    this.autoAttachClients.delete(conn);
    for (const [id, p] of [...this.pending]) {
      if (p.internal || p.conn !== conn) continue;
      if (p.method === "Target.createBrowserContext" || p.method === "Target.attachToTarget") {
        // 客户端可能已断开但响应还在路上：保留条目，收到响应后补发清理。
        p.conn = null;
      } else {
        this.pending.delete(id);
      }
    }
    const owned = [...conn.owned];
    conn.owned.clear();
    for (const sid of owned) {
      if (this.sessionOwner.get(sid) === conn) this.sessionOwner.delete(sid);
    }
    const contexts = [...conn.contexts];
    conn.contexts.clear();
    if (!this.closed) {
      for (const sid of owned) this.sendFire("Target.detachFromTarget", { sessionId: sid });
      for (const cid of contexts) this.sendFire("Target.disposeBrowserContext", { browserContextId: cid });
    }
    audit("ws_close", {
      remote: conn.remote,
      kind: conn.kind,
      sessions_detached: owned.length,
      contexts_disposed: contexts.length,
    });
  }

  _onText(raw) {
    let msg;
    try { msg = JSON.parse(raw); } catch { return; }
    if (!msg || typeof msg !== "object") return;
    if (msg.id != null) {
      const p = this.pending.get(msg.id);
      if (!p) return;
      this.pending.delete(msg.id);
      if (p.internal) {
        if (p.timer) clearTimeout(p.timer);
        if (p.resolve) {
          if (msg.error) {
            const err = new Error((msg.error && msg.error.message) || JSON.stringify(msg.error));
            err.cdpError = msg.error;
            p.reject(err);
          } else {
            p.resolve(msg.result || {});
          }
        }
        return;
      }
      const conn = p.conn;
      if (!conn || conn.closed) {
        if (!msg.error && msg.result && typeof msg.result === "object") {
          if (p.method === "Target.createBrowserContext"
              && typeof msg.result.browserContextId === "string" && msg.result.browserContextId) {
            this.sendFire("Target.disposeBrowserContext", { browserContextId: msg.result.browserContextId });
          } else if (p.method === "Target.attachToTarget"
              && typeof msg.result.sessionId === "string" && msg.result.sessionId) {
            this.sendFire("Target.detachFromTarget", { sessionId: msg.result.sessionId });
          }
        }
        return;
      }
      const out = { ...msg, id: p.origId };
      if (p.wrappedMain && out.sessionId === p.wrappedMain) delete out.sessionId;
      if (!msg.error && out.result && typeof out.result === "object") {
        if (typeof out.result.sessionId === "string" && out.result.sessionId) {
          if (!conn.closed) this._registerSession(out.result.sessionId, conn);
          else this.sendFire("Target.detachFromTarget", { sessionId: out.result.sessionId });
        }
        if (p.method === "Target.createBrowserContext"
            && typeof out.result.browserContextId === "string" && out.result.browserContextId) {
          if (!conn.closed) conn.contexts.add(out.result.browserContextId);
          else this.sendFire("Target.disposeBrowserContext", { browserContextId: out.result.browserContextId });
        }
      }
      if (!conn.closed) conn.sendJson(out);
      return;
    }
    this._onEvent(msg);
  }

  _onEvent(msg) {
    const method = msg.method;
    const params = (msg.params && typeof msg.params === "object") ? msg.params : {};
    const sid = msg.sessionId;
    if (sid != null) {
      const owner = this.sessionOwner.get(sid);
      if (method === "Target.attachedToTarget" && typeof params.sessionId === "string" && owner) {
        this._registerSession(params.sessionId, owner);
      } else if (method === "Target.detachedFromTarget" && typeof params.sessionId === "string") {
        const oc = this.sessionOwner.get(params.sessionId);
        if (oc) {
          this.sessionOwner.delete(params.sessionId);
          oc.owned.delete(params.sessionId);
        }
      }
      if (owner) {
        if (owner.kind === "page" && sid === owner.mainSession) {
          const out = { ...msg };
          delete out.sessionId;
          owner.sendJson(out);
        } else {
          owner.sendJson(msg);
        }
      } else {
        for (const c of [...this.browserClients]) c.sendJson(msg);
      }
      return;
    }
    // 浏览器顶层事件（无 sessionId）
    let targetOwner = null;
    if (method === "Target.attachedToTarget" && typeof params.sessionId === "string" && params.sessionId) {
      if (this.autoAttachClients.size === 1) {
        targetOwner = this.autoAttachClients.values().next().value;
        this._registerSession(params.sessionId, targetOwner);
      } else if (this.browserClients.size === 1) {
        targetOwner = this.browserClients.values().next().value;
        this._registerSession(params.sessionId, targetOwner);
      }
    } else if (method === "Target.detachedFromTarget" && typeof params.sessionId === "string") {
      const oc = this.sessionOwner.get(params.sessionId);
      if (oc) {
        this.sessionOwner.delete(params.sessionId);
        oc.owned.delete(params.sessionId);
      }
    }
    if (targetOwner && this.browserClients.size > 1) {
      targetOwner.sendJson(msg);
    } else {
      for (const c of [...this.browserClients]) c.sendJson(msg);
    }
  }

  handleClientText(conn, raw) {
    if (conn.closed || this.closed) return;
    let msg;
    try { msg = JSON.parse(raw); } catch { return; }
    if (!msg || typeof msg !== "object" || Array.isArray(msg)) return;
    const hasId = msg.id != null;
    const method = typeof msg.method === "string" ? msg.method : "";
    audit("cdp_request", { remote: conn.remote, kind: conn.kind, method });

    const localReply = (reason) => {
      audit("cdp_blocked", { remote: conn.remote, kind: conn.kind, method, reason });
      if (!hasId) return;
      const resp = { id: msg.id, result: {} };
      if (msg.sessionId != null) resp.sessionId = msg.sessionId;
      conn.sendJson(resp);
    };
    // 防误操作：脚本退出常发的 Browser.close 本地吞掉，绝不转发给日常浏览器（含无 id 消息）。
    if (method === "Browser.close") {
      localReply("browser_close");
      return;
    }
    // 防打扰：--no-focus 屏蔽抢焦点命令（含无 id 消息）。
    if (NO_FOCUS && (method === "Target.activateTarget" || method === "Page.bringToFront")) {
      localReply("no_focus");
      return;
    }

    const out = { ...msg };
    // 防打扰：--no-focus 为新标签页强制注入 background:true。
    if (NO_FOCUS && method === "Target.createTarget") {
      const params = (out.params && typeof out.params === "object" && !Array.isArray(out.params))
        ? { ...out.params } : {};
      params.background = true;
      out.params = params;
      audit("cdp_rewrite", { remote: conn.remote, kind: conn.kind, method, param: "background" });
    }
    if (conn.kind === "browser" && msg.sessionId == null && method === "Target.setAutoAttach"
        && out.params && typeof out.params === "object") {
      if (out.params.autoAttach === true) this.autoAttachClients.add(conn);
      else if (out.params.autoAttach === false) this.autoAttachClients.delete(conn);
    }
    if (method === "Target.disposeBrowserContext" && out.params && typeof out.params === "object") {
      if (typeof out.params.browserContextId === "string") conn.contexts.delete(out.params.browserContextId);
    }
    if (!hasId) {
      if (conn.kind === "page" && out.sessionId == null) {
        out.sessionId = conn.mainSession;
      }
      this._write(out);
      return;
    }
    const id = ++this.nextId;
    let wrappedMain = null;
    if (conn.kind === "page" && out.sessionId == null) {
      wrappedMain = conn.mainSession;
      out.sessionId = wrappedMain;
    }
    out.id = id;
    this.pending.set(id, { conn, origId: msg.id, wrappedMain, method });
    this._write(out);
  }
}

function injectRootAuthBanner(bodyBuf, upHeaders) {
  const plain = AUTH_TOKEN
    ? "[edge-cdp-daemon] Auth: ON. Configured via --token <key> or env CDP_DAEMON_TOKEN; clients pass header: Authorization: Bearer <key>"
    : "[edge-cdp-daemon] Auth: OFF (open mode). Enable via --token <key> or env CDP_DAEMON_TOKEN; clients pass header: Authorization: Bearer <key>";
  const htmlMsg = AUTH_TOKEN
    ? "[edge-cdp-daemon] Auth: ON. Configured via --token &lt;key&gt; or env CDP_DAEMON_TOKEN; clients pass header: Authorization: Bearer &lt;key&gt;"
    : "[edge-cdp-daemon] Auth: OFF (open mode). Enable via --token &lt;key&gt; or env CDP_DAEMON_TOKEN; clients pass header: Authorization: Bearer &lt;key&gt;";
  const ctype = String((upHeaders && upHeaders["content-type"]) || "").toLowerCase();
  const latin = bodyBuf.toString("latin1").toLowerCase();
  if (ctype.includes("html") || latin.includes("<html") || latin.includes("<body")) {
    const div = Buffer.from(
      '<div id="cdp-daemon-auth" style="padding:8px 12px;margin:0 0 12px 0;' +
      'background:#f4f4f5;border:1px solid #d4d4d8;font-family:monospace;font-size:13px;">' +
      htmlMsg + "</div>",
      "utf8",
    );
    const idx = latin.indexOf("<body");
    if (idx >= 0) {
      const gt = bodyBuf.indexOf(0x3e, idx); // '>'
      if (gt >= 0) {
        return Buffer.concat([bodyBuf.subarray(0, gt + 1), div, bodyBuf.subarray(gt + 1)]);
      }
    }
    return Buffer.concat([div, bodyBuf]);
  }
  return Buffer.concat([Buffer.from(plain + "\n", "utf8"), bodyBuf]);
}

function replaceBufAll(buf, fromStr, toStr) {
  const from = Buffer.from(fromStr, "latin1");
  if (!buf.includes(from)) return buf;
  return Buffer.from(buf.toString("latin1").split(fromStr).join(toStr), "latin1");
}

function synthTargetEntry(t, reqHost) {
  const tid = String(t.targetId || t.id || "");
  const entry = {
    description: t.description || "",
    devtoolsFrontendUrl: `devtools://devtools/bundled/inspector.html?ws=${reqHost}/devtools/page/${tid}`,
    id: tid,
    title: t.title || "",
    type: t.type || "",
    url: t.url || "",
    webSocketDebuggerUrl: `ws://${reqHost}/devtools/page/${tid}`,
  };
  for (const k of ["attached", "openerId", "browserContextId", "canAccessOpener"]) {
    if (t[k] !== undefined && t[k] !== null) entry[k] = t[k];
  }
  return entry;
}

// Edge's edge://inspect "Allow remote debugging" channel only serves the DevTools
// WebSocket and answers 404 to every HTTP endpoint. Synthesize the standard HTTP
// discovery/control API from browser-level CDP whenever upstream returns 404, so
// browserURL / connectOverCDP / Puppeteer / DevTools clients keep working. Normal
// browsers that serve HTTP (--remote-debugging-port) are still passed through.
async function synthJsonVersion(reqHost) {
  const body = { webSocketDebuggerUrl: `ws://${reqHost}${BROWSER_WS_PATH}` };
  try {
    if (upstream) {
      const r = (await upstream.invoke("Browser.getVersion", {}, 5000)) || {};
      for (const [src, dst] of [["product", "Browser"], ["protocolVersion", "Protocol-Version"],
        ["userAgent", "User-Agent"], ["jsVersion", "V8-Version"], ["revision", "WebKit-Version"]]) {
        if (typeof r[src] === "string" && r[src]) body[dst] = r[src];
      }
    }
  } catch { /* metadata is best-effort; webSocketDebuggerUrl alone is enough for CDP clients */ }
  return JSON.stringify(body);
}

async function synthJsonList(reqHost) {
  const items = [];
  try {
    if (upstream) {
      const r = (await upstream.invoke("Target.getTargets", {}, 5000)) || {};
      for (const t of r.targetInfos || []) {
        if (t && t.type !== "tab" && t.type !== "browser") items.push(synthTargetEntry(t, reqHost));
      }
    }
  } catch { /* empty list is still valid JSON */ }
  return JSON.stringify(items);
}

async function synthJsonProtocol() {
  let major = "1";
  let minor = "3";
  const domains = [];
  if (upstream) {
    try {
      const ver = (await upstream.invoke("Browser.getVersion", {}, 3000)) || {};
      const pv = ver.protocolVersion;
      if (typeof pv === "string" && pv) {
        const i = pv.indexOf(".");
        if (i >= 0) { major = pv.slice(0, i); minor = pv.slice(i + 1); } else major = pv;
      }
    } catch { /* best-effort */ }
    try {
      const r = (await upstream.invoke("Schema.getDomains", {}, 3000)) || {};
      for (const d of r.domains || []) {
        if (d && typeof d.name === "string" && d.name) {
          const x = { domain: d.name, description: "", experimental: false, deprecated: false };
          if (typeof d.version === "string" && d.version) x.version = d.version;
          domains.push(x);
        }
      }
    } catch { /* best-effort */ }
  }
  return JSON.stringify({ version: { major, minor }, domains });
}

async function synthJsonNew(reqHost, url) {
  const u = url || "about:blank";
  try {
    if (!upstream) throw new Error("upstream unavailable");
    const params = { url: u };
    if (NO_FOCUS) params.background = true;
    const r = (await upstream.invoke("Target.createTarget", params, 15000)) || {};
    if (typeof r.targetId !== "string" || !r.targetId) throw new Error("createTarget returned no targetId");
    return {
      status: 200,
      statusMessage: "OK",
      ctype: "application/json; charset=UTF-8",
      body: JSON.stringify(synthTargetEntry({ targetId: r.targetId, type: "page", title: "", url: u }, reqHost)),
    };
  } catch (e) {
    return {
      status: 500,
      statusMessage: "Internal Server Error",
      ctype: "text/plain; charset=UTF-8",
      body: `Failed to create target: ${e && e.message ? e.message : e}`,
    };
  }
}

async function synthActivate(tid) {
  try {
    if (!upstream) return false;
    await upstream.invoke("Target.activateTarget", { targetId: tid }, 5000);
    return true;
  } catch { return false; }
}

async function synthClose(tid) {
  try {
    if (!upstream) return false;
    const r = (await upstream.invoke("Target.closeTarget", { targetId: tid }, 10000)) || {};
    return r.success === true;
  } catch { return false; }
}

function synthRootHtml(reqHost) {
  return `<!doctype html><html><head><meta charset="utf-8"><title>Inspectable pages</title></head>` +
    `<body><h1>Inspectable pages</h1>` +
    `<p><a href="http://${reqHost}/json/version">/json/version</a></p>` +
    `<p><a href="http://${reqHost}/json/list">/json/list</a></p></body></html>`;
}

async function synthHttpResponse(req, reqPath, reqHost) {
  const method = req.method;
  const jsonType = "application/json; charset=UTF-8";
  const textType = "text/plain; charset=UTF-8";
  const mk = (status, statusMessage, ctype, body) => ({
    status,
    statusMessage,
    headers: { "content-type": ctype, "cache-control": "no-cache" },
    body: Buffer.from(body, "utf8"),
  });
  if ((method === "GET" || method === "HEAD") && reqPath === "/json/version") {
    return mk(200, "OK", jsonType, await synthJsonVersion(reqHost));
  }
  if ((method === "GET" || method === "HEAD") && (reqPath === "/json" || reqPath === "/json/list")) {
    return mk(200, "OK", jsonType, await synthJsonList(reqHost));
  }
  if ((method === "GET" || method === "HEAD") && reqPath === "/json/protocol") {
    return mk(200, "OK", jsonType, await synthJsonProtocol());
  }
  if ((method === "PUT" || method === "GET") && reqPath === "/json/new") {
    let url = "about:blank";
    try {
      const u = new URL(req.url, "http://localhost");
      const v = u.searchParams.get("url");
      if (v !== null) url = v;
    } catch { /* keep about:blank */ }
    const out = await synthJsonNew(reqHost, url);
    return mk(out.status, out.statusMessage, out.ctype, out.body);
  }
  if (method === "GET" && reqPath.startsWith("/json/activate/") && reqPath.length > "/json/activate/".length) {
    let tid;
    try { tid = decodeURIComponent(reqPath.slice("/json/activate/".length)); } catch { tid = reqPath.slice("/json/activate/".length); }
    return (await synthActivate(tid))
      ? mk(200, "OK", textType, "Target activated")
      : mk(404, "Not Found", textType, `No such target id: ${tid}`);
  }
  if (method === "GET" && reqPath.startsWith("/json/close/") && reqPath.length > "/json/close/".length) {
    let tid;
    try { tid = decodeURIComponent(reqPath.slice("/json/close/".length)); } catch { tid = reqPath.slice("/json/close/".length); }
    return (await synthClose(tid))
      ? mk(200, "OK", textType, "Target is closing")
      : mk(404, "Not Found", textType, `No such target id: ${tid}`);
  }
  if ((method === "GET" || method === "HEAD") && reqPath === "/") {
    return mk(200, "OK", "text/html; charset=UTF-8", synthRootHtml(reqHost));
  }
  return null;
}

function proxyHttp(req, res) {
  const reqPath = stripQuery(req.url);
  if (NO_FOCUS && reqPath.startsWith("/json/activate/")) {
    audit("cdp_blocked", {
      remote: normalizeRemote(req.socket && req.socket.remoteAddress),
      kind: "http",
      method: "Target.activateTarget",
      reason: "no_focus",
    });
    auditHttp(req, 200, "no_focus");
    sendHttpPlain(res, 200, "Target activated");
    return;
  }
  const clCount = countRawHeader(req.rawHeaders, "content-length");
  if (clCount > 1) {
    auditHttp(req, 400, "bad_request");
    sendHttpPlain(res, 400, "duplicate Content-Length header");
    return;
  }
  if (req.headers["content-length"] !== undefined) {
    const rawCl = String(req.headers["content-length"]).trim();
    if (!/^\d+$/.test(rawCl)) {
      auditHttp(req, 400, "bad_request");
      sendHttpPlain(res, 400, "invalid Content-Length");
      return;
    }
    if (Number(rawCl) > MAX_HTTP_BODY) {
      auditHttp(req, 413, "payload_too_large");
      sendHttpPlain(res, 413, "payload too large");
      return;
    }
  }
  const reqChunks = [];
  let reqBytes = 0;
  let reqAborted = false;
  req.on("data", (d) => {
    if (reqAborted) return;
    reqBytes += d.length;
    if (reqBytes > MAX_HTTP_BODY) {
      reqAborted = true;
      auditHttp(req, 413, "payload_too_large");
      sendHttpPlain(res, 413, "payload too large");
      try { req.destroy(); } catch { /* ignore */ }
      return;
    }
    reqChunks.push(d);
  });
  req.on("error", () => { reqAborted = true; });
  req.on("end", () => {
    if (reqAborted) return;
    const reqBody = Buffer.concat(reqChunks);
    const headers = {};
    for (const [k, v] of Object.entries(req.headers)) {
      if (["host", "connection", "proxy-connection", "keep-alive", "authorization",
        "transfer-encoding", "te", "trailer", "upgrade", "accept-encoding", "content-length"].includes(k)) {
        continue;
      }
      headers[k] = v;
    }
    headers.host = `127.0.0.1:${BROWSER_PORT}`;
    if (reqBody.length > 0 || req.headers["content-length"] !== undefined) {
      headers["content-length"] = String(reqBody.length);
    }
    let settled = false;
    const failUpstream = (e) => {
      if (settled) return;
      settled = true;
      if (res.headersSent) {
        try { res.destroy(); } catch { /* ignore */ }
      } else {
        try {
          res.writeHead(502, { "Content-Type": "text/plain; charset=utf-8", "Connection": "close" });
          res.end(`upstream debug port error: ${e && e.message ? e.message : e}`);
        } catch { /* ignore */ }
      }
      auditHttp(req, 502, "upstream_error");
    };
    const up = http.request({
      host: "127.0.0.1",
      port: BROWSER_PORT,
      method: req.method,
      path: req.url,
      headers,
      timeout: 60000,
    }, (upRes) => {
      const chunks = [];
      let respBytes = 0;
      upRes.on("data", (d) => {
        respBytes += d.length;
        if (respBytes > MAX_HTTP_BODY) {
          up.destroy(new Error("upstream response too large"));
          return;
        }
        chunks.push(d);
      });
      upRes.on("error", failUpstream);
      upRes.on("aborted", () => failUpstream(new Error("upstream response aborted")));
      upRes.on("end", async () => {
        if (settled) return;
        settled = true;
        let body = Buffer.concat(chunks);
        const reqHost = (req.headers.host || `127.0.0.1:${LISTEN_PORT}`).trim();
        let status = upRes.statusCode || 502;
        let statusMessage = upRes.statusMessage;
        let respHeaders = upRes.headers;
        let syn = null;
        if (status === 404) syn = await synthHttpResponse(req, reqPath, reqHost);
        if (syn) {
          status = syn.status;
          statusMessage = syn.statusMessage;
          respHeaders = syn.headers;
          body = syn.body;
          if (req.method === "GET" && reqPath === "/" && status === 200) {
            body = injectRootAuthBanner(body, {});
          }
        } else {
          for (const oldHost of [`127.0.0.1:${BROWSER_PORT}`, `localhost:${BROWSER_PORT}`, `[::1]:${BROWSER_PORT}`]) {
            body = replaceBufAll(body, oldHost, reqHost);
          }
          if (req.method === "GET" && reqPath === "/") {
            body = injectRootAuthBanner(body, upRes.headers);
          }
        }
        const outHeaders = {};
        for (const [k, v] of Object.entries(respHeaders)) {
          if (["transfer-encoding", "content-length", "connection", "keep-alive", "x-cdp-daemon-auth"].includes(k)) continue;
          outHeaders[k] = v;
        }
        if (reqPath === "/") {
          outHeaders["x-cdp-daemon-auth"] = AUTH_TOKEN ? "on" : "off";
        }
        outHeaders["content-length"] = String(body.length);
        try {
          if (statusMessage) res.writeHead(status, statusMessage, outHeaders);
          else res.writeHead(status, outHeaders);
          res.end(req.method === "HEAD" ? undefined : body);
        } catch { /* ignore */ }
        if (syn) auditHttp(req, status, "synthesized");
        else auditHttp(req, status);
      });
    });
    up.on("timeout", () => up.destroy(new Error("upstream timeout")));
    up.on("error", failUpstream);
    req.on("aborted", () => up.destroy());
    if (reqBody.length > 0) up.write(reqBody);
    up.end();
  });
}

function sendHttpPlain(res, code, message, extraHeaders = {}) {
  const body = Buffer.from(message || "", "utf8");
  try {
    res.writeHead(code, {
      "Content-Type": "text/plain; charset=utf-8",
      "Content-Length": body.length,
      "Connection": "close",
      ...extraHeaders,
    });
    res.end(body);
  } catch { /* ignore */ }
}

function handleHttp(req, res) {
  const rej = securityReject(req.headers, req.rawHeaders);
  if (rej) {
    auditHttp(req, rej.status, rej.reason);
    sendHttpPlain(res, rej.status, rej.message, rej.headers);
    return;
  }
  proxyHttp(req, res);
}

function startClient(socket, head, key, kind, mainSession, pathName = "") {
  if (socket.destroyed || upstream.closed) {
    if (mainSession && upstream && !upstream.closed) {
      upstream.sendFire("Target.detachFromTarget", { sessionId: mainSession });
    }
    return;
  }
  const accept = crypto.createHash("sha1").update(key + WS_GUID).digest("base64");
  try {
    socket.write(
      "HTTP/1.1 101 Switching Protocols\r\n" +
      "Upgrade: websocket\r\n" +
      "Connection: Upgrade\r\n" +
      `Sec-WebSocket-Accept: ${accept}\r\n\r\n`,
    );
  } catch {
    try { socket.destroy(); } catch { /* ignore */ }
    if (mainSession && !upstream.closed) {
      upstream.sendFire("Target.detachFromTarget", { sessionId: mainSession });
    }
    return;
  }
  const remote = normalizeRemote(socket.remoteAddress);
  const wsConn = new WsServerConn(socket, head);
  const conn = new Client(upstream, wsConn, kind, mainSession, remote);
  upstream.addClient(conn, mainSession);
  audit("ws_open", { remote, kind, path: pathName, status: 101 });
  conn.run();
}

function handleUpgrade(req, socket, head) {
  socket.on("error", () => {});
  const rej = securityReject(req.headers, req.rawHeaders);
  if (rej) {
    auditHttp(req, rej.status, rej.reason);
    return rawHttpError(socket, rej.status, rej.message, rej.headers);
  }
  let u;
  try { u = new URL(req.url, "http://localhost"); } catch {
    auditHttp(req, 400, "bad_url");
    return rawHttpError(socket, 400, "bad request url");
  }
  const key = req.headers["sec-websocket-key"];
  if (!key) {
    auditHttp(req, 400, "missing_key");
    return rawHttpError(socket, 400, "missing Sec-WebSocket-Key");
  }

  if (u.pathname === BROWSER_WS_PATH) {
    return startClient(socket, head, key, "browser", null, u.pathname);
  }
  if (u.pathname.startsWith("/devtools/page/") && u.pathname.length > "/devtools/page/".length) {
    let targetId;
    try {
      targetId = decodeURIComponent(u.pathname.slice("/devtools/page/".length));
    } catch {
      auditHttp(req, 400, "bad_url");
      return rawHttpError(socket, 400, "bad request url");
    }
    upstream.invoke("Target.attachToTarget", { targetId, flatten: true }, 30000)
      .then((r) => {
        const sid = r && r.sessionId;
        if (typeof sid !== "string" || !sid) {
          auditHttp(req, 404, "no_such_target");
          rawHttpError(socket, 404, `no such target: ${targetId}`);
          return;
        }
        startClient(socket, head, key, "page", sid, u.pathname);
      })
      .catch((e) => {
        auditHttp(req, 404, "no_such_target");
        rawHttpError(socket, 404, `no such target: ${targetId} (${e.message})`);
      });
    return undefined;
  }
  auditHttp(req, 404, "unknown_ws_path");
  return rawHttpError(socket, 404, "unknown websocket path");
}

const server = http.createServer(handleHttp);
server.on("upgrade", handleUpgrade);

async function main() {
  if (AUDIT_LOG_PATH) {
    try {
      AUDIT_FD = fs.openSync(AUDIT_LOG_PATH, "a");
    } catch (e) {
      console.error(`[daemon] cannot open audit log ${AUDIT_LOG_PATH}: ${e.message}`);
      process.exit(1);
    }
  }
  let lines;
  try {
    lines = fs.readFileSync(PORT_FILE, "utf8").split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
    BROWSER_PORT = Number(lines[0]);
    BROWSER_WS_PATH = lines[1];
    if (!Number.isInteger(BROWSER_PORT) || BROWSER_PORT < 1 || BROWSER_PORT > 65535) {
      throw new Error("invalid port");
    }
    if (!BROWSER_WS_PATH || !BROWSER_WS_PATH.startsWith("/")) {
      throw new Error("invalid websocket path");
    }
  } catch (e) {
    console.error(`[daemon] cannot read DevToolsActivePort ${PORT_FILE}: ${e.message}`);
    process.exit(1);
  }

  console.log(`[daemon] connecting ws://127.0.0.1:${BROWSER_PORT}${BROWSER_WS_PATH} ...`);
  let ws;
  try {
    ws = await WS.connect(`ws://127.0.0.1:${BROWSER_PORT}${BROWSER_WS_PATH}`, CONNECT_TIMEOUT);
  } catch (e) {
    console.error(`[daemon] connect failed: ${e.name}: ${e.message}`);
    process.exit(1);
  }

  upstream = new Upstream(ws);
  if (AUTH_TOKEN) {
    console.log("[daemon] auth: ON (Bearer token configured via --token / CDP_DAEMON_TOKEN)");
  } else {
    console.log("[daemon] auth: OFF (open mode; set --token or CDP_DAEMON_TOKEN to enable Bearer auth)");
  }
  audit("startup", { listen: `http://${LISTEN_HOST}:${LISTEN_PORT}`, auth: AUTH_TOKEN ? "bearer" : "none", no_focus: NO_FOCUS });
  console.log(
    `[daemon] connected (never reconnects); listening http://${LISTEN_HOST}:${LISTEN_PORT} ` +
    (AUTH_TOKEN ? "(Bearer auth ON)" : "(auth OFF)"),
  );
  server.on("error", (e) => {
    console.error(`[daemon] listen failed: ${e.message}`);
    process.exit(1);
  });
  server.listen(LISTEN_PORT, LISTEN_HOST);
}

main();