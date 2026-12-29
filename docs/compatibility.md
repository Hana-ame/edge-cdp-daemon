# 浏览器兼容性与协议边界

本文说明 `edge-cdp-daemon` 对 **Chrome / Edge / Firefox** 的实际兼容范围、哪些请求走透传、哪些请求由本地兜底合成，以及 `/json/protocol` 和 Firefox 的已知边界。

## 结论速览

| 浏览器 / 调试通道 | 上游 HTTP 调试接口 | 守护进程行为 | 兼容结论 |
| --- | --- | --- | --- |
| Chrome，`--remote-debugging-port` | 正常提供（200） | HTTP 原样透传；WS 透传 | **兼容**（浏览器不提供的能力除外） |
| Edge，`--remote-debugging-port` | 正常提供（200） | HTTP 原样透传；WS 透传 | **兼容**（浏览器不提供的能力除外） |
| Edge，`edge://inspect` → Allow remote debugging | 所有 HTTP 请求均返回 `404`，仅暴露浏览器级 WS | HTTP 优先转发上游，404 时用浏览器级 CDP 在本地合成；browser WS 透传；page WS 由 `Target.attachToTarget` 建立 session | **兼容**：`connectOverCDP` / Puppeteer 等可用；C++ 版 `/json/protocol` 按产品返回内嵌完整协议 JSON（Chrome 59 / Edge 62 domain）；`/devtools/*` 仍 302 到浏览器内置 `devtools://` 前端（唯一保留的 HTTP 行为差异） |
| Firefox 141+ | 无 CDP（已移除） | — | **不兼容**：Firefox 使用 WebDriver BiDi |
| Firefox 129–140 ESR 的实验性 CDP | 需手动开启实验偏好，能力不完整 | — | **不作为兼容目标** |

> 说明：Chrome / Edge 136+ 对默认 `--user-data-dir` 会忽略 `--remote-debugging-port`，这是浏览器自身限制，不是守护进程兼容性问题；此时可用 `edge://inspect` 通道或自定义 profile。

## 透传与兜底边界

守护进程处理 HTTP 的顺序：

1. **先把请求原样转发给上游调试端口**（只改写 `Host` 等必要头）。
2. 上游返回 `404` 时进入本地合成分支：标准调试路径按 Chrome/Edge 实测公共行为合成；未匹配的未知路径综合成与两种浏览器一致的 `404 text/html` 空 body。
3. 上游能正常返回 HTTP（常规 `--remote-debugging-port`）时**完全透传**，不做任何合成。
4. 未知路径上游本身返回 `404` 时透传上游（Chrome/Edge 常规调试口就是 `404 text/html` 空 body）。

### 为什么 Edge `edge://inspect` 通道不能透传 HTTP？

该通道的上游调试端口只接受浏览器级 WebSocket（`/devtools/browser/<uuid>`），对 `/json/version`、`/json/list`、`/json/new` 等所有 HTTP 请求都返回 `404`。**上游没有 HTTP 响应可透传**，只有两个选择：

- 把 `404` 原样返回：Playwright `connectOverCDP` 等客户端在发现阶段直接失败；
- 用已建立的浏览器级 CDP 连接在本地合成标准 HTTP 发现/控制接口（当前实现）。

### `edge://inspect` 通道下的接口来源

| 请求 | 本地兜底实现 |
| --- | --- |
| `GET /`、`HEAD /` | 与 Chrome/Edge 一致：`200 text/html; charset=UTF-8` 空 body，无 `X-CDP-Daemon-Auth` 头 |
| `GET /json/version`、`HEAD /json/version` | 调用 `Browser.getVersion`，映射 `Browser` / `Protocol-Version` / `User-Agent` / `V8-Version`，`WebKit-Version` 按 Chromium 的 `537.36 (<revision>)` 包装，并按平台补 `File-Path-Style`（`windows` / `posix`）与 `webSocketDebuggerUrl` |
| `GET /json/list`、`GET /json` | 调用 `Target.getTargets`，默认过滤 `tab` / `browser`，带 `?for_tab` 时保留 `tab`；为每个 target 生成 `devtoolsFrontendUrl` 与 `ws://<Host>/devtools/page/<id>`，并带上游的 `faviconUrl` / `parentId`（有则带）；`devtoolsFrontendUrl` 按 `Browser.getVersion` 的 product 分支：Edge 用 `https://aka.ms/docs-landing-page/serve_rev/<revision>/inspector.html?ws=...`，Chrome/其他用 `https://chrome-devtools-frontend.appspot.com/serve_rev/<revision>/inspector.html?ws=...`（worker 用 `worker_app.html`） |
| `GET /json/protocol`、`HEAD /json/protocol` | 按产品返回内嵌的完整 CDP protocol JSON：Edge 用 `cpp/protocol_json.h`（Edge 159.0.4402.78 快照，62 domain），Chrome/其他用 `cpp/protocol_chrome_json.h`（Chrome for Testing 159.0.8154.112 快照，59 domain），见下节 |
| `PUT /json/new?<url>`（只接受 `PUT`，其他方法返回 `405`；支持 `for_tab`） | 调 `Target.createTarget`（`for_tab` 时传 `forTab:true`，`--no-focus` 时注入 `background:true`），随后 `Target.getTargetInfo` 取浏览器规范化后的 target 描述；原始 query 组件直接作为 URL（不 `%` 解码，不识别 `url=` 旧键；`?url=https%3A%2F%2F...` 与 Chrome/Edge 一样按非法 URL -> `about:blank`） |
| `GET /json/activate/<id>` | 调用 `Target.activateTarget`（`--no-focus` 下本地屏蔽，不转发） |
| `GET /json/close/<id>` | 调用 `Target.closeTarget`，失败返回 `404` |
| `GET /devtools/<path>?<query>` | 404 兜底下 302 到 `devtools://devtools/bundled/<path>?<query>`（如 `/devtools/inspector.html?ws=...`）；上游能提供前端资源的常规模式仍透传。**Chrome/Edge 常规调试口此路径是 200 返回内置前端文件，这里是当前唯一保留的 HTTP 行为差异（未内嵌整套 DevTools 前端资源）** |
| 未知路径 | 404 `text/html` 空 body（与 Chrome/Edge 一致；404 兜底时本地合成） |

