#!/usr/bin/env node
/**
 * edge-cdp-daemon (Node 版, 零依赖, 单文件)
 *
 * 复用一条已授权的 Edge / Chrome 调试 WebSocket，通过本地 HTTP 提供命令接口，
 * 并在同一端口提供 WebSocket 转发端点（Upgrade），让 Playwright / Puppeteer 等
 * 标准 CDP 客户端也能直接复用这条连接，
 * 避免每次自动化都新建连接（新版浏览器对默认 profile 的每条调试连接都要人工确认）。
 *
 * 前置: edge://inspect -> Remote debugging -> 勾选 "Allow remote debugging for this browser instance"
 *      浏览器会在 user-data-dir 写 DevToolsActivePort: 第 1 行端口, 第 2 行 /devtools/browser/<uuid>
 *
 * 用法:
 *   node cdp-daemon.mjs
 *   node cdp-daemon.mjs --public --token your-secret
 *   node cdp-daemon.mjs --host 0.0.0.0 --token your-secret --allow-ips 127.0.0.1,172.16.0.0/12
 *   curl "http://127.0.0.1:9412/status"
 *   curl "http://127.0.0.1:9412/open?url=https://example.com&shot=a.png"
 *   curl --get --data-urlencode "expr=document.title" "http://127.0.0.1:9412/js"
 *
 * WebSocket 转发（标准 CDP 客户端直连，独占模式：同一时刻只允许一个 WS 客户端，
 * 期间除 /status、/quit 外的 HTTP 命令接口返回 409；客户端断开不会断上游连接）:
 *   ws://127.0.0.1:9412/                     # 任意路径均可
 *   curl "http://127.0.0.1:9412/json/version"   # 返回 webSocketDebuggerUrl，供 connectOverCDP 发现
 *
 * 环境变量（命令行 flag 优先级高于环境变量）:
 *   CDP_DAEMON_HOST         监听地址, 默认 127.0.0.1 (--host)
 *   CDP_ALLOW_LAN           设为 1/true 时监听 0.0.0.0 (--public / --listen-all)
 *   CDP_DAEMON_PORT         HTTP 端口, 默认 9412 (--port)
 *   CDP_DAEMON_TOKEN        访问令牌, 非本机监听时强制要求 (--token)
 *   CDP_ALLOW_IPS           来源 IP/CIDR 白名单, 逗号分隔 (--allow-ips)
 *   CDP_SHOT_DIR            截图输出目录限制, 非本机监听时默认当前目录 (--shot-dir)
 *   CDP_INSECURE_NO_AUTH    设为 1/true 允许非本机无令牌监听, 慎用 (--no-auth)
 *   CDP_DEVTOOLS_PORT_FILE  DevToolsActivePort 路径, 默认 Edge 稳定版默认目录
 *   CDP_CONNECT_TIMEOUT     握手等待人工确认的毫秒数, 默认 0 = 永久等待（不超时）; >0 才限时
 *   CDP_COMMAND_TIMEOUT     单条 CDP 命令超时毫秒数, 默认 15000（超时不会断开连接）
 *   CDP_JS_TIMEOUT          /js 默认超时毫秒数, 默认 20000；可用 ?timeout=<秒> 覆盖
 */
import net from "node:net";
import http from "node:http";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const DEFAULT_PORT_FILE = path.join(
  process.env.LOCALAPPDATA || os.homedir(),
  "Microsoft", "Edge", "User Data", "DevToolsActivePort",
);

// 守护进程内部 CDP 请求 id 从这里开始编号，与 WebSocket 客户端自己的 1,2,3... 错开，
// 超时后迟到的响应不会和客户端自己的 id 撞号。
const CDP_ID_BASE = 1_000_000_000;
const WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

const envBool = (name) => ["1", "true", "yes", "on"].includes((process.env[name] || "").trim().toLowerCase());

function isLoopbackHost(host) {
  const h = host.trim().toLowerCase();
  if (h === "localhost" || h === "::1") return true;
  const v4 = h.startsWith("::ffff:") ? h.slice(7) : h;
  if (net.isIPv4(v4)) {
    return Number(v4.split(".")[0]) === 127;
  }
  return false;
}

function printHelp() {
  console.log(
    "用法: node cdp-daemon.mjs [options]\n\n" +
    "选项:\n" +
    "  --host <addr>         监听地址（默认 127.0.0.1；覆盖 CDP_DAEMON_HOST 与 --public）\n" +
    "  --public, --listen-all  监听 0.0.0.0（等价于 CDP_ALLOW_LAN=1）\n" +
    "  --port <port>         HTTP 端口（默认 9412 或 CDP_DAEMON_PORT）\n" +
    "  --token <str>         访问令牌（覆盖 CDP_DAEMON_TOKEN）\n" +
    "  --allow-ips <csv>     来源 IP/CIDR 白名单，逗号分隔（覆盖 CDP_ALLOW_IPS）\n" +
    "  --shot-dir <dir>      限制截图输出目录（覆盖 CDP_SHOT_DIR；非本机监听时默认当前目录）\n" +
    "  --no-auth             显式允许非本机地址无令牌监听（危险，仅限隔离内网）\n" +
    "  -h, --help            显示此帮助信息\n",
  );
}

