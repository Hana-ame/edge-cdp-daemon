# edge-cdp-daemon

复用**一条**已授权的 Edge / Chrome 调试 WebSocket，并通过本地 HTTP 暴露命令接口的常驻守护进程。同一端口还提供 **WebSocket 转发端点**（`ws://127.0.0.1:9411/`），可以直接把这条连接借给 Playwright / Puppeteer 等标准 CDP 客户端。
Python 与 Node 两份**零依赖单文件**实现，行为一致。

```
curl "http://127.0.0.1:9411/open?url=https://example.com&shot=a.png"
```

## 为什么需要它

从 Chrome / Edge **136** 开始：

1. 只要 `--user-data-dir` 指向**默认**用户数据目录，`--remote-debugging-port` / `--remote-debugging-pipe` 会被直接忽略，端口根本不监听（防止攻击者用调试端口读取 Cookie 的 App-Bound Encryption 配套改动）。
2. 把默认 profile 复制到别的目录再开端口也不行：v20 Cookie 用 App-Bound Encryption 加密，密钥绑定原 profile，副本解不出登录态（实测 1.8 MB 的 Cookies 库只读出 42 条新写入的 cookie）。
3. 唯一能带真实登录态的通道是 `edge://inspect` → **Remote debugging** → 勾选 *Allow remote debugging for this browser instance*。但这条通道**每建立一条新的 WebSocket 连接，浏览器都要人工点一次确认**。

于是每次跑一次性脚本 = 每次都要点一次确认。这个守护进程就是解法：**连接只建一次，之后所有命令复用同一条 socket**。

## 前置：开启调试通道

1. 打开 `edge://inspect`
2. 左侧 **Remote debugging**
3. 勾选 **Allow remote debugging for this browser instance**

勾选后浏览器会在 user-data-dir 写入 `DevToolsActivePort`：

```
19551                                    ← 第 1 行：端口
/devtools/browser/18c8d464-ebba-...      ← 第 2 行：WebSocket 路径（uuid 每次重新勾选都会变）
```

默认读取 `%LOCALAPPDATA%\Microsoft\Edge\User Data\DevToolsActivePort`（Chrome 用环境变量 `CDP_DEVTOOLS_PORT_FILE` 指过去即可）。

## 快速开始

```bash
# Python（3.8+，无第三方依赖）
python python/cdp_daemon.py

# Node（18+，无第三方依赖）
node node/cdp-daemon.mjs
```

首次启动会建立 WebSocket，**此时浏览器弹一次确认，点允许**。之后进程活着就一直用这条连接。等确认默认**无限等待**（`CDP_CONNECT_TIMEOUT` 默认 `0`），放多久点都行；握手完成后读超时会取消，连接空闲多久都不会被 drop。

```bash
curl "http://127.0.0.1:9411/status"
curl "http://127.0.0.1:9411/open?url=https://example.com&shot=a.png"
curl --get --data-urlencode "expr=document.title" "http://127.0.0.1:9411/js"
curl "http://127.0.0.1:9411/shot?path=b.png"
curl "http://127.0.0.1:9411/cookies"
curl "http://127.0.0.1:9411/quit"
```

### Windows 单文件 exe（GitHub Release 自动构建）

`.github/workflows/release.yml` 在 GitHub Release 发布时（`release: published`）于 `windows-latest` 上用 PyInstaller（Python 3.8，onefile）把 `python/cdp_daemon.py` 打包为 `edge-cdp-daemon.exe`，随后校验体积（超过 20 MB 直接失败）、对编译产物跑完整的 `tests/ws_smoke.py` 冒烟，最后附加到该 Release 的 assets。也支持 `workflow_dispatch` 手动触发（产物在 Actions artifacts，不发布 Release）。

- 单文件、运行时零依赖（目标机器不需要安装 Python）
- 体积约 6.2 MB
- 参数与环境变量和 `python python/cdp_daemon.py` 完全一致：`edge-cdp-daemon.exe --port 9411 ...`
- 不在本地构建 exe，仅在 GitHub Actions 上编译产出

### 开启 `0.0.0.0`（WSL2 / Docker / 局域网访问）

默认仅监听 `127.0.0.1`。如需跨容器或局域网调用，可通过 `--public`（或 `--listen-all` / `--host 0.0.0.0`）开启，并搭配 `--token`：

