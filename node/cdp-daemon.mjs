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
 *   - 公开、匿名：不设 token、IP 白名单或任何鉴权；默认监听 0.0.0.0；
 *   - 与浏览器的 WebSocket 只在启动时连一次，永远不重连；上游断开即退出。
 *
 * 前置: edge://inspect -> Remote debugging -> 勾选 "Allow remote debugging for this browser instance"
 *      浏览器会在 user-data-dir 写 DevToolsActivePort: 第 1 行端口, 第 2 行 /devtools/browser/<uuid>
 *
 * 用法:
 *   node cdp-daemon.mjs
 *   node cdp-daemon.mjs --host 127.0.0.1 --port 9412
 *   curl "http://127.0.0.1:9412/json/version"
 *
 * 环境变量（命令行 flag 优先级高于环境变量）:
 *   CDP_DAEMON_HOST         监听地址, 默认 0.0.0.0 (--host)
 *   CDP_DAEMON_PORT         监听端口, 默认 9412 (--port)
 *   CDP_DEVTOOLS_PORT_FILE  DevToolsActivePort 路径, 默认 Edge 稳定版默认目录
 *   CDP_CONNECT_TIMEOUT     握手等待人工确认的毫秒数, 默认 0 = 永久等待; >0 才限时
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
const WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

function printHelp() {
  console.log(
    "用法: node cdp-daemon.mjs [options]\n\n" +
    "选项:\n" +
    "  --host <addr>         监听地址（默认 0.0.0.0；覆盖 CDP_DAEMON_HOST）\n" +
    "  --port <port>         监听端口（默认 9412 或 CDP_DAEMON_PORT）\n" +
    "  -h, --help            显示此帮助信息\n",
  );
}

function parseArgs(argv) {
  const opts = { host: null, port: null };
  const valueFlags = { "--host": "host", "--port": "port" };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "-h" || arg === "--help") {
      printHelp();
      process.exit(0);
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
  const host = args.host !== null ? args.host.trim() : (envHost || "0.0.0.0");
  const port = args.port !== null ? Number(args.port) : Number(process.env.CDP_DAEMON_PORT || 9412);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    console.error(`[daemon] 无效端口: ${args.port ?? process.env.CDP_DAEMON_PORT}`);
    process.exit(2);
  }
  return {
    portFile: process.env.CDP_DEVTOOLS_PORT_FILE || DEFAULT_PORT_FILE,
    host,
    port,
    connectTimeout: parseConnectTimeout(process.env.CDP_CONNECT_TIMEOUT),
  };
}

const cfg = loadConfig();
const PORT_FILE = cfg.portFile;
const LISTEN_HOST = cfg.host;
const LISTEN_PORT = cfg.port;
const CONNECT_TIMEOUT = cfg.connectTimeout;
let BROWSER_PORT = 0;
let BROWSER_WS_PATH = "";
let upstream = null;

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
    return new WS(sock, leftover);
  }

  _frame(opcode, payload = Buffer.alloc(0), masked = false) {
    const n = payload.length;
    let head;
    if (n < 126) {
      head = Buffer.from([0x80 | opcode, (masked ? 0x80 : 0) | n]);
    } else if (n < 65536) {
      head = Buffer.alloc(4);
      head[0] = 0x80 | opcode;
      head[1] = (masked ? 0x80 : 0) | 126;
      head.writeUInt16BE(n, 2);
    } else {
      head = Buffer.alloc(10);
      head[0] = 0x80 | opcode;
      head[1] = (masked ? 0x80 : 0) | 127;
      head.writeBigUInt64BE(BigInt(n), 2);
    }
    if (!masked) return Buffer.concat([head, payload]);
    const mask = crypto.randomBytes(4);
    const maskedBuf = Buffer.allocUnsafe(n);
    for (let i = 0; i < n; i += 1) maskedBuf[i] = payload[i] ^ mask[i % 4];
    return Buffer.concat([head, mask, maskedBuf]);
  }

  sendText(text) {
    this.sock.write(this._frame(0x1, Buffer.from(text, "utf8"), true));
  }

  sendPong(payload = Buffer.alloc(0)) {
    this.sock.write(this._frame(0xa, payload, true));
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
      if (op === 0x9) { this.sendPong(payload); continue; } // ping → pong
      if (op === 0xa) continue; // pong 忽略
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
  const reason = ({ 400: "Bad Request", 404: "Not Found", 500: "Internal Server Error",
    502: "Bad Gateway" })[code] || "Error";
  const body = Buffer.from(message || reason, "utf8");
  try {
    socket.write(
      `HTTP/1.1 ${code} ${reason}\r\n` +
      "Content-Type: text/plain; charset=utf-8\r\n" +
      `Content-Length: ${body.length}\r\n` +
      "Connection: close\r\n\r\n",
    );
    socket.write(body);
  } catch { /* ignore */ }
  try { socket.end(); } catch { /* ignore */ }
  const t = setTimeout(() => { try { socket.destroy(); } catch { /* ignore */ } }, 200);
  t.unref?.();
}