function parseArgs(argv) {
  const opts = {
    host: null,
    public: false,
    port: null,
    token: null,
    allowIps: null,
    shotDir: null,
    noAuth: false,
  };
  const valueFlags = {
    "--host": "host",
    "--port": "port",
    "--token": "token",
    "--allow-ips": "allowIps",
    "--shot-dir": "shotDir",
  };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "-h" || arg === "--help") {
      printHelp();
      process.exit(0);
    } else if (arg === "--public" || arg === "--listen-all") {
      opts.public = true;
    } else if (arg === "--no-auth") {
      opts.noAuth = true;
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

function buildAllowList(raw) {
  if (!raw || !raw.trim()) return null;
  const list = new net.BlockList();
  for (const part of raw.split(",")) {
    const item = part.trim();
    if (!item) continue;
    if (item.includes("/")) {
      const [addr, prefixStr] = item.split("/");
      const prefix = Number(prefixStr);
      const family = net.isIPv6(addr) ? "ipv6" : (net.isIPv4(addr) ? "ipv4" : null);
      if (!family || !Number.isInteger(prefix) || prefix < 0 || prefix > (family === "ipv6" ? 128 : 32)) {
        throw new Error(`无效 CIDR: ${item}`);
      }
      list.addSubnet(addr, prefix, family);
    } else {
      const family = net.isIPv6(item) ? "ipv6" : (net.isIPv4(item) ? "ipv4" : null);
      if (!family) throw new Error(`无效 IP: ${item}`);
      list.addAddress(item, family);
    }
  }
  return list;
}

/** 握手等待确认超时（毫秒）。0 / 负数 / inf / forever / 留空 → 0 = 永久等待 */
function parseConnectTimeout(raw) {
  const s = String(raw ?? "").trim().toLowerCase();
  if (s === "" || s === "0" || s === "inf" || s === "infinity" || s === "forever" || s === "never" || s === "none") return 0;
  const n = Number(s);
  if (!Number.isFinite(n)) return 0;
  return n > 0 ? n : 0;
}

function loadConfig() {
  const args = parseArgs(process.argv.slice(2));
  const envHost = (process.env.CDP_DAEMON_HOST || "").trim();
  const allowLan = args.public || envBool("CDP_ALLOW_LAN");
  let host;
  if (args.host !== null) host = args.host.trim();
  else if (envHost) host = envHost;
  else if (allowLan) host = "0.0.0.0";
  else host = "127.0.0.1";

  const port = args.port !== null ? Number(args.port) : Number(process.env.CDP_DAEMON_PORT || 9412);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    console.error(`[daemon] 无效端口: ${args.port ?? process.env.CDP_DAEMON_PORT}`);
    process.exit(2);
  }

  const token = args.token !== null ? args.token : (process.env.CDP_DAEMON_TOKEN || "");
  const allowIpsRaw = args.allowIps !== null ? args.allowIps : (process.env.CDP_ALLOW_IPS || "");
  const noAuth = args.noAuth || envBool("CDP_INSECURE_NO_AUTH");
  const shotDirRaw = args.shotDir !== null ? args.shotDir.trim() : (process.env.CDP_SHOT_DIR || "").trim();

  let allowList = null;
  try {
    allowList = buildAllowList(allowIpsRaw);
  } catch (e) {
    console.error(`[daemon] 无效的 --allow-ips / CDP_ALLOW_IPS: ${e.message}`);
    process.exit(2);
  }

  const isLoopback = isLoopbackHost(host);
  if (!isLoopback && !token && !noAuth) {
    console.error(
      `[daemon] 拒绝启动：监听非本机地址 ${host} 时必须设置访问令牌，防止局域网未授权接管浏览器。\n` +
      "  推荐用法：node cdp-daemon.mjs --public --token <你的密钥>\n" +
      "  或设置环境变量：CDP_ALLOW_LAN=1 CDP_DAEMON_TOKEN=<你的密钥>\n" +
      "  如确需在隔离内网免密监听，请显式追加 --no-auth（或 CDP_INSECURE_NO_AUTH=1）。",
    );
    process.exit(2);
  }

  let shotDir = null;
  if (shotDirRaw) {
    shotDir = fs.existsSync(shotDirRaw) ? fs.realpathSync(shotDirRaw) : path.resolve(shotDirRaw);
  } else if (!isLoopback) {
    shotDir = fs.realpathSync(process.cwd());
  }

  return {
    portFile: process.env.CDP_DEVTOOLS_PORT_FILE || DEFAULT_PORT_FILE,
    host,
    port,
    connectTimeout: parseConnectTimeout(process.env.CDP_CONNECT_TIMEOUT),
    commandTimeout: Math.max(1000, Number(process.env.CDP_COMMAND_TIMEOUT || 15000) || 15000),
    jsTimeout: Math.max(1000, Number(process.env.CDP_JS_TIMEOUT || 20000) || 20000),
    token,
    allowList,
    allowIpsRaw,
    noAuth,
    isLoopback,
    shotDir,
  };
}

const cfg = loadConfig();
const PORT_FILE = cfg.portFile;
const HTTP_HOST = cfg.host;
const HTTP_PORT = cfg.port;
const CONNECT_TIMEOUT = cfg.connectTimeout;
const COMMAND_TIMEOUT = cfg.commandTimeout;
const JS_TIMEOUT = cfg.jsTimeout;
const AUTH_TOKEN = cfg.token;
const ALLOW_LIST = cfg.allowList;
const SHOT_DIR = cfg.shotDir;

class BadRequestError extends Error {}

/** WebSocket 客户端正在独占这条上游连接：HTTP 命令接口暂时不可用（返回 409） */
class CdpBusyError extends Error {
  constructor(message) {
    super(message || "busy: WebSocket 客户端正在独占这条连接（断开 WS 后恢复 HTTP）");
    this.name = "CdpBusyError";
  }
}

