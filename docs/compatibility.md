# 浏览器兼容性与协议边界

本文说明 `edge-cdp-daemon` 对 **Chrome / Edge / Firefox** 的实际兼容范围、哪些请求走透传、哪些请求由本地兜底合成，以及 `/json/protocol` 和 Firefox 的已知边界。

## 结论速览

| 浏览器 / 调试通道 | 上游 HTTP 调试接口 | 守护进程行为 | 兼容结论 |
| --- | --- | --- | --- |
| Chrome，`--remote-debugging-port` | 正常提供（200） | HTTP 原样透传；WS 透传 | **兼容**（浏览器不提供的能力除外） |
| Edge，`--remote-debugging-port` | 正常提供（200） | HTTP 原样透传；WS 透传 | **兼容**（浏览器不提供的能力除外） |
| Edge，`edge://inspect` → Allow remote debugging | 所有 HTTP 请求均返回 `404`，仅暴露浏览器级 WS | HTTP 优先转发上游，404 时用浏览器级 CDP 在本地合成；browser WS 透传；page WS 由 `Target.attachToTarget` 建立 session | **兼容**：`connectOverCDP` / Puppeteer 等可用；C++ 版 `/json/protocol` 返回内嵌完整协议 JSON；`/devtools/*` 302 到浏览器内置 `devtools://` 前端 |
| Firefox 141+ | 无 CDP（已移除） | — | **不兼容**：Firefox 使用 WebDriver BiDi |
| Firefox 129–140 ESR 的实验性 CDP | 需手动开启实验偏好，能力不完整 | — | **不作为兼容目标** |

> 说明：Chrome / Edge 136+ 对默认 `--user-data-dir` 会忽略 `--remote-debugging-port`，这是浏览器自身限制，不是守护进程兼容性问题；此时可用 `edge://inspect` 通道或自定义 profile。

## 透传与兜底边界

守护进程处理 HTTP 的顺序：

1. **先把请求原样转发给上游调试端口**（只改写 `Host` 等必要头）。
2. 只有上游对**标准调试路径**返回 `404` 时，才进入本地合成分支。
3. 上游能正常返回 HTTP（常规 `--remote-debugging-port`）时**完全透传**，不做任何合成。
4. 未知路径仍透传上游的 `404`。

### 为什么 Edge `edge://inspect` 通道不能透传 HTTP？

该通道的上游调试端口只接受浏览器级 WebSocket（`/devtools/browser/<uuid>`），对 `/json/version`、`/json/list`、`/json/new` 等所有 HTTP 请求都返回 `404`。**上游没有 HTTP 响应可透传**，只有两个选择：

- 把 `404` 原样返回：Playwright `connectOverCDP` 等客户端在发现阶段直接失败；
- 用已建立的浏览器级 CDP 连接在本地合成标准 HTTP 发现/控制接口（当前实现）。

### `edge://inspect` 通道下的接口来源

| 请求 | 本地兜底实现 |
| --- | --- |
| `GET /`、`HEAD /` | 合成 HTML 首页（含鉴权状态提示） |
| `GET /json/version`、`HEAD /json/version` | 调用 `Browser.getVersion`，映射 `Browser` / `Protocol-Version` / `User-Agent` / `V8-Version`，`WebKit-Version` 按 Chromium 的 `537.36 (<revision>)` 包装，并按平台补 `File-Path-Style`（`windows` / `posix`）与 `webSocketDebuggerUrl` |
| `GET /json/list`、`GET /json` | 调用 `Target.getTargets`，默认过滤 `tab` / `browser`，带 `?for_tab` 时保留 `tab`；为每个 target 生成 `devtoolsFrontendUrl` 与 `ws://<Host>/devtools/page/<id>`，并带上游的 `faviconUrl` / `parentId`（有则带）；Edge 产品串下 `devtoolsFrontendUrl` 与 Edge 一致使用 `https://aka.ms/docs-landing-page/serve_rev/<revision>/inspector.html?ws=...`（worker 用 `worker_app.html`） |
| `GET /json/protocol`、`HEAD /json/protocol` | 返回内嵌的完整 CDP protocol JSON（`cpp/protocol_json.h`，Microsoft Edge 159.0.4402.78 `/json/protocol` 快照，62 个 domain，含 commands/events/types，见下节） |
| `PUT /json/new?<url>`、`PUT /json/new?url=<url>`（只接受 `PUT`，其他方法返回 `405`；支持 `for_tab`） | 调 `Target.createTarget`（`for_tab` 时传 `forTab:true`，`--no-focus` 时注入 `background:true`），随后 `Target.getTargetInfo` 取浏览器规范化后的 target 描述；`?url=` 为兼容旧 API 的有意扩展（Edge 原生只按 `<url>` 解析查询串） |
| `GET /json/activate/<id>` | 调用 `Target.activateTarget`（`--no-focus` 下本地屏蔽，不转发） |
| `GET /json/close/<id>` | 调用 `Target.closeTarget`，失败返回 `404` |
| `GET /devtools/<path>?<query>` | 302 到 `devtools://devtools/bundled/<path>?<query>`（如 `/devtools/inspector.html?ws=...`）；上游能提供前端资源的常规模式仍透传 |