class Client {
  /** 一个下游 CDP 客户端连接：browser 级（共享上游顶层通道）或 page 级（独占一个 session）。 */
  constructor(owner, wsConn, kind, mainSession = null) {
    this.upstream = owner;
    this.wsConn = wsConn;
    this.kind = kind;
    this.mainSession = mainSession;
    this.owned = new Set();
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
    for (const c of [...this.clients]) {
      try { c.wsConn.close(1011); } catch { /* ignore */ }
    }
    this.clients.clear();
    this.browserClients.clear();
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

  addClient(conn) {
    this.clients.add(conn);
    if (conn.kind === "browser") this.browserClients.add(conn);
  }

  cleanupClient(conn) {
    if (conn.closed) return;
    conn.closed = true;
    this.clients.delete(conn);
    this.browserClients.delete(conn);
    for (const [id, p] of [...this.pending]) {
      if (!p.internal && p.conn === conn) this.pending.delete(id);
    }
    const owned = [...conn.owned];
    conn.owned.clear();
    for (const sid of owned) {
      if (this.sessionOwner.get(sid) === conn) this.sessionOwner.delete(sid);
    }
    if (!this.closed) {
      for (const sid of owned) this.sendFire("Target.detachFromTarget", { sessionId: sid });
    }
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
      if (!conn || conn.closed) return;
      const out = { ...msg, id: p.origId };
      if (p.wrappedMain && out.sessionId === p.wrappedMain) delete out.sessionId;
      if (!msg.error && out.result && typeof out.result.sessionId === "string") {
        this._registerSession(out.result.sessionId, conn);
      }
      conn.sendJson(out);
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
    if (method === "Target.attachedToTarget" && typeof params.sessionId === "string") {
      if (this.browserClients.size === 1) {
        const only = this.browserClients.values().next().value;
        this._registerSession(params.sessionId, only);
      }
    } else if (method === "Target.detachedFromTarget" && typeof params.sessionId === "string") {
      const oc = this.sessionOwner.get(params.sessionId);
      if (oc) {
        this.sessionOwner.delete(params.sessionId);
        oc.owned.delete(params.sessionId);
      }
    }
    for (const c of [...this.browserClients]) c.sendJson(msg);
  }

  handleClientText(conn, raw) {
    if (conn.closed || this.closed) return;
    let msg;
    try { msg = JSON.parse(raw); } catch { return; }
    if (!msg || typeof msg !== "object") return;
    if (msg.id == null) {
      this._write(msg);
      return;
    }
    const out = { ...msg };
    const id = ++this.nextId;
    let wrappedMain = null;
    if (conn.kind === "page" && out.sessionId == null) {
      wrappedMain = conn.mainSession;
      out.sessionId = wrappedMain;
    }
    out.id = id;
    this.pending.set(id, { conn, origId: msg.id, wrappedMain });
    this._write(out);
  }
}

function replaceBufAll(buf, fromStr, toStr) {
  const from = Buffer.from(fromStr, "latin1");
  if (!buf.includes(from)) return buf;
  return Buffer.from(buf.toString("latin1").split(fromStr).join(toStr), "latin1");
}

function proxyHttp(req, res) {
  const headers = {};
  for (const [k, v] of Object.entries(req.headers)) {
    if (["host", "connection", "proxy-connection", "keep-alive",
      "transfer-encoding", "te", "trailer", "upgrade", "accept-encoding"].includes(k)) {
      continue;
    }
    headers[k] = v;
  }
  headers.host = `127.0.0.1:${BROWSER_PORT}`;
  const up = http.request({
    host: "127.0.0.1",
    port: BROWSER_PORT,
    method: req.method,
    path: req.url,
    headers,
  }, (upRes) => {
    const chunks = [];
    upRes.on("data", (d) => chunks.push(d));
    upRes.on("end", () => {
      let body = Buffer.concat(chunks);
      const reqHost = (req.headers.host || `127.0.0.1:${LISTEN_PORT}`).trim();
      for (const oldHost of [`127.0.0.1:${BROWSER_PORT}`, `localhost:${BROWSER_PORT}`, `[::1]:${BROWSER_PORT}`]) {
        body = replaceBufAll(body, oldHost, reqHost);
      }
      const outHeaders = {};
      for (const [k, v] of Object.entries(upRes.headers)) {
        if (["transfer-encoding", "content-length", "connection", "keep-alive"].includes(k)) continue;
        outHeaders[k] = v;
      }
      outHeaders["content-length"] = String(body.length);
      try {
        const status = upRes.statusCode || 502;
        if (upRes.statusMessage) res.writeHead(status, upRes.statusMessage, outHeaders);
        else res.writeHead(status, outHeaders);
        res.end(req.method === "HEAD" ? undefined : body);
      } catch { /* ignore */ }
    });
  });
  up.on("error", (e) => {
    if (!res.headersSent) {
      try { res.writeHead(502, { "Content-Type": "text/plain; charset=utf-8" }); } catch { /* ignore */ }
    }
    try { res.end(`upstream debug port error: ${e.message}`); } catch { /* ignore */ }
  });
  req.pipe(up);
}

function startClient(socket, head, key, kind, mainSession) {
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
  const wsConn = new WsServerConn(socket, head);
  const conn = new Client(upstream, wsConn, kind, mainSession);
  upstream.addClient(conn);
  if (mainSession) upstream._registerSession(mainSession, conn);
  conn.run();
}

function handleUpgrade(req, socket, head) {
  socket.on("error", () => {});
  let u;
  try { u = new URL(req.url, "http://localhost"); } catch {
    return rawHttpError(socket, 400, "bad request url");
  }
  const key = req.headers["sec-websocket-key"];
  if (!key) return rawHttpError(socket, 400, "missing Sec-WebSocket-Key");

  if (u.pathname === BROWSER_WS_PATH) {
    return startClient(socket, head, key, "browser", null);
  }
  if (u.pathname.startsWith("/devtools/page/") && u.pathname.length > "/devtools/page/".length) {
    const targetId = decodeURIComponent(u.pathname.slice("/devtools/page/".length));
    upstream.invoke("Target.attachToTarget", { targetId, flatten: true }, 30000)
      .then((r) => {
        const sid = r && r.sessionId;
        if (typeof sid !== "string" || !sid) {
          rawHttpError(socket, 404, `no such target: ${targetId}`);
          return;
        }
        startClient(socket, head, key, "page", sid);
      })
      .catch((e) => {
        rawHttpError(socket, 404, `no such target: ${targetId} (${e.message})`);
      });
    return undefined;
  }
  return rawHttpError(socket, 404, "unknown websocket path");
}

const server = http.createServer(proxyHttp);
server.on("upgrade", handleUpgrade);

async function main() {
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
  console.log(
    `[daemon] connected (never reconnects); listening http://${LISTEN_HOST}:${LISTEN_PORT} ` +
    "(public, anonymous)",
  );
  server.on("error", (e) => {
    console.error(`[daemon] listen failed: ${e.message}`);
    process.exit(1);
  });
  server.listen(LISTEN_PORT, LISTEN_HOST);
}

main();