/** CDP 协议层错误（JSON-RPC error 响应）：WebSocket 本身仍然健康，不应触发 drop/重连 */
class CdpProtocolError extends Error {
  constructor(method, error) {
    super(`${method} -> ${typeof error === "object" && error !== null ? JSON.stringify(error) : String(error)}`);
    this.name = "CdpProtocolError";
    this.method = method;
    this.code = error && typeof error === "object" ? error.code : undefined;
    this.cdpMessage = error && typeof error === "object" ? String(error.message || "") : String(error || "");
    // 选中的标签被关掉后 sessionId 失效：重新 attach 到存活标签即可，不需要重连
    this.sessionLost = this.code === -32001
      || /session with given id not found|no target with given id|target closed/i.test(this.cdpMessage);
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

class WS {
  constructor(sock, initialBuf = Buffer.alloc(0)) {
    this.sock = sock;
    this.buf = initialBuf;
    this.waiters = [];
    this.closed = false;
    this.sock.on("data", (d) => {
      this.buf = Buffer.concat([this.buf, d]);
      const ws = this.waiters;
      this.waiters = [];
      ws.forEach((w) => w());
    });
    const done = () => {
      this.closed = true;
      const ws = this.waiters;
      this.waiters = [];
      ws.forEach((w) => w());
    };
    this.sock.on("close", done);
    this.sock.on("error", done);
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

    const key = crypto.randomBytes(16).toString("base64");
    // 关键: 不带 Origin 头, 否则浏览器 403 拒绝
    sock.write(
      `GET ${urlPath} HTTP/1.1\r\n` +
      `Host: ${host}:${port}\r\n` +
      `Upgrade: websocket\r\n` +
      `Connection: Upgrade\r\n` +
      `Sec-WebSocket-Key: ${key}\r\n` +
      `Sec-WebSocket-Version: 13\r\n\r\n`,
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
    return new WS(sock, leftover);
  }

  sendText(text) {
    const data = Buffer.from(text, "utf8");
    const n = data.length;
    let head;
    if (n < 126) {
      head = Buffer.from([0x81, 0x80 | n]);
    } else if (n < 65536) {
      head = Buffer.alloc(4);
      head[0] = 0x81; head[1] = 0x80 | 126; head.writeUInt16BE(n, 2);
    } else {
      head = Buffer.alloc(10);
      head[0] = 0x81; head[1] = 0x80 | 127; head.writeBigUInt64BE(BigInt(n), 2);
    }
    const mask = crypto.randomBytes(4);
    const masked = Buffer.allocUnsafe(n);
    for (let i = 0; i < n; i += 1) masked[i] = data[i] ^ mask[i % 4];
    this.sock.write(Buffer.concat([head, mask, masked]));
  }

  async readN(n) {
    while (this.buf.length < n) {
      if (this.closed) throw new Error("连接已关闭");
      await new Promise((r) => this.waiters.push(r));
    }
    const out = this.buf.subarray(0, n);
    this.buf = this.buf.subarray(n);
    return out;
  }

  async recvText() {
    const parts = [];
    for (;;) {
      const h = await this.readN(2);
      const fin = (h[0] & 0x80) !== 0;
      const op = h[0] & 0x0f;
      let len = h[1] & 0x7f;
      if (len === 126) len = (await this.readN(2)).readUInt16BE(0);
      else if (len === 127) len = Number((await this.readN(8)).readBigUInt64BE(0));
      const payload = await this.readN(len);
      if (op === 0x8) throw new Error("收到关闭帧");
      if (op === 0x9 || op === 0xa) continue; // ping/pong
      if (op === 0x0 || op === 0x1 || op === 0x2) parts.push(payload);
      if (fin) return Buffer.concat(parts).toString("utf8");
    }
  }

  close() {
    try { this.sock.destroy(); } catch { /* ignore */ }
  }
}

/** 下游 WS 客户端连接（服务端方向）：发 unmasked 帧，收 masked 帧，处理 ping/pong/close。 */
class WsServerConn {
  constructor(sock, initialBuf = Buffer.alloc(0)) {
    this.sock = sock;
    this.buf = initialBuf;
    this.waiters = [];
    this.parts = [];
    this.closed = false;
    sock.on("data", (d) => {
      this.buf = Buffer.concat([this.buf, d]);
      this._wake();
    });
    const done = () => {
      if (this.closed) return;
      this.closed = true;
      this._wake();
      try { sock.destroy(); } catch { /* ignore */ }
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

  sendFrame(opcode, payload = Buffer.alloc(0)) {
    if (this.closed) return;
    const n = payload.length;
    let head;
    if (n < 126) {
      head = Buffer.from([0x80 | opcode, n]);
    } else if (n < 65536) {
      head = Buffer.alloc(4);
      head[0] = 0x80 | opcode; head[1] = 126; head.writeUInt16BE(n, 2);
    } else {
      head = Buffer.alloc(10);
      head[0] = 0x80 | opcode; head[1] = 127; head.writeBigUInt64BE(BigInt(n), 2);
    }
    try { this.sock.write(Buffer.concat([head, payload])); } catch { /* ignore */ }
  }

  sendText(text) {
    this.sendFrame(0x1, Buffer.from(text, "utf8"));
  }

  close(code = 1000) {
    if (this.closed) return;
    const p = Buffer.alloc(2);
    p.writeUInt16BE(code, 0);
    this.sendFrame(0x8, p);
    this.closed = true;
    this._wake();
    try { this.sock.end(); } catch { /* ignore */ }
    const t = setTimeout(() => { try { this.sock.destroy(); } catch { /* ignore */ } }, 200);
    t.unref?.();
  }

  async readN(n) {
    while (this.buf.length < n) {
      if (this.closed) throw new Error("连接已关闭");
      await new Promise((r) => this.waiters.push(r));
    }
    const out = this.buf.subarray(0, n);
    this.buf = this.buf.subarray(n);
    return out;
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
      const mask = masked ? await this.readN(4) : null;
      let payload = await this.readN(len);
      if (mask) {
        payload = Buffer.from(payload); // readN 返回的是视图，先拷贝再解码 mask
        for (let i = 0; i < payload.length; i += 1) payload[i] ^= mask[i % 4];
      }
      if (op === 0x8) {
        this.close(1000);
        throw new Error("客户端关闭");
      }
      if (op === 0x9) { this.sendFrame(0xa, payload); continue; } // ping → pong
      if (op === 0xa) continue; // pong 忽略
      if (op === 0x0 || op === 0x1 || op === 0x2) this.parts.push(payload);
      if (fin) {
        const all = Buffer.concat(this.parts);
        this.parts = [];
        return all.toString("utf8");
      }
    }
  }
}

/** 在升级前的原始 socket 上回一个普通 HTTP 错误响应（握手阶段还没有 HTTP 响应对象）。 */
function rawHttpError(socket, code, message) {
  const reason = ({ 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
    404: "Not Found", 409: "Conflict", 503: "Service Unavailable" })[code] || "Error";
  const body = Buffer.from(JSON.stringify({ ok: false, error: message }), "utf8");
  const extra = code === 401 ? "WWW-Authenticate: Bearer\r\n" : "";
  try {
    socket.write(
      `HTTP/1.1 ${code} ${reason}\r\n` +
      "Content-Type: application/json; charset=utf-8\r\n" +
      `Content-Length: ${body.length}\r\n` +
      extra +
      "Connection: close\r\n\r\n",
    );
    socket.write(body);
  } catch { /* ignore */ }
  try { socket.end(); } catch { /* ignore */ }
  const t = setTimeout(() => { try { socket.destroy(); } catch { /* ignore */ } }, 200);
  t.unref?.();
}

class CDP {
  constructor() {
    this.ws = null;
    this.id = CDP_ID_BASE;
    this.session = null;
    this.target = null;
    this.state = "connecting";
    this.err = "";
    // 并发在途命令表：id -> { resolve, reject, timer, method, session }
    // 读循环按 id 派发响应，因此单条命令（例如卡住的 awaitPromise）超时不会堵死后续请求。
    this.pending = new Map();
    this.useChain = Promise.resolve();
    this.borrowClient = null;   // 正在独占上游连接的 WS 客户端（WsServerConn）
    this.borrowPending = false; // WS 借用建立中：拒绝新的 HTTP 命令
    this.clientIds = new Set(); // 当前 WS 客户端已发出的请求 id
    this.versionInfo = {};      // Browser.getVersion 的结果，/json/version 用
    this._connectLoop();
  }

  _rejectAllPending(err) {
    for (const [, p] of this.pending) {
      if (p.timer) clearTimeout(p.timer);
      try { p.reject(err instanceof Error ? err : new Error(String(err))); } catch { /* ignore */ }
    }
    this.pending.clear();
  }

  async _readLoop(ws) {
    try {
      for (;;) {
        const raw = await ws.recvText();
        let msg;
        try { msg = JSON.parse(raw); } catch { continue; }
        if (msg.id == null) { // CDP 事件：WS 客户端独占期间原样转发
          if (this.borrowClient) this.borrowClient.sendText(raw);
          continue;
        }
        const p = this.pending.get(msg.id);
        if (!p) {
          // 不是守护进程自己的命令 → 属于 WS 客户端就转发（迟到的守护进程响应直接丢弃）
          if (this.borrowClient && this.clientIds.has(msg.id)) {
            this.clientIds.delete(msg.id);
            this.borrowClient.sendText(raw);
          }
          continue;
        }
        this.pending.delete(msg.id);
        if (p.timer) clearTimeout(p.timer);
        if (msg.error) {
          const err = new CdpProtocolError(p.method, msg.error);
          if (p.session && p.session === this.session && err.sessionLost) {
            this.session = null;
            this.target = null;
          }
          p.reject(err);
        } else {
          p.resolve(msg.result || {});
        }
      }
    } catch (e) {
      if (this.ws === ws) this.drop(`${e.name}: ${e.message}`);
      else this._rejectAllPending(e);
    }
  }

  async _connectLoop() {
    for (;;) {
      if (this.ws) { await sleep(1000); continue; }
      this.state = "connecting"; this.err = "";
      let ws = null;
      try {
        const lines = fs.readFileSync(PORT_FILE, "utf8").split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
        ws = await WS.connect(`ws://127.0.0.1:${lines[0]}${lines[1]}`, CONNECT_TIMEOUT);
        this.ws = ws; this.session = null; this.target = null;
        this._readLoop(ws);
        const v = await this.send("Browser.getVersion", {}, null, COMMAND_TIMEOUT);
        if (this.ws !== ws) continue;
        this.versionInfo = v || {};
        this.state = "up";
        console.log(`[daemon] connected: ${v.product} @ port ${lines[0]}`);
      } catch (e) {
        if (ws) { try { ws.close(); } catch { /* ignore */ } }
        if (this.ws === ws) this.ws = null;
        this._rejectAllPending(e);
        this.state = "down"; this.err = `${e.name}: ${e.message}`;
        console.log(`[daemon] connect failed: ${this.err}`);
        await sleep(5000);
      }
    }
  }

  drop(why) {
    const ws = this.ws;
    this.ws = null;
    if (ws) { try { ws.close(); } catch { /* ignore */ } }
    this.state = "down"; this.err = why;
    this._rejectAllPending(new Error(`连接已断开: ${why}`));
    if (this.borrowClient) {
      const c = this.borrowClient;
      this.borrowClient = null;
      this.clientIds.clear();
      this.session = null;
      this.target = null;
      try { c.close(1011); } catch { /* ignore */ }
    }
    console.log(`[daemon] dropped: ${why}`);
  }

  /** 借用前先 detach 守护进程自己维护的 session，避免下游客户端收到我们的 session 事件。 */
  async detachOwnSession() {
    const sid = this.session;
    this.session = null;
    this.target = null;
    if (!sid) return;
    try {
      await this.send("Target.detachFromTarget", { sessionId: sid }, null, 5000, true);
    } catch { /* ignore */ }
  }

  /** WS 客户端断开：只结束借用并清掉可能被客户端改过的状态，绝不关闭上游连接。 */
  endBorrow(conn) {
    if (this.borrowClient !== conn) return;
    this.borrowClient = null;
    this.clientIds.clear();
    this.session = null;
    this.target = null;
  }

  /**
   * 并发发送：按 id 匹配响应，每条命令有独立超时。
   * 超时只拒绝当前 Promise 并从 pending 中移除，不关闭 WebSocket（关闭会触发重新授权）。
   */
  send(method, params = {}, session = null, timeoutMs = COMMAND_TIMEOUT, force = false) {
    return new Promise((resolve, reject) => {
      if (!force && (this.borrowClient || this.borrowPending)) {
        reject(new CdpBusyError());
        return;
      }
      const ws = this.ws;
      if (!ws) {
        reject(new Error("尚未连接到浏览器（等待人工确认）"));
        return;
      }
      this.id += 1;
      const id = this.id;
      const msg = { id, method, params };
      if (session) msg.sessionId = session;
      const entry = { resolve, reject, method, session, timer: null };
      if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
        entry.timer = setTimeout(() => {
          if (this.pending.get(id) !== entry) return;
          this.pending.delete(id);
          const e = new Error(`CDP 命令超时（${method}，${timeoutMs}ms）`);
          e.name = "CdpTimeoutError";
          e.isTimeout = true;
          reject(e);
        }, timeoutMs);
      }
      this.pending.set(id, entry);
      try {
        ws.sendText(JSON.stringify(msg));
      } catch (e) {
        if (entry.timer) clearTimeout(entry.timer);
        this.pending.delete(id);
        if (this.ws === ws) this.drop(`${e.name}: ${e.message}`);
        reject(e);
      }
    });
  }

  async attach(targetId) {
    this.target = targetId;
    try {
      this.session = (await this.send("Target.attachToTarget", { targetId, flatten: true })).sessionId;
      await this.send("Page.enable", {}, this.session);
      await this.send("Runtime.enable", {}, this.session);
    } catch (e) {
      if (e instanceof CdpProtocolError) { this.session = null; this.target = null; }
      throw e;
    }
    return this.session;
  }

  async use(targetId) {
    const run = async () => {
      if (targetId) return this.attach(targetId);
      if (!this.session) {
        const ts = await this.send("Target.getTargets");
        const pages = ts.targetInfos.filter((t) => t.type === "page");
        const tid = pages.length
          ? pages[0].targetId
          : (await this.send("Target.createTarget", { url: "about:blank" })).targetId;
        await this.attach(tid);
      }
      return this.session;
    };
    const p = this.useChain.then(run, run);
    this.useChain = p.catch(() => {});
    return p;
  }

  /**
   * 带 session 执行命令；若选中的标签刚好被关掉（-32001 会话失效），
   * 清掉失效 session 并自动 attach 到一个还活着的标签重试一次 —— 全程复用同一条 WebSocket。
   */
  async withSession(fn) {
    const s = await this.use();
    try {
      return await fn(s);
    } catch (e) {
      if (!(e instanceof CdpProtocolError) || !e.sessionLost) throw e;
      if (this.session === s) { this.session = null; this.target = null; }
      return fn(await this.use());
    }
  }

  async waitReady(timeout = 30000) {
    const end = Date.now() + timeout;
    while (Date.now() < end) {
      try {
        const done = await this.withSession(async (s) => {
          const r = await this.send("Runtime.evaluate",
            { expression: "document.readyState", returnByValue: true }, s, 5000);
          return r.result?.value === "complete";
        });
        if (done) return true;
      } catch { /* target 可能在切换 */ }
      await sleep(400);
    }
    return false;
  }

  async meta() {
    const expr = "JSON.stringify({url:location.href,title:document.title,"
      + "chars:document.body?document.body.innerText.length:0,"
      + "text:document.body?document.body.innerText.replace(/\\s+/g,' ').slice(0,300):''})";
    const r = await this.withSession((s) => this.send("Runtime.evaluate",
      { expression: expr, returnByValue: true }, s, Math.max(COMMAND_TIMEOUT, 8000)));
    return JSON.parse(r.result.value);
  }

  _resolveShotPath(file) {
    if (!SHOT_DIR) {
      return path.isAbsolute(file) ? file : path.resolve(process.cwd(), file);
    }
    const candidate = path.isAbsolute(file) ? path.resolve(file) : path.resolve(SHOT_DIR, file);
    const parent = path.dirname(candidate);
    const realParent = fs.existsSync(parent) ? fs.realpathSync(parent) : parent;
    const resolved = path.join(realParent, path.basename(candidate));
    const rel = path.relative(SHOT_DIR, resolved);
    if (!rel || rel.startsWith("..") || path.isAbsolute(rel)) {
      throw new BadRequestError("shot path outside allowed directory");
    }
    return resolved;
  }

  async shot(file) {
    const out = this._resolveShotPath(file);
    const r = await this.withSession((s) => this.send("Page.captureScreenshot",
      { format: "png" }, s, Math.max(COMMAND_TIMEOUT, 20000)));
    fs.writeFileSync(out, Buffer.from(r.data, "base64"));
    return out;
  }
}

const cdp = new CDP();
const waitReady = async (ms) => {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (cdp.state === "up") return true;
    await sleep(200);
  }
  return false;
};

function timingSafeEqualStr(a, b) {
  const ba = Buffer.from(a, "utf8");
  const bb = Buffer.from(b, "utf8");
  return ba.length === bb.length && crypto.timingSafeEqual(ba, bb);
}

function checkAccess(req, reply) {
  if (ALLOW_LIST) {
    const rawIp = req.socket.remoteAddress || "";
    const ip = rawIp.startsWith("::ffff:") ? rawIp.slice(7) : rawIp;
    const family = net.isIPv6(ip) ? "ipv6" : (net.isIPv4(ip) ? "ipv4" : null);
    if (!family || !ALLOW_LIST.check(ip, family)) {
      reply({ ok: false, error: "forbidden" }, 403);
      return false;
    }
  }
  if (AUTH_TOKEN) {
    const auth = String(req.headers.authorization || "");
    const tok = auth.slice(0, 7).toLowerCase() === "bearer "
      ? auth.slice(7).trim()
      : String(req.headers["x-cdp-token"] || "").trim();
    if (!timingSafeEqualStr(tok, AUTH_TOKEN)) {
      reply({ ok: false, error: "unauthorized" }, 401, { "WWW-Authenticate": "Bearer" });
      return false;
    }
  }
  return true;
}

/** 升级（WS 握手）请求的访问检查：返回 null 表示通过，否则 { code, error }。 */
function checkUpgradeAccess(req, q) {
  if (ALLOW_LIST) {
    const rawIp = req.socket.remoteAddress || "";
    const ip = rawIp.startsWith("::ffff:") ? rawIp.slice(7) : rawIp;
    const family = net.isIPv6(ip) ? "ipv6" : (net.isIPv4(ip) ? "ipv4" : null);
    if (!family || !ALLOW_LIST.check(ip, family)) return { code: 403, error: "forbidden" };
  }
  if (AUTH_TOKEN) {
    const auth = String(req.headers.authorization || "");
    let tok = auth.slice(0, 7).toLowerCase() === "bearer "
      ? auth.slice(7).trim()
      : String(req.headers["x-cdp-token"] || "").trim();
    // 浏览器端 WebSocket 不能自定义 header，允许 ?token= 传令牌
    if (!tok && q && q.token) tok = String(q.token);
    if (!timingSafeEqualStr(tok, AUTH_TOKEN)) return { code: 401, error: "unauthorized" };
  }
  return null;
}

function readBody(req, limit = 2 * 1024 * 1024) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on("data", (c) => {
      size += c.length;
      if (size > limit) {
        reject(new BadRequestError("request body too large"));
        return;
      }
      chunks.push(c);
    });
    req.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    req.on("error", reject);
  });
}

