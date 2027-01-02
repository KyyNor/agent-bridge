# Agent Bridge 隔离客户端（`desktop-client/`）

面向内网可信环境的 Electron 专用隔离客户端：严格锁定单个 `http://<IP>:<端口>`，零 DNS 查询、禁止访问其它网络目标、禁止拉起外部浏览器，提供顶部极简多标签栏与 Windows x64 绿色便携版打包。

## 目录结构

```text
desktop-client/
├── config.json              # 开发态默认占位符配置
├── package.json             # 独立 Electron 依赖（无运行时第三方依赖）
├── src/
│   ├── main.js              # 主进程入口：加载配置、在 ready 前应用 L1 开关
│   ├── config.js            # config.json 路径解析与严格单 IP 目标校验
│   ├── switches.js          # L1 内核参数（零 DNS / WebRTC / 预取 / DoH / 后台联网关闭）
│   ├── networkLock.js       # L2 无监听死胡同代理、webRequest 白名单、URL/下载链校验与 UA 注入
│   ├── clipboardWatch.js    # 剪贴板自动识别 /agent-client/bootstrap?ticket=... 与手动粘贴兜底
│   ├── tabManager.js        # WebContentsView 多标签页生命周期、主/子帧导航守卫、WebRTC 封堵与持久化
│   ├── clientApp.js         # 顶栏壳层窗口、菜单清理、权限/下载链锁与 IPC
│   ├── assets/              # 主题应用图标（sol-06 三向折片 light/dark PNG，512/256 RGBA）
│   └── shell/               # 40px 深色极简顶栏壳层（独立本地无网 Session）
├── scripts/
│   ├── package-win.mjs      # macOS/Linux/Windows 通用：构建 Windows x64 单文件 EXE
│   └── e2e-verify.mjs       # 真实 Agent Bridge + 真实 Electron 端到端与外联拦截验证
└── test/                    # Node 内置 node --test 单元测试与 E2E 驱动
```

## 安全边界（分层单点死锁）

1. **L1 已验证内核开关**（`app.whenReady()` 前注入，`src/switches.js`）：
   - 经核对 Electron 45.8.2 / Chromium 156 Windows 发行 exe 二进制，仅保留实际嵌入并生效的开关：`host-resolver-rules`（`MAP * ~NOTFOUND`，仅追加 `EXCLUDE <目标IP>`；所有域名与其它 IP 字面量在 OS DNS/DoH 之前判死，零 DNS 查询）、`disable-quic` 与 `unsafely-treat-insecure-origin-as-secure=<config.origin>`；
   - 运行时校验开关已写入当前进程，未生效即 fail-closed 退出；`localhost` 运行时自检必须返回 `ERR_NAME_NOT_RESOLVED`；
   - 其它在 Electron 45.8.2 二进制中不存在/未生效的 Chrome 专属开关（`disable-background-networking`、`disable-component-update`、`force-webrtc-ip-handling-policy`、`dns-over-https-mode`、`dns-prefetch-disable`、`disable-preconnect` 等）已移除，不再依赖，改由下述运行时原生策略承担。
2. **L2 无监听死胡同代理 + `webRequest` 双锁**（`src/networkLock.js`）：
   - **不启动任何本地监听端口**：非目标请求经 Chromium `fixed_servers` 指向 `http://0.0.0.0:0`（端口 0 不可连接，不依赖某个本机端口空闲），代理旁路规则仅含 `<-loopback>` 与精确 `目标IP:端口`（绝不放宽到整个 IP 或所有端口）；
   - 启动时经 `session.resolveProxy` 自检：精确目标（HTTP/WS）必须 `DIRECT`，同 IP 其它端口、其它地址与域名必须为 `PROXY 0.0.0.0:0` 且无 `DIRECT` 回退，否则 fail-closed 退出；
   - 叠加 `webRequest.onBeforeRequest` 白名单（仅放行同源 `http:`/`ws:`、同源 `blob:` 及 `data:`/`about:blank`）与 `AgentBridgeClient/1.0` UA（移除 `Electron/`）；确认无已加载扩展并关闭拼写检查；
   - 顶栏壳层使用独立 `agent-bridge-shell` 分区，仅放行本地 `src/shell/` 文件，禁止一切网络请求。
