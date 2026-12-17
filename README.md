# edge-cdp-daemon

复用**一条**已授权的 Edge / Chrome 调试 WebSocket，把浏览器的 CDP 接口原样暴露出来：HTTP 调试接口透明代理，WebSocket 端点就是浏览器标准的 `/devtools/browser/<uuid>` 与 `/devtools/page/<targetId>`。**接口格式与定义和浏览器完全一致，不多不少**，Playwright / Puppeteer / 任意标准 CDP 客户端可以直接连接。
Python、Node 与 C++ 三份**零依赖单文件**实现，行为一致。

**仅本机 + 鉴权**：只绑定 `127.0.0.1`；默认每次启动生成 256-bit 随机 Bearer Token（启动日志打印），`--token` / `CDP_DAEMON_TOKEN` 可指定固定值。Host 非回环返回 `421`，任何带 `Origin` 的请求返回 `403`。
**防误操作**：下游 `Browser.close` 本地返回 `{}` 不转发；客户端断开自动 detach 其 session，并销毁它创建的 `BrowserContext`。
**防打扰**：`--no-focus` 给 `Target.createTarget` 注入 `background:true`，并本地屏蔽 `Target.activateTarget` / `Page.bringToFront`。
**审计日志**：`--log <path>` 输出仅含元数据的 JSONL（不含 token、请求/响应体或 CDP params）。
**大载荷**：WebSocket 单帧/单消息上限 128 MB。
**从不重连**：与浏览器的 WebSocket 只在启动时连接一次；上游断开时守护进程直接退出，不会重建连接（重建会再次触发 Edge 人工确认）。

## 为什么需要它

从 Chrome / Edge **136** 开始：

1. 只要 `--user-data-dir` 指向**默认**用户数据目录，`--remote-debugging-port` / `--remote-debugging-pipe` 会被直接忽略，端口根本不监听。
2. 把默认 profile 复制到别的目录再开端口也不行：v20 Cookie 用 App-Bound Encryption 加密，密钥绑定原 profile。
3. 唯一能带真实登录态的通道是 `edge://inspect` → **Remote debugging** → 勾选 *Allow remote debugging for this browser instance*。但这条通道**每建立一条新的 WebSocket 连接，浏览器都要人工点一次确认**。

这个守护进程就是解法：**连接只建一次，之后所有客户端复用同一条 socket**。

## 前置：开启调试通道

1. 打开 `edge://inspect`
2. 左侧 **Remote debugging**
3. 勾选 **Allow remote debugging for this browser instance**

勾选后浏览器会在 user-data-dir 写入 `DevToolsActivePort`：

```
19551                                    ← 第 1 行：浏览器调试端口
/devtools/browser/18c8d464-ebba-...      ← 第 2 行：浏览器级 WebSocket 路径（uuid 每次重新勾选都会变）
```

默认读取 `%LOCALAPPDATA%\Microsoft\Edge\User Data\DevToolsActivePort`（Chrome 用环境变量 `CDP_DEVTOOLS_PORT_FILE` 指过去即可）。

## 快速开始

```bash
# Python（3.8+，无第三方依赖）
python python/cdp_daemon.py

# Node（18+，无第三方依赖）
node node/cdp-daemon.mjs

# C++（C++17，无第三方依赖）
g++ -std=c++17 -O2 -pthread -o edge-cdp-daemon-cpp cpp/cdp_daemon.cpp   # Linux/macOS
g++ -std=c++17 -O2 -pthread -o edge-cdp-daemon-cpp.exe cpp/cdp_daemon.cpp -lws2_32 -lbcrypt   # Windows MinGW
./edge-cdp-daemon-cpp

# 固定端口 / 固定 token（不指定 token 时每次启动随机生成 256-bit hex 并打印在启动日志）
CDP_DAEMON_TOKEN=my-secret python python/cdp_daemon.py --port 9411
CDP_DAEMON_TOKEN=my-secret node node/cdp-daemon.mjs --port 9412
CDP_DAEMON_TOKEN=my-secret ./edge-cdp-daemon-cpp --port 9413
```