/** GET / 的入口说明（所有 HTTP 接口 + WS 转发端点一览）。 */
function indexPayload(req) {
  const host = req.headers.host || `${HTTP_HOST}:${HTTP_PORT}`;
  return {
    ok: true,
    name: "edge-cdp-daemon",
    description: "复用一条已授权的 Edge / Chrome 调试 WebSocket；同一端口提供 HTTP 命令接口与 WebSocket 转发端点。",
    state: cdp.state,
    websocket: {
      url: `ws://${host}/`,
      path: "任意路径均可（如 / 或 /devtools/browser/edge-cdp-daemon）",
      mode: "独占借用：同一时刻只允许一个 WS 客户端；借用期间除 /、/status、/quit、/json/version 外的 HTTP 命令接口返回 409；客户端断开只结束借用，上游不断（不触发新的 Edge 确认）",
      discovery: "GET /json/version 返回标准发现 JSON（含 webSocketDebuggerUrl）",
      query: { wait: "握手前等待浏览器确认的最长秒数（默认 240；超时返回 503）" },
      auth: "沿用 --token / --allow-ips；握手支持 Authorization: Bearer、X-CDP-Token 或 ?token=<令牌>",
      protocol: "双向原样透传 CDP JSON-RPC 文本消息；支持 ping/pong、close、分片帧",
    },
    endpoints: [
      { method: "GET", path: "/", desc: "本说明：所有入口一览（不阻塞；借用期间也可用）" },
      { method: "GET", path: "/status", desc: "连接状态 + 当前标签 targetId + 页面列表 + borrowed + pending（不阻塞）" },
      { method: "GET", path: "/json/version", desc: "CDP 发现端点：Browser 信息与 webSocketDebuggerUrl" },
      { method: "GET", path: "/targets", desc: "列出 page target（id / type / title / url / attached）",
        query: { all: "1 = 列出所有 target 类型（含非 page）" } },
      { method: "GET", path: "/use", desc: "切换后续命令作用的标签页并返回 sessionId",
        query: { target: "targetId；缺省沿用当前 session，没有则自动 attach 第一个 page" } },
      { method: "GET", path: "/session", desc: "返回当前 sessionId 与 targetId",
        query: { target: "可选：先切换到该 targetId" } },
      { method: "GET", path: "/open", desc: "新开标签 → 导航 → 等加载完成 → 返回页面元信息",
        query: { url: "目标 URL（默认 about:blank）", shot: "可选：截图输出文件名" } },
      { method: "GET", path: "/nav", desc: "当前标签导航 → 等加载完成 → 返回页面元信息",
        query: { url: "目标 URL（默认 about:blank）", shot: "可选：截图输出文件名" } },
      { method: "GET|POST", path: "/js",
        desc: "在当前标签执行 JS（Runtime.evaluate，returnByValue + awaitPromise）",
        query: { expr: "JS 表达式（POST 用 JSON body：{\"expr\":..,\"timeout\":秒,\"awaitPromise\":bool}）",
          timeout: "超时秒数（默认 CDP_JS_TIMEOUT / 20s，上限 300s）" } },
      { method: "GET|POST", path: "/cdp",
        desc: "万能透传：任意 CDP 方法原样转发（无白名单），走同一条已授权 WS",
        query: { method: "CDP 方法名（必填），如 Input.dispatchMouseEvent",
          params: "JSON 参数对象",
          sessionId: "可选：复用 /use、/session 返回的 sessionId",
          target: "可选：页面 targetId，自动 attach 拿 session",
          timeoutMs: "可选：超时毫秒（POST 也可用 timeout 秒），上限 600s" } },
      { method: "GET", path: "/shot", desc: "当前标签截图（PNG 写入文件）",
        query: { path: "输出文件路径（默认 shot.png）" } },
      { method: "GET", path: "/cookies", desc: "浏览器级 cookie 统计（总数 / 域名数 / Top 20 域名）",
        query: { full: "1 = 返回全部 cookie 明细" } },
      { method: "GET", path: "/quit", desc: "退出守护进程" },
    ],
    notes: "除 / 与 /status 外的接口在浏览器未就绪时最多等待 ?wait=<秒>（默认 240），超时返回 503。",
  };
}