3. **L3 导航、子帧、弹窗、权限、下载链与 WebRTC 锁**（`src/clientApp.js`、`src/tabManager.js`）：
   - 同时监听 `will-frame-navigate`、`will-navigate`、`will-redirect`，覆盖主帧与所有子帧，任何非白名单导航/重定向一律阻断并记录；守卫未生效时任何非 `about:blank` 导航直接 fail-closed；
   - 同源 `window.open` 在当前窗口新开顶部标签页（新标签同样先装守卫再加载），非同源直接拒绝并计入拦截记录；全项目禁止 `shell.openExternal`；
   - 下载严格校验 `getURL()` 与完整 `getURLChain()`（含所有重定向）；任一读取失败、链为空或任一项不在白名单即取消下载（fail-closed）；
   - WebRTC 双重封堵：每个 `WebContents` 调用原生 `setWebRTCIPHandlingPolicy('disable_non_proxied_udp')` 并读取校验，同时通过 CDP `Page.addScriptToEvaluateOnNewDocument` + `Target.setAutoAttach(waitForDebuggerOnStart)` 在主帧、子帧、OOPIF、worker 等全部 target 脚本执行前移除 `RTCPeerConnection`/`RTCDataChannel`/`getUserMedia`/`mediaDevices`；注入失败、脚本校验失败或 debugger 被 detach 均立即关闭标签（fail-closed）；
   - 仅对允许源放行剪贴板读写权限，移除默认 Help 外链菜单；全局 `web-contents-created` 默认禁止新窗口并施加 WebRTC 策略。
4. **测试构建与生产构建分离**：
   - 生产入口 `src/main.js` 与生产包不包含、不读取任何 E2E 测试脚本/配置/userData/netlog 环境变量；测试专用入口在 `test/e2e-main.js`（不进入打包目录）；
   - `scripts/package-win.mjs` 打包后执行 `scripts/package-verify.mjs` 校验：包内源码与当前 `src/` 逐字节一致、无 `test/`/`scripts/` 或测试环境变量、Windows exe 内含关键开关字符串。

## 配置与启动

配置文件读取优先级固定为：

1. 便携 EXE 优先读取 `%APPDATA%\agent-bridge-desktop-client\config.json`，该文件缺失时使用构建时内置的地址。修改后重启客户端。旧 ZIP 使用者可将原有 `config.json` 复制到上述用户数据目录。
2. 开发态读取 `desktop-client/config.json`。

生产与开发都忽略任何环境变量覆盖（测试专用 `test/e2e-main.js` 才读取 `AGENT_BRIDGE_CLIENT_CONFIG` 等测试变量）。

格式（仅允许 `http://<规范 IPv4 或规范 IPv6>:<端口>`，严格按 CIDR 校验：拒绝一切域名、`localhost`、`https://`、凭据、路径与查询参数，十进制/十六进制/八进制/简写 IPv4、未指定 `0.0.0.0`/`::`、广播/组播/保留/文档/丢弃专用地址（如 `100::/64`、`3fff::/20`、`2001:db8::/32`、`0.0.0.0/8`、`100.64.0.0/10`、`198.18.0.0/15`）以及非规范 IPv6 写法；保留 RFC1918 私有地址、回环 `127.0.0.1`/`::1` 与正常全局单播）：

```json
{
  "serverUrl": "http://192.168.0.118:8765"
}
```

配置缺失、格式错误或仍为占位符时，客户端正常打开并展示中文配置指引页，同时保持全拒网状态。

### 本地开发与测试

```bash
cd desktop-client
npm ci
npm test           # 单元测试（node --test）
npm run e2e        # 真实 Agent Bridge + 真实 Electron 端到端与拦截验证
                   # 覆盖：全程 lsof 跟踪全部 Electron 进程 TCP/UDP 套接字（无额外监听/无非目标出站）、
                   # netlog 零 DNS 事务与仅目标解析、子帧/导航/重定向/弹窗/下载/WebRTC/Worker/独立 target 封堵、
                   # debugger detach fail-closed、127.0.0.1 同 IP 其它端口阻断、配置绕过与生产环境变量隔离
npm start          # 启动隔离客户端
```

> 测试入口（`AGENT_BRIDGE_CLIENT_E2E_*`、`AGENT_BRIDGE_CLIENT_CONFIG`、`AGENT_BRIDGE_CLIENT_USER_DATA`）仅由 `test/e2e-main.js` 读取；生产入口 `src/main.js` 与生产包不包含这些通道。

### 启动与直达链接

- 启动时不自动打开 Agent Bridge 页面：显示本地「等待直达链接」引导页，不发起任何服务端请求；
  仅在普通浏览器打开 Agent Bridge「Agent 工作台 › Web 工作台」点击「复制隔离客户端链接」，
  或在顶栏「粘贴直达」/ `Ctrl+Alt+V` 提交链接后才会打开工作台标签页。
- 剪贴板每 500ms 轮询一次（同时监听窗口 `focus`）：兼容 Electron 45 的 Promise 剪贴板 API，
  复制链接后即使不切换窗口也能自动识别并打开；已消费票据按摘要去重。