首次启动会建立 WebSocket，**此时浏览器弹一次确认，点允许**。确认之后守护进程才开始监听端口；之后进程活着就一直用这条连接。等确认默认**无限等待**（`CDP_CONNECT_TIMEOUT` 默认 `0`），放多久点都行。

连接成功后，守护进程就是浏览器的镜像（所有 HTTP/WS 请求都必须带 Bearer Token；默认随机 token 见启动日志 `[daemon] bearer token: ...`）：

```bash
TOKEN=<启动日志里的 token；或用 CDP_DAEMON_TOKEN 指定的值>
curl -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:9411/json/version"
curl -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:9411/json/list"
curl -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:9411/json/protocol"
curl -H "Authorization: Bearer $TOKEN" -X PUT "http://127.0.0.1:9411/json/new?url=https://example.com"
```

```js
const headers = { Authorization: `Bearer ${process.env.CDP_DAEMON_TOKEN}` };

// Playwright：传 HTTP 地址或 /json/version 里的 webSocketDebuggerUrl 均可
const browser = await chromium.connectOverCDP("http://127.0.0.1:9411", { headers });

// Puppeteer
const browser = await puppeteer.connect({ browserURL: "http://127.0.0.1:9411", headers });
```

## 暴露的接口（= 浏览器调试端口，不多不少）

### HTTP：透明代理到浏览器调试端口

任何 HTTP 方法/路径都原样转发给浏览器，状态码、响应体格式与浏览器一致；只做一件事：把响应里的浏览器地址（`127.0.0.1:<浏览器端口>` / `localhost:<浏览器端口>`）改写为客户端请求守护进程时使用的地址，使返回的 `webSocketDebuggerUrl` / `devtoolsFrontendUrl` 指向守护进程。浏览器提供的标准接口例如：

| 路径 | 说明 |
| --- | --- |
| `GET /json/version` | 浏览器版本信息 + `webSocketDebuggerUrl`（已改写指向 daemon） |
| `GET /json/list`、`GET /json` | target 列表 + 每个 target 的 `webSocketDebuggerUrl`（已改写） |
| `GET /json/protocol` | CDP 协议定义 |
| `PUT /json/new?url=...` | 新建标签页 |
| `GET /json/activate/<id>` | 激活标签页 |
| `GET /json/close/<id>` | 关闭标签页 |
| `GET /` | 浏览器调试端口的首页（原样透传） |

浏览器返回什么就是什么（例如浏览器不支持的路径同样返回 404）。以前的自定义接口 `/status`、`/targets`、`/use`、`/session`、`/open`、`/nav`、`/js`、`/cdp`、`/shot`、`/cookies`、`/quit` 以及自制的 `GET /` 索引**全部移除**。

### WebSocket：标准 CDP 端点

```
ws://127.0.0.1:9411/devtools/browser/<uuid>      # 与浏览器 /json/version 返回的路径一致
ws://127.0.0.1:9411/devtools/page/<targetId>     # 与浏览器 /json/list 返回的路径一致
```

- 消息格式与定义就是标准 CDP JSON-RPC：`id` / `method` / `params` / `result` / `error` / `sessionId`，事件也是标准事件；不改写字段、不包装。
- 支持**多个客户端并发**：browser 级可同时连多个；page 级每个连接在浏览器里对应一个独立的 `Target.attachToTarget {flatten:true}` session，主 session 的消息与直连浏览器一样不带 `sessionId`。
- 客户端断开只清理它自己的连接和 session，**不关闭上游 WebSocket**；上游连接始终只有一条。断开时还会自动 detach 该客户端拥有的 session，并对其通过 `Target.createBrowserContext` 创建的 `BrowserContext` 发送 `Target.disposeBrowserContext`，不会动其他客户端的标签页。
- **防误操作**：`Browser.close` 不会转发到浏览器，守护进程直接向该客户端返回 `{"id": <原 id>, "result": {}}`（带 sessionId 的请求会原样带回 sessionId）。
- **防打扰**：`--no-focus` 时，所有发往浏览器的 `Target.createTarget` 都会被注入 `"background": true`；`Target.activateTarget` / `Page.bringToFront` 本地返回 `{}` 不转发。
- 非标准路径（`/`、未知 uuid、不存在的 target）像浏览器一样返回 404。
- WebSocket 单帧与单条重组消息上限均为 **128 MB**，超限以 close code `1009` 断开该客户端。