```bash
# Python
python python/cdp_daemon.py --public --token "your-secret" --allow-ips "127.0.0.1,172.16.0.0/12"

# Node
node node/cdp-daemon.mjs --public --token "your-secret" --allow-ips "127.0.0.1,172.16.0.0/12"

# 客户端携带 Bearer Token（或 X-CDP-Token）调用
curl -H "Authorization: Bearer your-secret" "http://<HOST_IP>:9411/status"
```

> 监听非本机地址时，若未提供 `--token` / `CDP_DAEMON_TOKEN`，程序会直接拒绝启动；仅在完全隔离的内网环境中才可显式追加 `--no-auth`（或 `CDP_INSECURE_NO_AUTH=1`）关闭鉴权。

## 接口

| 路径 | 说明 |
| --- | --- |
| `GET /` | **所有入口说明**：返回 JSON，列出 WebSocket 转发端点（含当前 `url`）、发现端点以及下面全部 HTTP 接口（方法 / 路径 / 参数 / 说明）；不阻塞等待浏览器确认，借用期间也可用 |
| `GET /status` | 连接状态 + 当前标签 targetId + 所有页面 + `borrowed`（是否被 WS 客户端独占）（不阻塞） |
| `GET /targets` | 列出所有 page target（id / type / title / url / attached）；加 `?all=1` 列出所有 target（含非 page） |
| `GET /use?target=<id>` | 切换后续命令作用的标签页，返回 sessionId |
| `GET /session` | 返回当前 sessionId 与 targetId（`?target=<id>` 先切换） |
| `GET /open?url=<url>&shot=<file>` | 新开标签 → 导航 → 等加载完成（可选截图） |
| `GET /nav?url=<url>&shot=<file>` | 当前标签导航（可选截图） |
| `GET /js?expr=<code>[&timeout=<sec>]` | 在当前标签执行 JS，`returnByValue` + `awaitPromise`；默认超时 20 秒（`CDP_JS_TIMEOUT`），超时返回 504 且**不会断开 WebSocket** |
| `POST /js`（JSON） | 请求体 `{"expr":"...", "timeout":20, "awaitPromise":true}`，适合较长表达式，避免 GET 查询串过长触发 431 |
| `GET /shot?path=<file>` | 当前标签截图（PNG） |
| `GET /cookies` | 浏览器级 cookie 统计（总数 / 域名数 / Top 20 域名）；`?full=1` 返回全部 cookie 明细 |
| `GET|POST /cdp` | **万能透传（无白名单）**：任意 CDP 方法原样转发。`POST /cdp` body `{"method":"Input.dispatchMouseEvent","params":{...},"sessionId":"<sid>"\|"target":"<id>","timeoutMs":30000}`（`timeoutMs` 毫秒，`timeout` 秒）；或 `GET /cdp?method=...&params=<json>&sessionId=<sid>&target=<id>&timeoutMs=...`。走同一条已授权 WebSocket，不触发新的 Edge 确认弹窗 |
| `GET /quit` | 退出守护进程 |
| `GET /json/version` | 守护进程自己提供的标准发现端点（浏览器不提供）：返回 `webSocketDebuggerUrl` 指向本端口的 WS 转发端点，供 `connectOverCDP` / `puppeteer.connect({browserURL})` 发现 |

> `/cdp` 说明：除 `method` 必填外不做任何方法白名单校验，`Input.* / Target.* / Page.* / Network.* / DOM.* / Browser.* / Emulation.* / Storage.* / Fetch.*` 等全部可用；未给 `sessionId` 时命令发到浏览器级上下文。给 `target`（页面 targetId）会先 `Target.attachToTarget {flatten:true}` 拿 session 再发；`sessionId` 复用 `/use`、`/session` 返回的。成功返回 `{"ok":true,"result":<CDP 原始 result>}`，CDP 返回协议错误时 `{"ok":false,"cdpError":{"code":..,"message":..}}`。默认超时 30 秒或 `CDP_COMMAND_TIMEOUT`（取大者），可在 body 里覆盖（上限 600 秒）。因为有它，往页面里注入**受信任**输入（`Input.dispatchMouseEvent` / `Input.insertText` / `Input.dispatchKeyEvent`）不再需要另开 WebSocket（另开必弹确认框）。

除 `/`、`/status` 外，其余接口在连接未就绪时最多等待 `?wait=<秒>`（默认 240）让浏览器完成确认，超时返回 503。

## WebSocket 转发（标准 CDP 客户端直连）

