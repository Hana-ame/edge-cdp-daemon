#!/usr/bin/env node
/**
 * edge-cdp-daemon (Node 版, 零依赖, 单文件)
 *
 * 复用一条已授权的 Edge / Chrome 调试 WebSocket，通过本地 HTTP 提供命令接口，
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
 * 环境变量（命令行 flag 优先级高于环境变量）:
 *   CDP_DAEMON_HOST         监听地址, 默认 127.0.0.1 (--host)
 *   CDP_ALLOW_LAN           设为 1/true 时监听 0.0.0.0 (--public / --listen-all)
 *   CDP_DAEMON_PORT         HTTP 端口, 默认 9412 (--port)
 *   CDP_DAEMON_TOKEN        访问令牌, 非本机监听时强制要求 (--token)
 *   CDP_ALLOW_IPS           来源 IP/CIDR 白名单, 逗号分隔 (--allow-ips)
 *   CDP_SHOT_DIR            截图输出目录限制, 非本机监听时默认当前目录 (--shot-dir)
 *   CDP_INSECURE_NO_AUTH    设为 1/true 允许非本机无令牌监听, 慎用 (--no-auth)
 *   CDP_DEVTOOLS_PORT_FILE  DevToolsActivePort 路径, 默认 Edge 稳定版默认目录
 *   CDP_CONNECT_TIMEOUT     握手等待人工确认的毫秒数, 默认 600000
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
    connectTimeout: Number(process.env.CDP_CONNECT_TIMEOUT || 600000),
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
const AUTH_TOKEN = cfg.token;
const ALLOW_LIST = cfg.allowList;
const SHOT_DIR = cfg.shotDir;

class BadRequestError extends Error {}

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
    sock.setTimeout(timeout);
    await new Promise((res, rej) => {
      sock.once("connect", res);
      sock.once("error", rej);
      sock.once("timeout", () => rej(new Error("connect timeout")));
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
      const onData = (d) => {
        acc = Buffer.concat([acc, d]);
        const i = acc.indexOf("\r\n\r\n");
        if (i >= 0) {
          sock.off("data", onData);
          res([acc.subarray(0, i).toString("utf8"), acc.subarray(i + 4)]);
        }
      };
      sock.on("data", onData);
      sock.once("error", rej);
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

class CDP {
  constructor() {
    this.ws = null;
    this.id = 0;
    this.session = null;
    this.target = null;
    this.state = "connecting";
    this.err = "";
    this.chain = Promise.resolve();
    this._connectLoop();
  }

  async _connectLoop() {
    for (;;) {
      if (this.ws) { await sleep(1000); continue; }
      this.state = "connecting"; this.err = "";
      try {
        const lines = fs.readFileSync(PORT_FILE, "utf8").split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
        const ws = await WS.connect(`ws://127.0.0.1:${lines[0]}${lines[1]}`, CONNECT_TIMEOUT);
        this.ws = ws; this.session = null; this.target = null;
        const v = await this.send("Browser.getVersion");
        this.state = "up";
        console.log(`[daemon] connected: ${v.product} @ port ${lines[0]}`);
      } catch (e) {
        this.state = "down"; this.err = `${e.name}: ${e.message}`;
        console.log(`[daemon] connect failed: ${this.err}`);
        await sleep(5000);
      }
    }
  }

  drop(why) {
    if (this.ws) this.ws.close();
    this.ws = null;
    this.state = "down"; this.err = why;
    console.log(`[daemon] dropped: ${why}`);
  }

  /** 串行化: 同一时刻只有一个 CDP 命令在飞 */
  send(method, params = {}, session = null) {
    const run = async () => {
      if (!this.ws) throw new Error("尚未连接到浏览器（等待人工确认）");
      this.id += 1;
      const id = this.id;
      const msg = { id, method, params };
      if (session) msg.sessionId = session;
      // 只有真正的传输层异常（断连 / 读超时 / 帧损坏）才 drop 并重连。
      // 浏览器返回的 JSON-RPC error（如 -32001 会话已失效）不关闭 WebSocket ——
      // 重连会新建连接，而 Edge 每条新连接都要人工点一次「允许」。
      let m = null;
      try {
        this.ws.sendText(JSON.stringify(msg));
        for (;;) {
          const r = JSON.parse(await this.ws.recvText());
          if (r.id === id) { m = r; break; }
        }
      } catch (e) {
        this.drop(`${e.name}: ${e.message}`);
        throw e;
      }
      if (m.error) {
        const err = new CdpProtocolError(method, m.error);
        if (session && session === this.session && err.sessionLost) {
          this.session = null;
          this.target = null;
        }
        throw err;
      }
      return m.result || {};
    };
    const p = this.chain.then(run, run);
    this.chain = p.catch(() => {});
    return p;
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
            { expression: "document.readyState", returnByValue: true }, s);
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
      { expression: expr, returnByValue: true }, s));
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
    const r = await this.withSession((s) => this.send("Page.captureScreenshot", { format: "png" }, s));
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

const server = http.createServer(async (req, res) => {
  const u = new URL(req.url, "http://127.0.0.1");
  const q = Object.fromEntries(u.searchParams);
  const reply = (obj, code = 200, extraHeaders = {}) => {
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
    if (u.pathname !== "/status") {
      const ms = Number(q.wait || 240) * 1000;
      if (!(await waitReady(ms))) {
        return reply({ ok: false, state: cdp.state, error: `等待浏览器确认超时：${cdp.err}` }, 503);
      }
    }
    const p = u.pathname;
    if (p === "/status") {
      let pages = [];
      if (cdp.ws) {
        try {
          const ts = await cdp.send("Target.getTargets");
          pages = ts.targetInfos.filter((t) => t.type === "page").map((t) => ({ title: t.title, url: t.url }));
        } catch { /* ignore */ }
      }
      return reply({ ok: cdp.state === "up", state: cdp.state, error: cdp.err, current: cdp.target, pages });
    }
    if (p === "/targets") {
      const ts = await cdp.send("Target.getTargets");
      return reply({
        ok: true,
        targets: ts.targetInfos.filter((t) => t.type === "page")
          .map((t) => ({ id: t.targetId, title: t.title, url: t.url })),
      });
    }
    if (p === "/use") return reply({ ok: true, session: await cdp.use(q.target) });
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
      const r = await cdp.withSession((s) => cdp.send("Runtime.evaluate",
        { expression: q.expr || "1", returnByValue: true, awaitPromise: true }, s));
      return reply({ ok: true, value: r.result?.value, type: r.result?.type, desc: r.result?.description });
    }
    if (p === "/shot") return reply({ ok: true, path: await cdp.shot(q.path || "shot.png") });
    if (p === "/cookies") {
      const { cookies = [] } = await cdp.send("Storage.getCookies");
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
    if (e instanceof BadRequestError) {
      return reply({ ok: false, error: e.message }, 400);
    }
    return reply({ ok: false, state: cdp.state, error: `${e.name}: ${e.message}` }, 500);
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
  console.log(`[daemon] http://${HTTP_HOST}:${HTTP_PORT}  DevToolsActivePort=${PORT_FILE}`);
});