// 允许大的 GET expr（默认 16KB 限制太容易触发 431）；更推荐 POST /js JSON body。
const server = http.createServer({ maxHeaderSize: 128 * 1024 }, async (req, res) => {
  const u = new URL(req.url, "http://127.0.0.1");
  const q = Object.fromEntries(u.searchParams);
  const reply = (obj, code = 200, extraHeaders = {}) => {
    if (res.writableEnded) return;
    const body = Buffer.from(JSON.stringify(obj), "utf8");
    res.writeHead(code, {
      "Content-Type": "application/json; charset=utf-8",
      "Content-Length": body.length,
      ...extraHeaders,
    });
    res.end(body);
  };

  if (!checkAccess(req, reply)) return undefined;

  try {
    let postBody = null;
    if (req.method === "POST" && (u.pathname === "/js" || u.pathname === "/cdp")) {
      const raw = await readBody(req);
      try {
        postBody = raw.trim() ? JSON.parse(raw) : {};
      } catch {
        return reply({ ok: false, error: "invalid JSON body" }, 400);
      }
    }
    if (u.pathname !== "/status" && u.pathname !== "/") {
      const ms = Number(q.wait || 240) * 1000;
      if (!(await waitReady(ms))) {
        return reply({ ok: false, state: cdp.state, error: `等待浏览器确认超时：${cdp.err}` }, 503);
      }
    }
    const p = u.pathname;
    if (p === "/") return reply(indexPayload(req));
    if (p === "/status") {
      let pages = [];
      if (cdp.ws) {
        try {
          const ts = await cdp.send("Target.getTargets", {}, null, 1000);
          pages = ts.targetInfos.filter((t) => t.type === "page").map((t) => ({ title: t.title, url: t.url }));
        } catch { /* 浏览器无响应也不影响状态返回 */ }
      }
      return reply({
        ok: cdp.state === "up", state: cdp.state, error: cdp.err,
        current: cdp.target, pages, pending: cdp.pending.size,
        borrowed: !!(cdp.borrowClient || cdp.borrowPending),
      });
    }
    if (p === "/json/version") {
      const v = cdp.versionInfo || {};
      const host = req.headers.host || `${HTTP_HOST}:${HTTP_PORT}`;
      return reply({
        Browser: v.product || "edge-cdp-daemon",
        "Protocol-Version": v.protocolVersion || "1.3",
        "User-Agent": v.userAgent || "",
        "V8-Version": v.jsVersion || "",
        "WebKit-Version": "",
        webSocketDebuggerUrl: `ws://${host}/devtools/browser/edge-cdp-daemon`,
      });
    }
    if (p === "/targets") {
      const ts = await cdp.send("Target.getTargets", {}, null, 8000);
      const list = q.all ? ts.targetInfos : ts.targetInfos.filter((t) => t.type === "page");
      return reply({
        ok: true,
        targets: list.map((t) => ({ id: t.targetId, type: t.type, title: t.title, url: t.url, attached: !!t.attached })),
      });
    }
    if (p === "/use") return reply({ ok: true, session: await cdp.use(q.target) });
    // 万能透传：/cdp 不设白名单，任意 CDP 域名/方法原样转发（Input.* / Target.* / Page.* / Network.* / DOM.* /
    // Browser.* / Emulation.* / Storage.* / Fetch.* ... 全部可用），走同一条已授权 WebSocket。
    //   POST /cdp  {"method":"Input.dispatchMouseEvent","params":{...},
    //               "sessionId":"<sid>"(或 session:") | "target":"<id>"(自动 attach),
    //               "timeoutMs":30000}(或 timeout:<秒>)
    //   GET  /cdp?method=Browser.getVersion&params=<urlencoded json>&sessionId=<sid>&target=<id>&timeoutMs=...
    // 返回 {"ok":true,"result":<CDP 原始 result>}；CDP 返回错误时 {"ok":false,"cdpError":{"code":..,"message":..}}
    if (p === "/cdp") {
      let payload = postBody;
      if (!payload) {
        if (!q.method) return reply({ ok: false, error: "missing method" }, 400);
        payload = {
          method: q.method,
          params: q.params ? JSON.parse(q.params) : {},
          sessionId: q.sessionId ?? q.session ?? null,
          target: q.target || null,
          timeoutMs: q.timeoutMs ?? q.timeout,
        };
      }
      const { method, params = {}, target = null } = payload;
      if (!method) return reply({ ok: false, error: "missing method" }, 400);
      let sid = payload.sessionId ?? payload.session ?? null;
      if (!sid && target) sid = (await cdp.send("Target.attachToTarget", { targetId: target, flatten: true })).sessionId;
      const rawTo = payload.timeoutMs ?? payload.timeout;
      let to = Math.max(COMMAND_TIMEOUT, 30000);
      if (rawTo != null && rawTo !== "") {
        const n = Number(rawTo);
        if (Number.isFinite(n) && n > 0) to = Math.min(600000, Math.max(500, payload.timeoutMs != null ? n : n * 1000));
      }
      try {
        const r = await cdp.send(method, params, sid || undefined, to);
        return reply({ ok: true, result: r });
      } catch (e) {
        if (e instanceof CdpProtocolError) {
          return reply({ ok: false, cdpError: { code: e.code ?? null, message: e.cdpMessage || String(e) } });
        }
        throw e;
      }
    }
    if (p === "/session") {
      const sid = await cdp.use(q.target);
      return reply({ ok: true, session: sid, target: cdp.target });
    }
    if (p === "/open" || p === "/nav") {
      if (p === "/open") {
        const { targetId } = await cdp.send("Target.createTarget", { url: "about:blank" });
        await cdp.attach(targetId);
      }
      await cdp.withSession((s) => cdp.send("Page.navigate", { url: q.url || "about:blank" }, s));
      await cdp.waitReady();
      await sleep(600);
      const meta = await cdp.meta();
      if (q.shot) meta.shot = await cdp.shot(q.shot);
      return reply({ ok: true, ...meta });
    }
    if (p === "/js") {
      const body = postBody || {};
      const expr = body.expr != null ? body.expr : (q.expr != null ? q.expr : "1");
      let timeoutMs = JS_TIMEOUT;
      const rawTimeout = body.timeout != null ? body.timeout : q.timeout;
      if (rawTimeout != null && rawTimeout !== "") {
        const sec = Number(rawTimeout);
        if (Number.isFinite(sec) && sec > 0) {
          timeoutMs = Math.min(300000, Math.max(1000, Math.round(sec * 1000)));
        }
      }
      const awaitPromise = body.awaitPromise != null ? !!body.awaitPromise : q.await !== "0";
      const t0 = Date.now();
      const r = await cdp.withSession((s) => cdp.send("Runtime.evaluate",
        { expression: String(expr), returnByValue: true, awaitPromise }, s, timeoutMs));
      return reply({
        ok: true, value: r.result?.value, type: r.result?.type, desc: r.result?.description,
        elapsedMs: Date.now() - t0,
      });
    }
    if (p === "/shot") return reply({ ok: true, path: await cdp.shot(q.path || "shot.png") });
    if (p === "/cookies") {
      const { cookies = [] } = await cdp.send("Storage.getCookies");
      if (q.full) return reply({ ok: true, total: cookies.length, cookies });
      const dom = {};
      for (const c of cookies) {
        const d = c.domain.replace(/^\./, "");
        dom[d] = (dom[d] || 0) + 1;
      }
      const top = Object.entries(dom).sort((a, b) => b[1] - a[1]).slice(0, 20);
      return reply({ ok: true, total: cookies.length, domains: Object.keys(dom).length, top });
    }
    if (p === "/quit") {
      reply({ ok: true, bye: true });
      setTimeout(() => process.exit(0), 200);
      return undefined;
    }
    return reply({ ok: false, error: "unknown path" }, 404);
  } catch (e) {
    if (e instanceof CdpBusyError) {
      return reply({ ok: false, error: e.message }, 409);
    }
    if (e instanceof BadRequestError) {
      return reply({ ok: false, error: e.message }, 400);
    }
    if (e && e.isTimeout) {
      return reply({ ok: false, state: cdp.state, timeout: true, error: e.message }, 504);
    }
    return reply({ ok: false, state: cdp.state, error: `${e.name}: ${e.message}` }, 500);
  }
});