- 仅恢复上次保存的 `/agent-bridge/workspace/live` 工作台标签页。恢复前通过 `/api/v1/access/me` 确认登录状态。服务端确认登录失效时清空保存的标签并提示重新复制隔离客户端链接。服务暂时不可用时保留标签，供下次启动恢复。
- 「粘贴直达」按钮/快捷键可再次点击收起面板；面板展开时按钮高亮并带 `aria-expanded`。
- 顶栏默认亮色模式，右侧月亮/太阳小按钮切换白天/黑夜模式（保存在 localStorage）；页面底色与 Electron 窗口初始背景同步为浅色。
  切换同时写入 Electron `nativeTheme.themeSource`，并切换应用图标（亮色 `src/assets/icon-light.png` / 暗色 `src/assets/icon-dark.png`：Windows/Linux 用 `shellWindow.setIcon`，macOS 用 `app.dock.setIcon`），工作台页面选「外观：跟随系统」时会跟随切换（页面自身显式选浅色/深色时以页面设置为准）。
- Web 工作台页自带的白色顶栏在隔离客户端内隐藏并合并进标签栏：标签标题同步为「DSH/Pi/DSH Bots 工作台」等，刷新与关闭改用顶栏刷新按钮和标签关闭按钮；原页内顶栏的能力平面提示（`未注入能力平面` / `能力平面：xxx`）以紧凑徽标显示在顶栏右侧。
- Kettu 使用两个独立持久分区 `persist:agent-bridge-kettu-personal` 与 `persist:agent-bridge-kettu-shared`（均安装完整四层网络锁、权限/下载处理与 WebRTC 守卫），以顶层 `WebContentsView` 直接加载 `/agent-workspace-kettu/` 或 `/agent-workspace-kettu-shared/`，不套 iframe。分区内所有发往 `config.origin` 的 HTTP/WebSocket 请求自动注入 `X-AgentBridge-Workspace-Route: kettu:<scope>`；默认工作台分区绝不发送该头并会剥离同名头。客户端识别 bootstrap 303 落地、顶栏 `+`、`window.open` 与恢复 `tabs.json` 中的 Kettu live URL，统一迁移到对应分区顶层：先同步 SSO 并处理换号清理，再调用 `POST /api/v1/agent-workspace/authorize` 绑定范围与 `profile` 启动/复用 runtime，最后加载前缀引导入口。同步前清理目标分区旧 Cookie，只复制 `agent_bridge_sso`（绝不复制管理员 Cookie）；换号时清空 `indexdb`/`localstorage`/`serviceworkers`/`cachestorage`、调用 `clearCache()` 与清理旧 Cookie，绑定记录持久化成功后才加载内页；默认分区 SSO Cookie 变化时同步阻断两分区请求并关闭旧标签，立即发起清除 Cookie 后再核验身份。续签同一账号可保留配对。换号、登出或核验失败会清空两区的存储和缓存。Kettu 标签在 `tabs.json` 仍持久化逻辑 `/agent-bridge/workspace/live?agent=kettu&scope=...&mode=web` URL 以支持重启恢复；Ctrl+R/F5 刷新前先校验平台会话与 `/api/v1/agent-workspace/kettu/refresh-access`，401 禁止重载并提示重新登录，409 重跑完整授权 + SSO 同步 + 引导入口流程，绝不在 reenter 分支直接 `reload()`。日志脱敏同时覆盖 `ticket=`、`kettu.sh/pair#` 与 `/pair#`。路由头只做确定性分流，不授予权限。
- Orca 已配对标签使用顶栏刷新、Ctrl+R 或 F5 时，客户端先通过 `/api/v1/access/me` 校验登录，再向服务端检查当前 Orca 工作台的归属、映射与能力平面权限，随后核对同范围文档和持久设备记录。满足条件时只刷新当前内页。工作台访问被拒时提示重新进入，登录失效、实例已停止或配对未完成时沿用原工作台入口。
- 顶栏状态区只显示「已拦截 N」小胶囊；点击打开面板显示当前放行的 IP:端口（`http://host:port`）与最近 20 条拦截记录（含目标 IP:端口）。
- 顶栏右侧控件（能力平面徽标、粘贴直达、主题切换、已拦截计数）统一为同高同圆角样式；窗口标题为「智能中枢 Agent 客户端」。

### 快捷键