同一端口通过 HTTP Upgrade 暴露一个 WebSocket 端点，把这条已授权连接**独占**借给一个标准 CDP 客户端（Playwright `connectOverCDP`、Puppeteer `connect`、任意 ws 客户端）：

```
ws://127.0.0.1:9411/                               # Python 默认端口；任意路径均可
ws://127.0.0.1:9412/                               # Node 默认端口
ws://127.0.0.1:9411/devtools/browser/edge-cdp-daemon
```

`GET /json/version` 返回标准发现 JSON（含 `webSocketDebuggerUrl`），所以也可以直接传 HTTP 地址：

```js
// Playwright：http 地址会自动请求 /json/version 拿 webSocketDebuggerUrl
const browser = await chromium.connectOverCDP("http://127.0.0.1:9411");

// Puppeteer
const browser = await puppeteer.connect({ browserURL: "http://127.0.0.1:9411" });
```

行为约定：

- **独占借用**：同一时刻只允许一个 WS 客户端，第二个握手直接返回 `409`。借用期间除 `/status`、`/quit` 外的 HTTP 命令接口返回 `409`，`/status` 里 `borrowed: true`、`/json/version` 仍可用。
- **客户端断开不断上游**：WS 客户端断开只结束借用并清掉守护进程的 session/target 状态（下游可能改过它们），上游连接保持不动，不触发新的 Edge 确认；之后 HTTP 命令照常可用（会自动重新 attach）。
- **借出前先 detach 守护进程自己的 session**，避免下游客户端收到我们的 session 事件。
- **上游断开**（浏览器关闭）：WS 客户端收到 close 帧（1011），守护进程按原逻辑重连。
- **握手前等待确认**：上游未就绪时与 HTTP 一致等待人工确认，最多 `?wait=<秒>`（默认 240），超时返回 `503`；不想等可传 `?wait=0`。
- **鉴权**：沿用同端口 token / IP 白名单规则；WS 握手支持 `Authorization: Bearer`、`X-CDP-Token` 头，或 `?token=<令牌>`（浏览器端 WebSocket 不能自定义 header 时用），例如 `ws://127.0.0.1:9411/?token=your-secret`。
- **原样透传**：双向转发 JSON-RPC 文本消息、不改写 id（守护进程内部命令 id 从 `1000000000` 起编号，与客户端从 1 开始的 id 错开，迟到的内部响应不会串号）；支持 ping/pong、close 和分片帧。

命令行参数与环境变量（CLI 参数优先级高于环境变量）：

| CLI 参数 | 环境变量 | 默认 | 说明 |
| --- | --- | --- | --- |
| `--host <addr>` | `CDP_DAEMON_HOST` | `127.0.0.1` | HTTP 监听地址 |
| `--public` / `--listen-all` | `CDP_ALLOW_LAN` | 关闭 | 快捷开关，设为 `1`/`true` 时监听 `0.0.0.0` |
| `--port <port>` | `CDP_DAEMON_PORT` | `9411`（Python） / `9412`（Node） | HTTP 端口 |
| `--token <str>` | `CDP_DAEMON_TOKEN` | 空 | 访问令牌（`Authorization: Bearer` 或 `X-CDP-Token`） |
| `--allow-ips <csv>` | `CDP_ALLOW_IPS` | 空（不限） | 来源 IP / CIDR 白名单，逗号分隔 |
| `--shot-dir <dir>` | `CDP_SHOT_DIR` | 非本机时默认当前目录 | 限制截图写入目录，防止路径穿越 |
| `--no-auth` | `CDP_INSECURE_NO_AUTH` | 关闭 | 允许非本机无令牌监听（危险，仅限隔离内网） |
| — | `CDP_DEVTOOLS_PORT_FILE` | Edge 稳定版默认目录 | `DevToolsActivePort` 路径 |
| — | `CDP_CONNECT_TIMEOUT` | `0`（永久等待） | 等待人工确认的握手超时（秒 / 毫秒）；`0`、负数、`inf`、`forever`、留空 = 不超时，一直等到点允许 |
| — | `CDP_COMMAND_TIMEOUT` | `15000` 毫秒 | 单条 CDP 命令超时；超时不会断开 WebSocket |
| — | `CDP_JS_TIMEOUT` | `20000` 毫秒 | `/js` 默认超时，可由 `timeout` 参数（秒）覆盖 |

## 协议细节（踩过的坑）