// ---------------------------------------------------------------------------
// WebSocket 转发端点（与 HTTP 同端口）：HTTP Upgrade → 把这条已授权的上游 WS
// 独占借给一个标准 CDP 客户端（Playwright connectOverCDP / Puppeteer / 任意 ws 客户端）。
// 客户端断开只结束借用（上游连接保持不变，不触发新的 Edge 确认），期间 HTTP 命令 409。
// ---------------------------------------------------------------------------
const wsAccept = (key) => crypto.createHash("sha1").update(key + WS_GUID).digest("base64");

server.on("upgrade", async (req, socket, head) => {
  // 升级前的裸 socket 还没有任何 error 监听：握手被拒/客户端提前 RST 时别让整个进程崩掉
  socket.on("error", () => { /* ignore */ });
  try {
    const u = new URL(req.url || "/", "http://127.0.0.1");
    const q = Object.fromEntries(u.searchParams);
    const deny = checkUpgradeAccess(req, q);
    if (deny) return rawHttpError(socket, deny.code, deny.error);
    const key = String(req.headers["sec-websocket-key"] || "").trim();
    if (!key) return rawHttpError(socket, 400, "missing Sec-WebSocket-Key");
    const busyMsg = "busy: 已有 WebSocket 客户端在独占这条连接（断开后自动恢复）";
    if (cdp.borrowClient || cdp.borrowPending) return rawHttpError(socket, 409, busyMsg);
    const waitSec = Number(q.wait ?? 240);
    if (!(await waitReady(Number.isFinite(waitSec) ? waitSec * 1000 : 240000))) {
      return rawHttpError(socket, 503, `等待浏览器确认超时：${cdp.err}`);
    }
    if (cdp.borrowClient || cdp.borrowPending) return rawHttpError(socket, 409, busyMsg);
    if (!cdp.ws) return rawHttpError(socket, 503, "上游未连接");
    cdp.borrowPending = true;
    try {
      // 等在途 HTTP 命令收尾：借用期间 pending 必须为空，避免守护进程与客户端的 id 串号
      const end = Date.now() + 3000;
      while (cdp.pending.size > 0 && Date.now() < end) await sleep(50);
      if (cdp.pending.size > 0 || cdp.borrowClient) {
        return rawHttpError(socket, 409, "busy: 还有 HTTP 命令在途，请稍后重试");
      }
      await cdp.detachOwnSession();
      if (!cdp.ws) return rawHttpError(socket, 503, "上游未连接");
      try {
        socket.write(
          "HTTP/1.1 101 Switching Protocols\r\n" +
          "Upgrade: websocket\r\n" +
          "Connection: Upgrade\r\n" +
          `Sec-WebSocket-Accept: ${wsAccept(key)}\r\n\r\n`,
        );
      } catch { return undefined; }
      const conn = new WsServerConn(socket, head || Buffer.alloc(0));
      cdp.clientIds = new Set();
      cdp.borrowClient = conn;
      // 下游客户端 → 上游：原样转发；记下客户端自己的请求 id，供读循环把响应回填给它
      (async () => {
        try {
          for (;;) {
            const text = await conn.recvText();
            try {
              const m = JSON.parse(text);
              if (m && m.id != null) cdp.clientIds.add(m.id);
            } catch { /* 非 JSON 原样转发 */ }
            const up = cdp.ws;
            if (!up) break;
            up.sendText(text);
          }
        } catch { /* 客户端断开 / 上游异常 */ }
        cdp.endBorrow(conn);
      })();
      return undefined;
    } finally {
      cdp.borrowPending = false;
    }
  } catch (e) {
    try { rawHttpError(socket, 500, `${e.name}: ${e.message}`); } catch { /* ignore */ }
    return undefined;
  }
});

server.listen(HTTP_PORT, HTTP_HOST, () => {
  if (!cfg.isLoopback) {
    const authDesc = AUTH_TOKEN ? "token" : "DISABLED (--no-auth)";
    const ipsDesc = cfg.allowIpsRaw || "*";
    console.log(
      `[WARN] listening on non-loopback ${HTTP_HOST}:${HTTP_PORT} ` +
      `(auth=${authDesc}, allow_ips=${ipsDesc}, shot_dir=${SHOT_DIR})`,
    );
  }
  console.log(
    `[daemon] http://${HTTP_HOST}:${HTTP_PORT}  DevToolsActivePort=${PORT_FILE} ` +
    `(cmdTimeout=${COMMAND_TIMEOUT}ms, jsTimeout=${JS_TIMEOUT}ms, concurrent reader)`,
  );
});