- `Ctrl+T` / `Cmd+T` / 顶栏 `+`：打开/收起独立浮层下拉菜单（不挤占下方工作台空间），纵向列出 DeepSeek Harness、Pi Agent、DSH Bots、Orca、Kettu 五个名称；点击后新开对应个人 Web 工作台标签并由后台自动拉起运行时
- `Ctrl+W` / `Cmd+W`：关闭当前标签页（也支持鼠标中键关闭）
- `Ctrl+R` / `F5`：刷新当前标签页
- `Ctrl+Tab` / `Ctrl+Shift+Tab`：切换标签页
- `Ctrl+1..9`：跳转到指定序号标签页
- `Ctrl+Shift+L` 或 `Ctrl+Alt+V`（macOS `Cmd+Alt+V`）：展开顶栏「粘贴直达」面板（不劫持 `Ctrl+Shift+V`）

### Windows Agent 完成提醒

客户端运行时，个人 DSH、Pi Web 及合并后的 DSH Bots 普通对话按成功、失败、取消发送系统通知。窗口在前台且显示同一会话时，直接在会话中更新结果。比如在 Pi 提交工作后切到其他标签页，结算时可以点击通知回原会话查看回复。成功通知最多显示 160 个字符的纯文本回复预览；没有可显示正文、失败或取消时显示状态。预览排除隐藏内容与链接目标，保留完整字素簇。折叠区仅预览首个直接摘要，弹窗和未识别的 HTML 组件整体省略。客户端检测到切号、登录失效或工作台授权撤销后关闭受影响的通知。Windows 可能继续保留已经进入通知中心的内容。点击时用当前登录重新核验权限，原会话标签仍打开时优先复用，找不到时才新开。首次连接从当前进度开始，短暂网络中断可恢复 Bridge 已收到的记录。查询和点击各发一次同源 WebSocket 请求，工作台分区自动带入 SSO Cookie，页面的 HTTP 长连接占满时仍可查询。

便携包沿用 Electron 的 Windows 通知身份登记和现有退出行为。横幅和通知中心由 Windows 决定。会话来源断开且错过结算时，原会话仍通过 Agent 自己的历史恢复。小组工作台、独立 Bots 工单、网页终端和 Orca 暂无完成通知。

## 构建 Windows x64 绿色便携版

在 macOS、Linux 或 Windows 上使用 npm 构建。打包器将官方 Electron Windows x64 运行时封装进 NSIS 便携 EXE，交叉构建无需 Wine。

```bash
cd desktop-client

# 默认写入占位符 config.json
npm run pack:win

# 指定目标服务器 IP:端口
npm run pack:win -- --server-url http://192.168.0.118:8765

# 或环境变量
AGENT_BRIDGE_SERVER_URL=http://192.168.0.118:8765 npm run pack:win

# 从 ../config/server.toml 读取（mode = "https" 或 host 为 0.0.0.0 / :: 等通配地址时自动回落占位符并告警）
npm run pack:win -- --from-server-toml
npm run pack:win -- --from-server-toml /path/to/server.toml

# 输出到独立目录，避免覆盖旧发布包
npm run pack:win -- --output-dir release-fixed --from-server-toml
```

默认只输出 `release/AgentBridgeClient-win32-x64.exe`。同名文件已存在时构建会退出，请为新构建指定独立的 `--output-dir`。
便携启动器和内置 Electron EXE 的 PE 图标均由同一亮色应用图标生成，打包会核验两层的图标资源。客户端窗口图标随主题切换。

下载后双击 EXE 即可启动。启动器在 Windows 临时目录内解包运行时，并在客户端正常退出后清理。用户配置、登录态和标签记录保存在系统用户目录。EXE 内置了合法地址时，可直接在客户端等待直达链接。使用默认占位符构建时，按客户端界面显示的路径创建 `config.json`，填写地址后重启。

要启用工作台下载，将生成的 EXE 原样放到 `<AGENT_BRIDGE_ROOT>/downloads/AgentBridgeClient-win32-x64.exe`。下载需要平台登录。启用新版本下载前请先准备对应 EXE。


### Kettu 隔离回归

仓库根目录准备好 .venv 及客户端依赖后，在 desktop-client 目录运行
`./node_modules/.bin/electron scripts/kettu-contract.cjs`。
脚本使用临时用户目录与回环测试服务，检查 303 跳转、Profile 授权、二进制公钥复连、
沙箱和 WebSocket 的分区路由头，以及换号时的标签销毁与 Cookie 清理。
沙箱保持 `allow-scripts`。仅同源 `/frame/<43位base64url令牌>/` 下无 Cookie 且 Origin 为 null 或缺失的
请求由主进程补入本分区 SSO。模拟代理严格校验登录态和分区，测试要求样式、脚本、
图片与 JSON 均返回 200，并验证样式生效、脚本执行、图片解码与数据读取。