- **浏览器不提供 HTTP 发现端点**：该模式下浏览器调试端口上的 `/json/version`、`/json/list` 全部返回 `404`，只能读 `DevToolsActivePort` 拼 `ws://127.0.0.1:<port><path>`（守护进程自己的端口提供了 `/json/version` 供客户端发现，见上文 WebSocket 转发一节）。
- **握手不能带 `Origin` 头**：带上会被直接 `403 Rejected an incoming WebSocket connection… use --remote-allow-origins`；不带才返回 `101`。
- **握手可能耗时十几秒**：浏览器正在等人点确认。
- **帧格式**：客户端 → 服务端必须 mask；文本帧 opcode `0x1`；长度 `<126`、`<65536`（`126` + 2 字节）、更大（`127` + 8 字节）；分片帧按 `fin` 位拼接；ping/pong 直接忽略。
- **命令带 sessionId**：`Target.attachToTarget {flatten:true}` 拿到 `sessionId` 后，`Page.*` / `Runtime.*` 都要带上它，否则命令打到浏览器级上下文里无效。
- **本地代理会劫持连接**：机器上若设了 `http_proxy`，连 `127.0.0.1` 也会被转发（表现为 `ConnectionRefused 10061` 或握手超时）。脚本启动时清空 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`（含小写）。
- **`localhost` 可能解析到 `::1`**：浏览器只监听 `127.0.0.1`，连接拒绝。统一用 `127.0.0.1`。
- **`/js` 特殊字符**：查询串里的 `+`、`&`、`#`、空格要 URL 编码，否则表达式被截断。用 `curl --get --data-urlencode "expr=..."` 最稳。
- **选中的标签被关掉不会掉线**：浏览器返回的 JSON-RPC error（如 `-32001 Session with given id not found`）是协议层错误，WebSocket 仍然健康 —— 守护进程**不会**关闭重连，而是清掉失效 `sessionId`、自动 attach 到一个还活着的标签重试一次。只有真正的传输层异常（socket 断开 / 读失败 / 帧损坏）才 drop + 重连；重连意味着新建 WebSocket，会让 Edge 再弹一次人工确认。
- **单条命令超时不会卡死整个守护进程**：Node 版用单独的读循环按 id 派发响应，允许同时有多条在途 CDP 命令。某条命令（例如页面里永远不 resolve 的 `Runtime.evaluate`）超时后只返回 504 并从 pending 中移除，迟到的响应会被忽略；WebSocket 保持不动，不会触发重新授权，`/status` 与其他请求仍可立即响应。

## 测试

`tests/mock_cdp.py` 是一个最小的假 CDP 服务（握手 + 响应常用 method），用于在不触发浏览器确认弹窗的情况下验证两个实现：

```bash
mkdir -p tests/tmp
printf '9987\n/devtools/browser/mock-uuid\n' > tests/tmp/DevToolsActivePort

python tests/mock_cdp.py 9987 &
CDP_DEVTOOLS_PORT_FILE=tests/tmp/DevToolsActivePort python python/cdp_daemon.py --port 9481 &
CDP_DEVTOOLS_PORT_FILE=tests/tmp/DevToolsActivePort node node/cdp-daemon.mjs --port 9482 &

curl "http://127.0.0.1:9481/status"; curl "http://127.0.0.1:9482/status"

# WebSocket 转发端点冒烟（握手 / 透传 / 事件 / 大帧 / 独占 409 / 断开恢复；带 token 时追加 token 参数）
python tests/ws_smoke.py 9481
python tests/ws_smoke.py 9482
```

## 安全

这个进程能读取该浏览器 profile 的全部 cookie、以已登录身份操作页面。因此：

- 默认只监听 `127.0.0.1`。
- 若因 WSL2 / Docker / 局域网需要通过 `--public` 或 `--host 0.0.0.0` 对外监听，必须配置 `--token`（或 `CDP_DAEMON_TOKEN`），并建议叠加 `--allow-ips` 限定网段；此时 `/shot` 也会自动限制在工作目录（或 `--shot-dir`）内。
- WebSocket 转发端点与 HTTP 同端口、同鉴权规则，能力等价于整条调试连接（任意 CDP 方法），对外监听时同样受上面的 token / IP 白名单保护。
- 不用的时侯 `GET /quit` 掉；浏览器关掉后连接即失效。
- 浏览器重启、或这个进程被杀，重连会再触发**一次**确认 —— 这是浏览器的设计，绕不过。

## License

MIT
