# edge-cdp-daemon

复用**一条**已授权的 Edge / Chrome 调试 WebSocket，把浏览器的 CDP 接口暴露出来：常规调试端口下 HTTP 调试接口透明代理，WebSocket 端点就是浏览器标准的 `/devtools/browser/<uuid>` 与 `/devtools/page/<targetId>`。Edge `edge://inspect` 通道上游 HTTP 全 404，守护进程会用浏览器级 CDP 本地合成标准 HTTP 发现/控制接口（`/json/protocol` 返回内嵌的完整协议 JSON，详见 [docs/compatibility.md](docs/compatibility.md)）。Playwright / Puppeteer 等标准 CDP 客户端可以直接连接。

C++ 是生产实现；Python、Node 为不依赖第三方库的单文件参考实现，当前功能与 C++ 对齐，后续新特性不要求三端同步（见 [docs/compatibility.md](docs/compatibility.md#python--node-版本的必要性)）。

- **默认开放（`0.0.0.0` + 无鉴权）**：默认监听 `0.0.0.0` 且**不开启 Bearer 鉴权**，开箱即用（可用 `--host` / `CDP_DAEMON_HOST` 改绑 `127.0.0.1`，可用 `--token` / `CDP_DAEMON_TOKEN` 开启鉴权）。
- **鉴权访问控制**：默认不开启 Bearer 鉴权；开启后（`--token` / `CDP_DAEMON_TOKEN`）所有 HTTP 与 WS 请求必须带 `Authorization: Bearer <token>`，未授权时返回 `401`（响应体提示配置/传参方式并附 `WWW-Authenticate: Bearer` 与 `X-CDP-Daemon-Auth: on`）。`GET /` 在授权通过后与 Chrome/Edge 一致返回 200 空 body，不再注入额外 HTML/自定义头。
- **跨站防护**：任何带 `Origin` 的 HTTP 或 WS 请求返回 `403`；监听地址设为回环（如 `127.0.0.1`）时，非回环 `Host` 返回 `421`。
- **防误操作**：下游 `Browser.close`（含无 `id` 消息）本地返回 `{}` 不转发；客户端断开自动 detach 其 session，并销毁其创建的 `BrowserContext`（含在途响应竞态清理）。
- **防打扰**：`--no-focus` 给 `Target.createTarget` 注入 `background:true`，并本地屏蔽 WS 上的 `Target.activateTarget` / `Page.bringToFront`（含无 `id` 消息）以及 HTTP `GET /json/activate/<id>`。
- **审计日志**：`--log <path>` 输出仅含元数据的毫秒级 UTC JSONL（不含 token、请求/响应体或 CDP params）。
- **大载荷与协议保护**：WebSocket 单帧/单消息上限 **128 MB**（超限返回 `1009`，未知 opcode 返回 `1002`）；HTTP 请求/响应体上限 **64 MB**（超限返回 `413`），支持 `Transfer-Encoding: chunked` 请求体。
- **断线自动重连（C++）**：上游 WebSocket 断开时，所有下游客户端收到 close `1011`，守护进程重读 `DevToolsActivePort` 后按 200ms→5s 退避重连（浏览器重启换了端口或 uuid 会自动跟随），重连成功继续服务、进程不退出；重连期间新的 WS 连接返回 `503`。Python / Node 参考实现仍是上游断开即退出。

## 为什么需要它

从 Chrome / Edge **136** 开始：

1. 只要 `--user-data-dir` 指向**默认**用户数据目录，`--remote-debugging-port` / `--remote-debugging-pipe` 会被直接忽略，端口根本不监听。
2. 把默认 profile 复制到别的目录再开端口也不行：v20 Cookie 用 App-Bound Encryption 加密，密钥绑定原 profile。
3. 唯一能带真实登录态的通道是 `edge://inspect` → **Remote debugging** → 勾选 *Allow remote debugging for this browser instance*。但这条通道**每建立一条新的 WebSocket 连接，浏览器都要人工点一次确认**。

这个守护进程就是解法：**连接只建一次，之后所有客户端复用同一条 socket**（C++ 版在上游断开后会自动重读 `DevToolsActivePort` 再连一次，见下文行为约定）。

## 前置：开启调试通道

1. 打开 `edge://inspect`
2. 左侧 **Remote debugging**
3. 勾选 **Allow remote debugging for this browser instance**

勾选后浏览器会在 user-data-dir 写入 `DevToolsActivePort`：

```
19551                                    ← 第 1 行：浏览器调试端口
/devtools/browser/18c8d464-ebba-...      ← 第 2 行：浏览器级 WebSocket 路径（uuid 每次重新勾选都会变）
```

默认按平台查找 Edge 的 `DevToolsActivePort`：
- **Windows**：`%LOCALAPPDATA%\Microsoft\Edge\User Data\DevToolsActivePort`
- **macOS**：`~/Library/Application Support/Microsoft Edge/DevToolsActivePort`
- **Linux**：`~/.config/microsoft-edge/DevToolsActivePort`

如需连接 Chrome 或自定义 profile，用环境变量 `CDP_DEVTOOLS_PORT_FILE` 指向对应文件即可。

## 快速开始

```bash
# Python（3.8+，无第三方依赖；默认 0.0.0.0:9411，无鉴权）
python python/cdp_daemon.py

# Node（18+，无第三方依赖；默认 0.0.0.0:9412，无鉴权）
node node/cdp-daemon.mjs

# C++（C++17，无第三方依赖；默认 0.0.0.0:9413，无鉴权）
g++ -std=c++17 -O2 -pthread -o edge-cdp-daemon-cpp cpp/cdp_daemon.cpp                         # Linux/macOS
g++ -std=c++17 -O2 -pthread -o edge-cdp-daemon-cpp.exe cpp/cdp_daemon.cpp -lws2_32 -lbcrypt  # Windows MinGW
./edge-cdp-daemon-cpp
```

首次启动会建立 WebSocket，**此时浏览器弹一次确认，点允许**。确认之后守护进程才开始监听端口；之后进程活着就一直用这条连接（C++ 版上游断开后会自动重读 `DevToolsActivePort` 重新连接，若浏览器再次要求确认仍会弹窗）。等确认默认**无限等待**（`CDP_CONNECT_TIMEOUT` 默认 `0`），放多久点都行。

### 默认开放模式直接调用

```bash
curl "http://127.0.0.1:9411/"                 # 与 Chrome/Edge 一致：200 text/html 空 body
curl "http://127.0.0.1:9411/json/version"
curl "http://127.0.0.1:9411/json/list"
curl "http://127.0.0.1:9411/json/protocol"
curl -X PUT "http://127.0.0.1:9411/json/new?url=https://example.com"
```

```js
// Playwright（默认无鉴权）
const browser = await chromium.connectOverCDP("http://127.0.0.1:9411");

// Puppeteer
const browser = await puppeteer.connect({ browserURL: "http://127.0.0.1:9411" });
```

### 按需限制监听地址或开启鉴权

```bash
# 仅本机监听 + 开启 Bearer Token 鉴权
CDP_DAEMON_TOKEN=my-secret python python/cdp_daemon.py --host 127.0.0.1 --port 9411
CDP_DAEMON_TOKEN=my-secret node node/cdp-daemon.mjs --host 127.0.0.1 --port 9412
CDP_DAEMON_TOKEN=my-secret ./edge-cdp-daemon-cpp --host 127.0.0.1 --port 9413

# 客户端携带 Authorization 头
curl -H "Authorization: Bearer my-secret" "http://127.0.0.1:9411/json/version"
```

```js
const headers = { Authorization: `Bearer ${process.env.CDP_DAEMON_TOKEN}` };
const browser = await chromium.connectOverCDP("http://127.0.0.1:9411", { headers });
```

## 暴露的接口（= 浏览器调试端口）

### HTTP：透明代理到浏览器调试端口

任何 HTTP 方法/路径都原样转发给浏览器，状态码、响应体格式与浏览器一致；只做两件事：
1. 把响应里的浏览器地址（`127.0.0.1:<浏览器端口>` / `localhost:<浏览器端口>` / `[::1]:<浏览器端口>`）改写为客户端请求守护进程时使用的 `Host`，使返回的 `webSocketDebuggerUrl` / `devtoolsFrontendUrl` 指向守护进程（包括局域网 IP 访问场景）。
2. **Edge 调试通道 HTTP 404 兜底**：Edge 的 edge://inspect「允许远程调试」通道只接受 DevTools WebSocket，对任何 HTTP 请求（包括 `/json/version`、`/json/list`、`/json/new` 等）都返回 `404`。当上游 HTTP 返回 `404` 时，守护进程改用浏览器级 CDP 在本地按 Chrome 159 / Edge 159 实测对齐的公共行为合成响应（浏览器之间不一致的项按 `Browser.getVersion` 的 product 分支，见 `docs/compatibility.md`）：`/json/version` 由 `Browser.getVersion` 合成（映射 `Browser`/`Protocol-Version`/`User-Agent`/`V8-Version`，`WebKit-Version` 写成 `537.36 (<revision>)`，按平台补 `File-Path-Style`）；`/json/list`、`/json` 由 `Target.getTargets` 合成（过滤 `tab`/`browser`，带 `?for_tab` 时保留 `tab`；target 条目带上游的 `faviconUrl`/`parentId`；`devtoolsFrontendUrl` 在 Edge 产品下用 `https://aka.ms/docs-landing-page/serve_rev/<revision>/inspector.html?ws=...`，Chrome/其他产品下用 `https://chrome-devtools-frontend.appspot.com/serve_rev/<revision>/inspector.html?ws=...`，worker 用 `worker_app.html`）；`/json/new` 只接受 `PUT`（其他方法 `405`），按 Chromium 规则把原始 query 组件（去掉 `for_tab`）直接作为 URL（不做 `%` 解码、不把 `url=` 当旧接口参数；`?url=...` 与两种浏览器一样按非法 URL 处理成 `about:blank`），支持 `for_tab`（传 `forTab:true`）与 `--no-focus`（`background:true`），调 `Target.createTarget` 后再用 `Target.getTargetInfo` 取浏览器规范化后的目标描述；`/json/activate/<id>` 调 `Target.activateTarget`、`/json/close/<id>` 调 `Target.closeTarget`（成功/404 均 `application/json; charset=UTF-8`）；`/json/protocol` 按产品返回内嵌的完整 CDP protocol JSON 快照（Chrome 159.0.8154.112：59 个 domain，`cpp/protocol_chrome_json.h`；Edge 159.0.4402.78：62 个 domain，`cpp/protocol_json.h`）；`GET /` 返回 200 `text/html; charset=UTF-8` 空 body；未知路径返回 404 `text/html` 空 body；`/devtools/*`（如 `/devtools/inspector.html?ws=...`）在 404 兜底下仍 302 到 `devtools://devtools/bundled/*`（保留查询串；两种浏览器常规调试口会直接 200 返回内置前端文件，这是当前唯一保留的 HTTP 响应行为差异，因为未内嵌整套前端资源）。合成响应带 Chromium 同款 5 个安全头（COOP/COEP/CORP/X-Frame-Options/CSP）且不带 `Cache-Control`。所有地址都按客户端请求的 `Host` 改写。这样 `chromium.connectOverCDP("http://<host>:<port>")`、Puppeteer 等标准 CDP 客户端可以直接连接；上游正常提供 HTTP 时（常规 `--remote-debugging-port`）仍原样透传。浏览器兼容范围与限制见 [docs/compatibility.md](docs/compatibility.md)。

浏览器提供的标准接口例如：

| 路径 | 说明 |
| --- | --- |
| `GET /` | 浏览器调试端口首页（与 Chrome/Edge 一致：200 `text/html; charset=UTF-8` 空 body） |
| `GET /json/version` | 浏览器版本信息 + `webSocketDebuggerUrl`（已改写指向 daemon；上游 404 时由 `Browser.getVersion` 本地合成，附 `File-Path-Style`） |
| `GET /json/list`、`GET /json` | target 列表 + 每个 target 的 `webSocketDebuggerUrl`（已改写；上游 404 时由 `Target.getTargets` 本地合成，支持 `?for_tab`，带 `faviconUrl`/`parentId`；`devtoolsFrontendUrl` 按 Chrome appspot / Edge aka.ms 产品模板生成） |
| `GET /json/protocol` | CDP 协议定义（上游 404 时按产品返回内嵌完整 protocol JSON：Chrome 59 domain / Edge 62 domain） |
| `PUT /json/new?<url>`（只接受 PUT，GET 返回 405；`?url=...` 与浏览器一样按非法原始 URL 处理为 `about:blank`） | 新建标签页（上游 404 时由 `Target.createTarget` 合成；支持 `for_tab` 传 `forTab:true`；`--no-focus` 注入 `background:true`） |
| `GET /devtools/*` | 上游 404 时 302 到 `devtools://devtools/bundled/*`（如 `/devtools/inspector.html?ws=...`；浏览器常规调试口是 200 返回前端资源，当前未内嵌整套前端资源，保留 302 差异） |
| `GET /json/activate/<id>` | 激活标签页（`--no-focus` 时本地屏蔽不转发；上游 404 时由 `Target.activateTarget` 合成） |
| `GET /json/close/<id>` | 关闭标签页（上游 404 时由 `Target.closeTarget` 合成） |

HTTP 代理保护：
- 支持 `Transfer-Encoding: chunked` 请求体转发；
- 请求体与响应体上限均为 **64 MB**（超限返回 `413`）；
- 重复或非法的 `Content-Length` 返回 `400`；
- 浏览器不支持的路径原样返回 `404`；当上游对上述标准调试 HTTP 路径返回 `404` 时（Edge edge://inspect 通道），由守护进程本地合成 `200`（不存在的 target 返回 `404`），见上。

### WebSocket：标准 CDP 端点

```
ws://<host>:<port>/devtools/browser/<uuid>      # 与浏览器 /json/version 返回的路径一致
ws://<host>:<port>/devtools/page/<targetId>     # 与浏览器 /json/list 返回的路径一致
```

- 消息格式与定义就是标准 CDP JSON-RPC：`id` / `method` / `params` / `result` / `error` / `sessionId`，事件也是标准事件；不改写字段、不包装。
- 支持**多个客户端并发**：browser 级可同时连多个（单开启者 `Target.setAutoAttach` 会精确归属其子 session 并隔离事件）；page 级每个连接在浏览器里对应一个独立的 `Target.attachToTarget {flatten:true}` session，主 session 的消息与直连浏览器一样不带 `sessionId`。
- 客户端断开只清理它自己的连接和 session，**不关闭上游 WebSocket**；断开时自动 detach 其拥有的 session，并对其通过 `Target.createBrowserContext` 创建的 `BrowserContext` 发送 `Target.disposeBrowserContext`（即使响应仍在途，到达后也会补发清理）。
- **防误操作**：`Browser.close`（无论是否带 `id`）不会转发到浏览器；带 `id` 时直接返回 `{"id": <原 id>, "result": {}}`（带 `sessionId` 则原样带回）。
- **防打扰**：`--no-focus` 时，发往浏览器的 `Target.createTarget` 会被注入 `"background": true`；`Target.activateTarget` / `Page.bringToFront`（无论是否带 `id`）本地屏蔽不转发。
- 非标准路径（`/`、不存在的 target、错误的 browser uuid）返回 `404`；`/devtools/browser/<uuid>` 必须与 `DevToolsActivePort` 中的 uuid 精确一致（与 Edge 159 实测一致：错误 uuid 的 WS 握手返回 404）。
- WebSocket 单帧与单条重组消息上限均为 **128 MB**（超限以 `1009` 关闭）；未知 opcode 以 `1002` 关闭。
- 上游握手严格校验 `Sec-WebSocket-Accept`（必选、区分大小写 Base64），且不带 `Origin` 头。

### 行为约定

- **上游断开自动重连（C++）**：浏览器关闭或上游 WS 出错后，所有下游客户端收到 close `1011`（在途请求以 `upstream closed` 失败），守护进程重读 `DevToolsActivePort`（端口 / uuid 变了自动跟随，文件读不到则沿用上一次的值）并按 200ms→5s 指数退避重试连接（每次握手仍受 `CDP_CONNECT_TIMEOUT` 约束），重连成功后继续服务；重连期间新的 WS 握手返回 `503`。审计日志记一条 `reconnect` 事件。Python / Node 参考实现仍是上游断开即退出。
- **监听与 Host 校验**：默认绑定 `0.0.0.0` 并允许任意合法 `Host`（便于局域网访问）；当 `--host` / `CDP_DAEMON_HOST` 设为 `127.0.0.1` / `localhost` / `::1` 时，非回环 `Host` 返回 `421 Misdirected Request`。重复 `Host` 或非法端口一律返回 `421`。
- **Origin 校验**：任何带 `Origin` 头的 HTTP 或 WS 请求无条件返回 `403 Forbidden`。
- **Bearer 鉴权（默认关闭）**：默认不开启鉴权；仅当显式设置 `--token` 或 `CDP_DAEMON_TOKEN` 时开启。开启后所有 HTTP 与 WS 请求必须带唯一的 `Authorization: Bearer <token>` 头，否则返回 `401 Unauthorized`（含 `WWW-Authenticate: Bearer` 与 `X-CDP-Daemon-Auth: on`）。
- **审计日志**：`--log <path>` 以 JSONL 追加记录启动、HTTP 请求（方法/路径/状态/来源 IP）、WS 连接与断开（类型/清理数量）、CDP 命令方法名与本地拦截/改写事件（毫秒级 UTC ISO 时间戳）；**不记录** token、请求/响应体、CDP params 或结果。

## 命令行参数与环境变量

CLI 参数优先级高于环境变量。

| CLI 参数 | 环境变量 | 默认 | 说明 |
| --- | --- | --- | --- |
| `--host <host>` | `CDP_DAEMON_HOST` | `0.0.0.0` | 监听地址（默认全网卡；设为 `127.0.0.1` 等回环地址时启用回环 `Host` 校验） |
| `--port <port>` | `CDP_DAEMON_PORT` | `9411`（Python） / `9412`（Node） / `9413`（C++） | 监听端口 |
| `--token <token>` | `CDP_DAEMON_TOKEN` | 不开启鉴权（空） | 显式设置时开启 Bearer 鉴权（可见 ASCII，不含空白）；客户端传 `Authorization: Bearer <token>` |
| `--log <path>` | `CDP_DAEMON_LOG` | 不记录 | 仅含元数据的 JSONL 审计日志路径 |
| `--no-focus` | `CDP_DAEMON_NO_FOCUS`（`1`/`true`/`yes`/`on`） | 关闭 | 新标签页注入 `background:true`，屏蔽 WS `Target.activateTarget` / `Page.bringToFront` 与 HTTP `/json/activate/<id>` |
| — | `CDP_DEVTOOLS_PORT_FILE` | 按平台默认 Edge 目录 | `DevToolsActivePort` 路径 |
| — | `CDP_CONNECT_TIMEOUT` | `0`（永久等待） | 等待人工确认的握手超时（秒，支持小数）；`0`、负数、`inf`、`forever`、`never`、`none`、留空 = 不超时 |

## Windows 构建（GitHub Actions）

- **Python 单文件 exe**：`.github/workflows/release.yml` 在 Release 发布或手动触发时于 `windows-latest` 用 PyInstaller 打包 `python/cdp_daemon.py` 为 `edge-cdp-daemon.exe` 并跑烟雾测试。
- **C++ 静态 exe**：`.github/workflows/cpp.yml` 在 `cpp/**` 变更、PR、Release 或手动触发时用 MinGW-w64 静态编译 `cpp/cdp_daemon.cpp` 为 `edge-cdp-daemon-cpp-win64.exe`（链接 `ws2_32`、`bcrypt`），跑完 `tests/ws_smoke.py` 与 `tests/regression_test.py` 后上传 artifact / 附加到 Release。也可用 `cpp/CMakeLists.txt` 本地构建。

Windows 监听 socket 使用 `SO_EXCLUSIVEADDRUSE`，避免同端口被其他进程复用劫持。

## 协议细节（踩过的坑）

- **上游握手不能带 `Origin` 头**：带上会被浏览器直接 `403 Rejected an incoming WebSocket connection… use --remote-allow-origins`。
- **握手可能耗时十几秒**：浏览器正在等人点确认。
- **帧格式**：客户端 → 服务端必须 mask；文本帧 opcode `0x1`；长度 `<126`、`<65536`（`126` + 2 字节）、更大（`127` + 8 字节）；分片帧按 `fin` 位拼接；ping/pong 正常回应。
- **命令带 `sessionId`**：`Target.attachToTarget {flatten:true}` 拿到 `sessionId` 后，`Page.*` / `Runtime.*` 都要带上它，否则命令打到浏览器级上下文里无效。
- **本地代理会劫持连接**：机器上若设了 `http_proxy`，连 `127.0.0.1` 也会被转发。Python 版启动时自动清空 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`（含小写）。
- **`localhost` 可能解析到 `::1`**：守护进程内部统一用 `127.0.0.1` 连接浏览器。

## 测试

仓库提供三份测试脚本：
- `tests/mock_cdp.py`：同端口模拟浏览器调试 HTTP 接口与浏览器级 WebSocket。
- `tests/ws_smoke.py`：覆盖 HTTP 透传与 URL 改写、`GET /` 与浏览器一致的响应（参考实现仍注入 banner 时兼容断言）、安全门禁（`401` / `403` / `421` / 重复头）、`chunked` / `413` / `400`、`Browser.close` 本地拦截（含无 `id`）、260 层深层 JSON、在途 `createBrowserContext` / `attachToTarget` 断开清理、多客户端 `setAutoAttach` 隔离、`1002` / `1009` 错误关闭与上游断开行为（C++ 重连并继续服务、参考实现退出）。
- `tests/regression_test.py`：一键对 Python / Node / C++ 三端执行全量回归，额外验证缺失/大小写错误的 `Sec-WebSocket-Accept` 拒绝、默认 `0.0.0.0` + 无鉴权模式、`--host 127.0.0.1` 回环限制、`--no-focus`（WS + HTTP）、`--log` 审计脱敏与毫秒时间戳、以及并发快连快断压测。

```bash
# 一键运行三端全量回归测试（会自动用 g++ 编译 C++）
python tests/regression_test.py

# 仅跑指定实现
python tests/regression_test.py --only python node
python tests/regression_test.py --only cpp --cpp-bin /path/to/edge-cdp-daemon-cpp
```

## 使用提醒

这个进程能读取该浏览器 profile 的全部 Cookie、以已登录身份操作页面。由于**默认监听 `0.0.0.0` 且关闭鉴权**，若你所在网络存在不可信设备，建议显式加上：

```bash
--host 127.0.0.1 --token <your-secret>
```

- 不要直接把无鉴权端口暴露到公网。
- 如需审计访问，使用 `--log <path>`（仅记录元数据，不记录 token 与 CDP params）。
- C++ 版上游 WS 断开后会自动重读 `DevToolsActivePort` 重连（若浏览器再次要求确认会再弹一次窗）；Python / Node 版仍会直接退出，需要重新启动。

## License

MIT