### 行为约定

- **上游断开即退出**：浏览器关闭或上游 WS 出错后，所有下游客户端收到 close 1011，守护进程退出（不重连、不新建第二条 WebSocket）。
- **仅绑定回环**：守护进程始终只监听 `127.0.0.1`（已移除 `--host` / `CDP_DAEMON_HOST`）。
- **Host / Origin 校验**：Host 必须是 `127.0.0.1` / `localhost` / `[::1]`（可带端口），否则返回 `421 Misdirected Request`（防 DNS Rebinding）；任何带 `Origin` 头的 HTTP 或 WS 请求无条件返回 `403 Forbidden`（防网页跨站劫持）。
- **Bearer Token 鉴权**：默认开启，每次启动随机生成 256-bit token（64 位 hex）并打印；HTTP 与 WS 都必须带 `Authorization: Bearer <token>`，否则返回 `401`。token 不会写入审计日志。
- **审计日志**：`--log <path>` 以 JSONL 追加记录启动、HTTP 请求（方法/路径/状态/来源 IP）、WS 连接与断开（类型/清理数量）、CDP 命令方法名与本地拦截事件；**不记录** token、请求/响应体、CDP params 或结果。
- **上游握手不能带 `Origin` 头**：守护进程连浏览器时不带 `Origin`（否则浏览器 403）；下游客户端连守护进程则**禁止**带 `Origin`。

## 命令行参数与环境变量

| CLI 参数 | 环境变量 | 默认 | 说明 |
| --- | --- | --- | --- |
| `--port <port>` | `CDP_DAEMON_PORT` | `9411`（Python） / `9412`（Node） / `9413`（C++） | 监听端口（仅绑定 `127.0.0.1`） |
| `--token <token>` | `CDP_DAEMON_TOKEN` | 随机 256-bit hex（启动日志打印） | Bearer 鉴权令牌（可见 ASCII，不能含空白） |
| `--log <path>` | `CDP_DAEMON_LOG` | 不记录 | 仅含元数据的 JSONL 审计日志路径 |
| `--no-focus` | `CDP_DAEMON_NO_FOCUS`（`1`/`true`/`yes`/`on`） | 关闭 | 新标签页注入 `background:true`，屏蔽 `Target.activateTarget` / `Page.bringToFront` |
| — | `CDP_DEVTOOLS_PORT_FILE` | Edge 稳定版默认目录 | `DevToolsActivePort` 路径 |
| — | `CDP_CONNECT_TIMEOUT` | `0`（永久等待） | 等待人工确认的握手超时（秒数，三个实现统一；支持小数）；`0`、负数、`inf`、`forever`、留空 = 不超时 |

## Windows 单文件 exe（GitHub Release 自动构建）

`.github/workflows/release.yml` 在 GitHub Release 发布时（`release: published`）于 `windows-latest` 上用 PyInstaller（Python 3.8，onefile）把 `python/cdp_daemon.py` 打包为 `edge-cdp-daemon.exe`，随后校验体积（超过 20 MB 直接失败）、对编译产物跑完整的 `tests/ws_smoke.py` 冒烟，最后附加到该 Release 的 assets。也支持 `workflow_dispatch` 手动触发（产物在 Actions artifacts，不发布 Release）。

- 单文件、运行时零依赖（目标机器不需要安装 Python）
- 体积约 6.2 MB
- 参数与环境变量和 `python python/cdp_daemon.py` 完全一致：`edge-cdp-daemon.exe --port 9411 ...`；启动后从日志读取随机 Bearer token，或用 `CDP_DAEMON_TOKEN` / `--token` 指定
- 不在本地构建 exe，仅在 GitHub Actions 上编译产出

### C++ 静态 exe