WebSocket 侧：

- `/devtools/browser/<uuid>`（必须与 `DevToolsActivePort` 中的 uuid 精确匹配；Edge 159 实测错误 uuid 返回 404）：与上游浏览器级 WS 透传；
- `/devtools/page/<targetId>`：上游没有这个现成端点，由守护进程调用 `Target.attachToTarget {flatten:true}` 建立 page session，消息仍是标准 CDP JSON-RPC；
- CDP 命令和事件本身不重新实现，能力取决于浏览器上游。

## `/json/protocol` 实现说明

在 404 兜底模式下，C++ 版的 `/json/protocol` 直接返回 **内嵌的完整 CDP protocol JSON**，并按 `Browser.getVersion` 的 product 选择对应浏览器快照：

- **Chrome / 其他产品**：来源 Google Chrome for Testing 159.0.8154.112 的 `GET /json/protocol` 原文（2026-12-29 采集），`version` 1.3，59 个 domain；压缩空白后按 16 KB 分块写入 `cpp/protocol_chrome_json.h`（707,634 字节，原 1,641,123 字节），JSON 解析后与浏览器原文完全相等。
- **Edge 产品（`Edg/`）**：来源 Microsoft Edge 159.0.4402.78 的 `GET /json/protocol` 原文（2026-12-29 采集），`version` 1.3，62 个 domain（比 Chrome 多 Edge 专属的 `EdgeDOMMemory` / `EdgeDevToolsSnapshot` / `EdgeTesting`）；压缩后按 16 KB 分块写入 `cpp/protocol_json.h`（720,853 字节，原 1,673,666 字节），JSON 解析后与浏览器原文完全相等。
- 两者共享的 5 个 domain 内容也有差异：`Animation`（Edge 多 `svgAnimationRegistered` 事件）、`Audits`（Edge 的 `InspectorIssueCode` 多 `EdgeSvgDetectionAnimationWarning`）、`Browser.PermissionType`（Edge 多 `edgeSleepingTabs`、`edgeFileAccess`）、`Preload.PrerenderFinalStatus`（Edge 多 `EdgeUserAgentOverrideDiffers`）、`Target.TargetInfo`（Edge 有 `pid`，Chrome 有 `embedderData` 且无 `pid`）。
- 每个 domain 带完整的 `commands` / `events` / `types` / `parameters` / `returns`；`chrome-remote-interface` 的 `Protocol()` 等依赖完整协议定义的客户端可用。
- 这是协议快照（version 1.3）；上游可见的新实验特性以上游 `Schema.getDomains` 为准，不在快照内。上游返回非 404 时仍原样透传浏览器的 `/json/protocol`。

### 与浏览器实测行为的差异清单

2026-12-29 用 headless Chrome for Testing 159.0.8154.112（端口 9632）和 headless Edge 159.0.4402.78（端口 9631/9633）逐项实测：

**Chrome 与 Edge 一致、且 daemon 已对齐的项**：`/json/version`、`/json/list`、`/json/new`（GET 405 / PUT-only、原始 URL `%20` 保留、`for_tab` 返回 `type=tab,url=""`、`?url=...` 开 `about:blank`）、`/json/activate`、`/json/close`（成功/404 body + `application/json; charset=UTF-8`）、`/`（200 `text/html; charset=UTF-8` 空 body）、未知路径（404 `text/html` 空 body）、5 个安全响应头（COOP/COEP/CORP/X-Frame-Options/CSP）、无 `Cache-Control`、WS 错误 uuid/未知路径 404。

**Chrome 与 Edge 之间的差异（daemon 按 product 分支或随上游原样返回）**：

