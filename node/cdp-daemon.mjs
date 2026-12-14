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
 *   curl "http://127.0.0.1:9412/status"
 *   curl "http://127.0.0.1:9412/open?url=https://example.com&shot=a.png"
 *   curl --get --data-urlencode "expr=document.title" "http://127.0.0.1:9412/js"
 *
 * 环境变量:
 *   CDP_DAEMON_PORT       本地 HTTP 端口, 默认 9412
 *   CDP_DEVTOOLS_PORT_FILE  DevToolsActivePort 路径, 默认 Edge 稳定版默认目录
 *   CDP_CONNECT_TIMEOUT   握手等待人工确认的毫秒数, 默认 600000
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
const PORT_FILE = process.env.CDP_DEVTOOLS_PORT_FILE || DEFAULT_PORT_FILE;
const HTTP_PORT = Number(process.env.CDP_DAEMON_PORT || 9412);
const CONNECT_TIMEOUT = Number(process.env.CDP_CONNECT_TIMEOUT || 600000);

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
      try {
        this.ws.sendText(JSON.stringify(msg));
        for (;;) {
          const m = JSON.parse(await this.ws.recvText());
          if (m.id === id) {
            if (m.error) throw new Error(`${method} -> ${JSON.stringify(m.error)}`);
            return m.result || {};
          }
        }
      } catch (e) {
        this.drop(`${e.name}: ${e.message}`);
        throw e;
      }
    };
    const p = this.chain.then(run, run);
    this.chain = p.catch(() => {});
    return p;
  }

  async attach(targetId) {
    this.target = targetId;
    this.session = (await this.send("Target.attachToTarget", { targetId, flatten: true })).sessionId;
    await this.send("Page.enable", {}, this.session);
    await this.send("Runtime.enable", {}, this.session);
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

  async waitReady(timeout = 30000) {
    const s = await this.use();
    const end = Date.now() + timeout;
    while (Date.now() < end) {
      try {
        const r = await this.send("Runtime.evaluate",
          { expression: "document.readyState", returnByValue: true }, s);
        if (r.result?.value === "complete") return true;
      } catch { /* target 可能在切换 */ }
      await sleep(400);
    }
    return false;
  }

  async meta() {
    const s = await this.use();
    const expr = "JSON.stringify({url:location.href,title:document.title,"
      + "chars:document.body?document.body.innerText.length:0,"
      + "text:document.body?document.body.innerText.replace(/\\s+/g,' ').slice(0,300):''})";
    const r = await this.send("Runtime.evaluate", { expression: expr, returnByValue: true }, s);
    return JSON.parse(r.result.value);
  }

  async shot(file) {
    const s = await this.use();
    const r = await this.send("Page.captureScreenshot", { format: "png" }, s);
    const out = path.isAbsolute(file) ? file : path.resolve(process.cwd(), file);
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

const server = http.createServer(async (req, res) => {
  const u = new URL(req.url, "http://127.0.0.1");
  const q = Object.fromEntries(u.searchParams);
  const reply = (obj, code = 200) => {
    const body = Buffer.from(JSON.stringify(obj), "utf8");
    res.writeHead(code, { "Content-Type": "application/json; charset=utf-8", "Content-Length": body.length });
    res.end(body);
  };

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
      await cdp.send("Page.navigate", { url: q.url || "about:blank" }, await cdp.use());
      await cdp.waitReady();
      await sleep(600);
      const meta = await cdp.meta();
      if (q.shot) meta.shot = await cdp.shot(q.shot);
      return reply({ ok: true, ...meta });
    }
    if (p === "/js") {
      const r = await cdp.send("Runtime.evaluate",
        { expression: q.expr || "1", returnByValue: true, awaitPromise: true }, await cdp.use());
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
    return reply({ ok: false, state: cdp.state, error: `${e.name}: ${e.message}` }, 500);
  }
});

server.listen(HTTP_PORT, "127.0.0.1", () => {
  console.log(`[daemon] http://127.0.0.1:${HTTP_PORT}  DevToolsActivePort=${PORT_FILE}`);
});