`.github/workflows/cpp.yml` 在 `master` 推送（`cpp/**` 或工作流变更）、PR 及 Release 发布时，用 `windows-latest` 上的 MinGW-w64 `g++` 静态编译 `cpp/cdp_daemon.cpp`（`-O2 -s -static -static-libgcc -static-libstdc++`，链接 `ws2_32` 与 `bcrypt`，不依赖 MinGW 运行库），输出 `edge-cdp-daemon-cpp-win64.exe`（约 1.1 MB），同样跑完整的 `tests/ws_smoke.py` 冒烟并上传 artifact；Release 时附加到 Release assets（不覆盖 `edge-cdp-daemon.exe`）。也可用 `cpp/CMakeLists.txt` 构建。

## 协议细节（踩过的坑）

- **握手不能带 `Origin` 头**：带上会被浏览器直接 `403 Rejected an incoming WebSocket connection… use --remote-allow-origins`。
- **握手可能耗时十几秒**：浏览器正在等人点确认。
- **帧格式**：客户端 → 服务端必须 mask；文本帧 opcode `0x1`；长度 `<126`、`<65536`（`126` + 2 字节）、更大（`127` + 8 字节）；分片帧按 `fin` 位拼接；ping/pong 正常回应。
- **命令带 sessionId**：`Target.attachToTarget {flatten:true}` 拿到 `sessionId` 后，`Page.*` / `Runtime.*` 都要带上它，否则命令打到浏览器级上下文里无效。
- **本地代理会劫持连接**：机器上若设了 `http_proxy`，连 `127.0.0.1` 也会被转发。脚本启动时清空 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`（含小写）。
- **`localhost` 可能解析到 `::1`**：浏览器只监听 `127.0.0.1`，通过 `http_proxy` 之类造成连接拒绝；守护进程内部统一用 `127.0.0.1` 连浏览器。

## 测试

`tests/mock_cdp.py` 在同一端口模拟浏览器调试 HTTP 接口与浏览器级 WebSocket，`tests/ws_smoke.py` 验证：

- HTTP `/json/version`、`/json/list`、`/json`、`/json/protocol`、`/`、`/json/new`、`/json/activate`、`/json/close` 透传与 URL 改写；旧私有接口全部 404
- browser 级与 page 级 WS 的标准 CDP 收发、事件、70KB 大帧、ping/pong、多客户端并发、id 隔离
- 客户端断开不影响上游（`Mock.getConnCount` 不变）；上游断开后守护进程退出（不重连）

```bash
mkdir -p tests/tmp
printf '9987\n/devtools/browser/mock-uuid\n' > tests/tmp/DevToolsActivePort
export CDP_DAEMON_TOKEN=testtoken123

python tests/mock_cdp.py 9987 &
CDP_DEVTOOLS_PORT_FILE=tests/tmp/DevToolsActivePort python python/cdp_daemon.py --port 9481 &
CDP_DEVTOOLS_PORT_FILE=tests/tmp/DevToolsActivePort node node/cdp-daemon.mjs --port 9482 &
g++ -std=c++17 -O2 -pthread -o /tmp/edge-cdp-daemon-cpp cpp/cdp_daemon.cpp
CDP_DEVTOOLS_PORT_FILE=tests/tmp/DevToolsActivePort /tmp/edge-cdp-daemon-cpp --port 9483 &

python tests/ws_smoke.py 9481
python tests/ws_smoke.py 9482
python tests/ws_smoke.py 9483
```

## 安全

这个进程能读取该浏览器 profile 的全部 cookie、以已登录身份操作页面。现在默认仅绑定 `127.0.0.1`、强制 Bearer Token，并拒绝任何带 `Origin` 或非回环 `Host` 的请求；随机 256-bit token 打印在启动日志中，请勿把日志或 token 泄露给不可信的人。

- 如需固定 token，使用 `--token` 或 `CDP_DAEMON_TOKEN`。
- 如需审计访问，使用 `--log <path>`（仅元数据 JSONL；不记录 token、body、CDP params 与结果）。
- 不要通过反向代理把端口暴露到公网；如确需暴露，请在代理层额外限制来源并保留 Bearer 鉴权。
- 浏览器关掉或上游 WS 断开后守护进程会直接退出，需要重新启动并再次在 Edge 里点确认。

## License

MIT