- `/json/version` 的 `Browser`、`User-Agent`、`V8-Version`、`WebKit-Version` 的 revision 是浏览器自身值（Chrome 159.0.8154.112 vs Edge 159.0.4402.78）；daemon 通过 `Browser.getVersion` 原样映射。
- `devtoolsFrontendUrl` 前缀：Chrome 用 `https://chrome-devtools-frontend.appspot.com/serve_rev/@<rev>/<inspector|worker_app>.html?ws=...`，Edge 用 `https://aka.ms/docs-landing-page/serve_rev/@<rev>/...`，daemon 已按 product 分支。
- `/json/protocol`：Chrome 59 domain vs Edge 62 domain，且 `Animation`/`Audits`/`Browser`/`Preload`/`Target` 5 个公共 domain 内容有差异（详见上节）；daemon 按 product 选择内嵌快照。
- `/devtools/inspector.html` 返回的内置前端 HTML 内容不同（Chrome 990 字节、Edge 1196 字节，均 200 `text/html`）；daemon 对两者统一走 302（见下）。
- 调试通道形态：Edge `edge://inspect` 通道所有 HTTP 404 只有 browser WS；Chrome 常规 `--remote-debugging-port` 直接提供 HTTP 200，daemon 对 Chrome 正常调试口为完全透传。

**仍保留的 daemon 有意差异（浏览器一侧为两者一致或两者皆 200/302 情形）**：

- `/devtools/*`：Chrome/Edge 常规调试口 200 返回内置 DevTools 前端资源；daemon 不内嵌整套前端资源，在 404 兜底下 302 到 `devtools://devtools/bundled/<path>?<query>`。
- 合成 JSON 使用紧凑序列化（`/json/protocol` 为压缩版），字段/语义与浏览器一致，但空白换行与浏览器 pretty-print 不同。
- 鉴权层（默认关闭）：开启 `--token` 后 daemon 会返回浏览器没有的 `401`/`X-CDP-Daemon-Auth` 等；授权通过后的 `GET /` 已与浏览器一致为空 200。
- Python / Node 参考实现未同步：仍保留旧 HTTP 404 兜底的 banner 首页与 `?url=` 兼容行为、`/json/protocol` 仅为 `Schema.getDomains` 骨架。

## Firefox：不兼容，为什么

- Firefox 从 129 起弃用实验性 CDP 支持，Firefox 141（2025-06）已彻底移除 CDP 实现及 `remote.active-protocols` 偏好项。
- 当前 Firefox 的 `--remote-debugging-port` 启动的是 Remote Agent，提供 **WebDriver BiDi** WebSocket：`ws://127.0.0.1:<port>/session`。它没有 CDP 的 `/json/version`、`/json/list`、`/devtools/browser/<uuid>` 语义。
- 因此不存在可透传的 CDP 上游，也没有浏览器级 CDP 可供合成。要让 CDP 客户端操作 Firefox，只能另写 **CDP ↔ WebDriver BiDi 协议翻译层**。

参考：

- <https://fxdx.dev/cdp-retirement-in-firefox/>
- <https://developer.mozilla.org/en-US/docs/Mozilla/Firefox/Releases/141>
- <https://developer.mozilla.org/en-US/docs/Web/WebDriver/How_to/Create_BiDi_connection>

### 如果将来做 CDP ↔ BiDi 翻译层（未实现）

这会是一个独立项目/独立模式，不应混入当前的透传守护进程。最小设计边界：

1. 前端提供 CDP 风格的 HTTP 发现接口 + 浏览器级 WS；
2. 后端连接 Firefox Remote Agent 的 BiDi WS（`/session`，`session.new`）；用 `browsingContext.getTree` 枚举上下文并合成为 CDP target；
3. 只映射可对应的子集：`browsingContext.*`（导航/窗口）、`script.*`（`Runtime.evaluate` 等）、`network.*`、`input.*`（鼠标/键盘）、`storage.*` 的部分能力；
4. 无法对应的 CDP 方法返回 JSON-RPC `-32601`（Method not found）并记录文档化的不支持清单；
5. 不要在文档中宣称“支持完整 CDP”：BiDi 并不等价覆盖 CDP 的 DOM、Debugger、Profiler 等域；Firefox 断点调试需要额外的 DevTools RDP 通道（`--start-debugger-server`），不是单纯 BiDi。

## Python / Node 版本的必要性

- **C++ 是生产实现**：Windows exe 产物来自 C++，实际部署的 daemon 也应只跑 C++ 版本。
- **Python 版本**：用于本地开发、阅读参考和回归测试便利，保留；但新特性不要求追平。
- **Node 版本**：可选参考实现，不服务任何生产部署；可冻结在现有能力。
- 因此 `edge://inspect` 兜底、完整 `/json/protocol`、未来可能的 Firefox 翻译层等后续能力，**只需在 C++ 中实现**，不需要三端同步。当前 C++ 已补齐按产品的完整 `/json/protocol`（Chrome 59 domain / Edge 62 domain 双快照）、`/json/new` 的 PUT-only/原始 URL/`for_tab`、`/json/*` 响应的 content-type 与安全响应头、`GET /` 空 200、未知路径空 404 等；`/devtools/*` 仍 302；Python / Node 仍停在旧的 HTTP 404 兜底（`/json/protocol` 骨架、`/json/new` 兼容 GET、首页 banner）。