# 浏览器兼容性与协议边界

本文说明 `edge-cdp-daemon` 对 **Chrome / Edge / Firefox** 的实际兼容范围、哪些请求走透传、哪些请求由本地兜底合成，以及 `/json/protocol` 和 Firefox 的已知边界。

## 结论速览

| 浏览器 / 调试通道 | 上游 HTTP 调试接口 | 守护进程行为 | 兼容结论 |
| --- | --- | --- | --- |
| Chrome，`--remote-debugging-port` | 正常提供（200） | HTTP 原样透传；WS 透传 | **兼容**（浏览器不提供的能力除外） |
| Edge，`--remote-debugging-port` | 正常提供（200） | HTTP 原样透传；WS 透传 | **兼容**（浏览器不提供的能力除外） |
| Edge，`edge://inspect` → Allow remote debugging | 所有 HTTP 请求均返回 `404`，仅暴露浏览器级 WS | HTTP 优先转发上游，404 时用浏览器级 CDP 在本地合成；browser WS 透传；page WS 由 `Target.attachToTarget` 建立 session | **部分兼容**：`connectOverCDP` / Puppeteer 等可用；`/json/protocol` 只是骨架，依赖完整协议定义的客户端不兼容 |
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
| `GET /json/version`、`HEAD /json/version` | 调用 `Browser.getVersion`，映射 `Browser` / `Protocol-Version` / `User-Agent` / `V8-Version` / `WebKit-Version` 与 `webSocketDebuggerUrl` |
| `GET /json/list`、`GET /json` | 调用 `Target.getTargets`，过滤 `tab` / `browser`，为每个 target 生成 `devtoolsFrontendUrl` 与 `ws://<Host>/devtools/page/<id>` |
| `GET /json/protocol`、`HEAD /json/protocol` | 返回 `version` + `Schema.getDomains` 的 domains 骨架（**非完整协议定义**，见下节） |
| `PUT /json/new?url=...`（兼容 `GET`） | 调用 `Target.createTarget`（`--no-focus` 时注入 `background:true`） |
| `GET /json/activate/<id>` | 调用 `Target.activateTarget`（`--no-focus` 下本地屏蔽，不转发） |
| `GET /json/close/<id>` | 调用 `Target.closeTarget`，失败返回 `404` |

WebSocket 侧：

- `/devtools/browser/<uuid>`：与上游浏览器级 WS 透传；
- `/devtools/page/<targetId>`：上游没有这个现成端点，由守护进程调用 `Target.attachToTarget {flatten:true}` 建立 page session，消息仍是标准 CDP JSON-RPC；
- CDP 命令和事件本身不重新实现，能力取决于浏览器上游。

## `/json/protocol` 已知限制

在 `edge://inspect` 404 兜底模式下，`/json/protocol` 目前只返回：

```json
{
  "version": { "major": "1", "minor": "3" },
  "domains": [
    { "domain": "Page", "version": "1.3", "description": "", "experimental": false, "deprecated": false }
  ]
}
```

`domains` 的每一项只来自 `Schema.getDomains`，**没有 `commands`、`events`、`types`、`parameters`、`returns`**。因此：

- Playwright `connectOverCDP`、Puppeteer `connectOverCDP` 只依赖 `/json/version` + 浏览器级 WS，不受影响；
- `chrome-remote-interface` 的 `Protocol()`、依赖完整协议 JSON 做代码生成/类型检查/DevTools 元数据的客户端会失败或不完整；
- 若要让该接口真正等同于 Chrome 的 `/json/protocol`，需要在守护进程内内置一份与目标浏览器版本匹配的完整 CDP protocol JSON（browser protocol + JS protocol），并让 `/json/protocol` 返回它；目前**未实现**。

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
- 因此 `edge://inspect` 兜底、完整 `/json/protocol`、未来可能的 Firefox 翻译层等后续能力，**只需在 C++ 中实现**，不需要三端同步。当前三端都实现了同一套 HTTP 404 兜底（含同样的 `/json/protocol` 骨架限制）。