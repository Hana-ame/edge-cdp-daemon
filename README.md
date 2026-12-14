# edge-cdp-daemon

复用**一条**已授权的 Edge / Chrome 调试 WebSocket，并通过本地 HTTP 暴露命令接口的常驻守护进程。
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

首次启动会建立 WebSocket，**此时浏览器弹一次确认，点允许**。之后进程活着就一直用这条连接。

```bash
curl "http://127.0.0.1:9411/status"
curl "http://127.0.0.1:9411/open?url=https://example.com&shot=a.png"
curl --get --data-urlencode "expr=document.title" "http://127.0.0.1:9411/js"
curl "http://127.0.0.1:9411/shot?path=b.png"
curl "http://127.0.0.1:9411/cookies"
curl "http://127.0.0.1:9411/quit"
```

## 接口

| 路径 | 说明 |
| --- | --- |
| `GET /status` | 连接状态 + 当前标签 targetId + 所有页面（不阻塞） |
| `GET /targets` | 列出所有 page target（id / title / url） |
| `GET /use?target=<id>` | 切换后续命令作用的标签页 |
| `GET /open?url=<url>&shot=<file>` | 新开标签 → 导航 → 等加载完成（可选截图） |
| `GET /nav?url=<url>&shot=<file>` | 当前标签导航（可选截图） |
| `GET /js?expr=<code>` | 在当前标签执行 JS，`returnByValue` + `awaitPromise` |
| `GET /shot?path=<file>` | 当前标签截图（PNG） |
| `GET /cookies` | 浏览器级 cookie 统计（总数 / 域名数 / Top 20 域名） |
| `GET /quit` | 退出守护进程 |

除 `/status` 外，其余接口在连接未就绪时最多等待 `?wait=<秒>`（默认 240）让浏览器完成确认，超时返回 503。

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CDP_DAEMON_PORT` | `9411`（Python） / `9412`（Node） | 本地 HTTP 端口 |
| `CDP_DEVTOOLS_PORT_FILE` | Edge 稳定版默认目录 | `DevToolsActivePort` 路径 |
| `CDP_CONNECT_TIMEOUT` | `600` 秒 / `600000` 毫秒 | 等待人工确认的握手超时 |

## 协议细节（踩过的坑）

- **不用 HTTP 发现端点**：该模式下 `/json/version`、`/json/list` 全部返回 `404`，只能读 `DevToolsActivePort` 拼 `ws://127.0.0.1:<port><path>`。
- **握手不能带 `Origin` 头**：带上会被直接 `403 Rejected an incoming WebSocket connection… use --remote-allow-origins`；不带才返回 `101`。
- **握手可能耗时十几秒**：浏览器正在等人点确认。
- **帧格式**：客户端 → 服务端必须 mask；文本帧 opcode `0x1`；长度 `<126`、`<65536`（`126` + 2 字节）、更大（`127` + 8 字节）；分片帧按 `fin` 位拼接；ping/pong 直接忽略。
- **命令带 sessionId**：`Target.attachToTarget {flatten:true}` 拿到 `sessionId` 后，`Page.*` / `Runtime.*` 都要带上它，否则命令打到浏览器级上下文里无效。
- **本地代理会劫持连接**：机器上若设了 `http_proxy`，连 `127.0.0.1` 也会被转发（表现为 `ConnectionRefused 10061` 或握手超时）。脚本启动时清空 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`（含小写）。
- **`localhost` 可能解析到 `::1`**：浏览器只监听 `127.0.0.1`，连接拒绝。统一用 `127.0.0.1`。
- **`/js` 特殊字符**：查询串里的 `+`、`&`、`#`、空格要 URL 编码，否则表达式被截断。用 `curl --get --data-urlencode "expr=..."` 最稳。

## 测试

`tests/mock_cdp.py` 是一个最小的假 CDP 服务（握手 + 响应常用 method），用于在不触发浏览器确认弹窗的情况下验证两个实现：

```bash
mkdir -p tests/tmp
printf '9987\n/devtools/browser/mock-uuid\n' > tests/tmp/DevToolsActivePort

python tests/mock_cdp.py 9987 &
CDP_DEVTOOLS_PORT_FILE=tests/tmp/DevToolsActivePort CDP_DAEMON_PORT=9481 python python/cdp_daemon.py &
CDP_DEVTOOLS_PORT_FILE=tests/tmp/DevToolsActivePort CDP_DAEMON_PORT=9482 node node/cdp-daemon.mjs &

curl "http://127.0.0.1:9481/status"; curl "http://127.0.0.1:9482/status"
```

## 安全

这个进程能读取该浏览器 profile 的全部 cookie、以已登录身份操作页面。因此：

- 只监听 `127.0.0.1`，不要改成 `0.0.0.0`，不要做端口转发。
- 不用的时侯 `GET /quit` 掉；浏览器关掉后连接即失效。
- 浏览器重启、或这个进程被杀，重连会再触发**一次**确认 —— 这是浏览器的设计，绕不过。

## License

MIT
