# edge-cdp-daemon

复用**一条**已授权的 Edge / Chrome 调试 WebSocket，把浏览器的 CDP 接口原样暴露出来：HTTP 调试接口透明代理，WebSocket 端点就是浏览器标准的 `/devtools/browser/<uuid>` 与 `/devtools/page/<targetId>`。**接口格式与定义和浏览器完全一致，不多不少**，Playwright / Puppeteer / 任意标准 CDP 客户端可以直接连接。
Python、Node 与 C++ 三份**零依赖单文件**实现，行为一致。

**公开、匿名**：没有 token、IP 白名单或任何鉴权，默认监听 `0.0.0.0`。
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

# C++（C++17，无第三方依赖；Linux/macOS 需 pthread，Windows 需 ws2_32）
g++ -std=c++17 -O2 -pthread -o edge-cdp-daemon-cpp cpp/cdp_daemon.cpp
./edge-cdp-daemon-cpp

# 只监听本机
python python/cdp_daemon.py --host 127.0.0.1 --port 9411
node node/cdp-daemon.mjs --host 127.0.0.1 --port 9412
./edge-cdp-daemon-cpp --host 127.0.0.1 --port 9413
```

首次启动会建立 WebSocket，**此时浏览器弹一次确认，点允许**。确认之后守护进程才开始监听端口；之后进程活着就一直用这条连接。等确认默认**无限等待**（`CDP_CONNECT_TIMEOUT` 默认 `0`），放多久点都行。

连接成功后，守护进程就是浏览器的镜像：

```bash
curl "http://127.0.0.1:9411/json/version"
curl "http://127.0.0.1:9411/json/list"
curl "http://127.0.0.1:9411/json/protocol"
curl -X PUT "http://127.0.0.1:9411/json/new?url=https://example.com"
```

```js
// Playwright：传 HTTP 地址或 /json/version 里的 webSocketDebuggerUrl 均可
const browser = await chromium.connectOverCDP("http://127.0.0.1:9411");

// Puppeteer
const browser = await puppeteer.connect({ browserURL: "http://127.0.0.1:9411" });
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
ws://<daemon-host>:9411/devtools/browser/<uuid>      # 与浏览器 /json/version 返回的路径一致
ws://<daemon-host>:9411/devtools/page/<targetId>     # 与浏览器 /json/list 返回的路径一致
```

- 消息格式与定义就是标准 CDP JSON-RPC：`id` / `method` / `params` / `result` / `error` / `sessionId`，事件也是标准事件；不改写字段、不包装。
- 支持**多个客户端并发**：browser 级可同时连多个；page 级每个连接在浏览器里对应一个独立的 `Target.attachToTarget {flatten:true}` session，主 session 的消息与直连浏览器一样不带 `sessionId`。
- 客户端断开只清理它自己的连接和 session，**不关闭上游 WebSocket**；上游连接始终只有一条。
- 非标准路径（`/`、未知 uuid、不存在的 target）像浏览器一样返回 404。

### 行为约定

- **上游断开即退出**：浏览器关闭或上游 WS 出错后，所有下游客户端收到 close 1011，守护进程退出（不重连、不新建第二条 WebSocket）。
- **握手不能带 `Origin` 头**：守护进程连浏览器时不带 `Origin`（否则浏览器 403）。下游客户端连守护进程没有这个限制。
- **没有鉴权**：不读 token，不做 IP 过滤；默认监听 `0.0.0.0`，任何能访问端口的人都可以完全控制该浏览器（见下方「安全」）。

## 命令行参数与环境变量

| CLI 参数 | 环境变量 | 默认 | 说明 |
| --- | --- | --- | --- |
| `--host <addr>` | `CDP_DAEMON_HOST` | `0.0.0.0` | 监听地址（公开匿名；要限制本机可设 `127.0.0.1`） |
| `--port <port>` | `CDP_DAEMON_PORT` | `9411`（Python） / `9412`（Node） / `9413`（C++） | 监听端口 |
| — | `CDP_DEVTOOLS_PORT_FILE` | Edge 稳定版默认目录 | `DevToolsActivePort` 路径 |
| — | `CDP_CONNECT_TIMEOUT` | `0`（永久等待） | 等待人工确认的握手超时（秒 / 毫秒）；`0`、负数、`inf`、`forever`、留空 = 不超时 |

## Windows 单文件 exe（GitHub Release 自动构建）

`.github/workflows/release.yml` 在 GitHub Release 发布时（`release: published`）于 `windows-latest` 上用 PyInstaller（Python 3.8，onefile）把 `python/cdp_daemon.py` 打包为 `edge-cdp-daemon.exe`，随后校验体积（超过 20 MB 直接失败）、对编译产物跑完整的 `tests/ws_smoke.py` 冒烟，最后附加到该 Release 的 assets。也支持 `workflow_dispatch` 手动触发（产物在 Actions artifacts，不发布 Release）。

- 单文件、运行时零依赖（目标机器不需要安装 Python）
- 体积约 6.2 MB
- 参数与环境变量和 `python python/cdp_daemon.py` 完全一致：`edge-cdp-daemon.exe --port 9411 ...`
- 不在本地构建 exe，仅在 GitHub Actions 上编译产出

### C++ 静态 exe

`.github/workflows/cpp.yml` 在 `master` 推送（`cpp/**` 或工作流变更）、PR 及 Release 发布时，用 `windows-latest` 上的 MinGW-w64 `g++` 静态编译 `cpp/cdp_daemon.cpp`（`-O2 -s -static -static-libgcc -static-libstdc++`，不依赖 MinGW 运行库），输出 `edge-cdp-daemon-cpp-win64.exe`（约 1.1 MB），同样跑完整的 `tests/ws_smoke.py` 冒烟并上传 artifact；Release 时附加到 Release assets（不覆盖 `edge-cdp-daemon.exe`）。也可用 `cpp/CMakeLists.txt` 构建。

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

这个进程能读取该浏览器 profile 的全部 cookie、以已登录身份操作页面，且按设计要求**公开、匿名**（无 token、无 IP 白名单，默认监听 `0.0.0.0`）。任何能访问该端口的人都能完全接管浏览器。

- 如果只想本机访问，启动时加 `--host 127.0.0.1`。
- 对外暴露时请自行用防火墙/网络隔离限制来源，或在其前面加带鉴权的反向代理（注意 WebSocket 也需要代理）。
- 浏览器关掉或上游 WS 断开后守护进程会直接退出，需要重新启动并再次在 Edge 里点确认。

## License

MIT