WebSocket 侧：

- `/devtools/browser/<uuid>`（必须与 `DevToolsActivePort` 中的 uuid 精确匹配；Edge 159 实测错误 uuid 返回 404）：与上游浏览器级 WS 透传；
- `/devtools/page/<targetId>`：上游没有这个现成端点，由守护进程调用 `Target.attachToTarget {flatten:true}` 建立 page session，消息仍是标准 CDP JSON-RPC；
- CDP 命令和事件本身不重新实现，能力取决于浏览器上游。

## `/json/protocol` 实现说明

在 `edge://inspect` 404 兜底模式下，C++ 版的 `/json/protocol` 直接返回 **内嵌的完整 CDP protocol JSON**：

- 来源：Microsoft Edge 159.0.4402.78 在 `--remote-debugging-port` 模式下的 `GET /json/protocol` 原文（2026-12-29 采集），保留 `version` 与全部 62 个 domain（含 Edge 专属的 `EdgeDOMMemory` / `EdgeDevToolsSnapshot` / `EdgeTesting`）；生成时压缩空白后按 16 KB 分块写入 `cpp/protocol_json.h`，随 exe 内置，离线可用，JSON 语义与浏览器返回完全一致（体积因紧凑序列化从 1,673,666 字节降到 720,853 字节）。
- 每个 domain 带完整的 `commands` / `events` / `types` / `parameters` / `returns`；`chrome-remote-interface` 的 `Protocol()` 等依赖完整协议定义的客户端可用。
- 这是协议快照（version 1.3，与 Chromium/Edge 的 CDP 协议版本号一致）；上游可见的新实验特性以上游 `Schema.getDomains` 为准，不在快照内。上游返回非 404 时仍原样透传浏览器的 `/json/protocol`。

### 与浏览器实测行为的有意差异（Edge 159 对照）

以下差异在 2026-12-29 用 headless Edge 159.0.4402.78 实测确认后保留，其余 `/json/*` 路由状态码、content-type、响应体关键字、5 个安全响应头均已对齐：

- `GET /`：Edge 返回 200 空 body；本守护进程返回带鉴权状态提示的 HTML 首页（并额外带 `X-CDP-Daemon-Auth` 头）。
- `/devtools/*`：常规 Edge 调试口直接 200 返回内置 DevTools 前端文件；本守护进程不内嵌整套前端资源，改为 302 到 `devtools://devtools/bundled/<path>?<query>`。
- `PUT /json/new?url=<url>`：Edge 159 不识别 `url=` 键（会把 `url=https%3A%2F%2F...` 当 URL 解析，最终开 `about:blank`）；本守护进程保留旧 API 的 `?url=` 兼容写法，同时支持原生 `?<url>` 与 `for_tab`。
- 未知路径 404 body：常规模式透传上游响应（Edge 为空 body），404 兜底模式下沿用上游 404 文本。
- Python / Node 参考实现仍是 `Schema.getDomains` 骨架，未同步该能力。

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
- 因此 `edge://inspect` 兜底、完整 `/json/protocol`、未来可能的 Firefox 翻译层等后续能力，**只需在 C++ 中实现**，不需要三端同步。当前 C++ 已补齐完整 `/json/protocol`（Edge 159 快照，62 domain）、`/json/new` 的 PUT-only/原生 URL/`for_tab`、`/json/*` 响应的 content-type 与安全响应头、`/devtools/*` 302 等；Python / Node 仍停在旧的 HTTP 404 兜底（`/json/protocol` 骨架、`/json/new` 兼容 GET）。