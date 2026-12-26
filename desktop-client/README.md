# Agent Bridge 隔离客户端（`desktop-client/`）

面向内网可信环境的 Electron 专用隔离客户端：严格锁定单个 `http://<IP>:<端口>`，零 DNS 查询、禁止访问其它网络目标、禁止拉起外部浏览器，提供顶部极简多标签栏与 Windows x64 绿色便携版打包。

## 目录结构

```text
desktop-client/
├── config.json              # 开发态默认占位符配置（打包态由 pack:win 生成到 .exe 同目录）
├── package.json             # 独立 Electron 依赖（无运行时第三方依赖）
├── src/
│   ├── main.js              # 主进程入口：加载配置、在 ready 前应用 L1 开关
│   ├── config.js            # config.json 路径解析与严格单 IP 目标校验
│   ├── switches.js          # L1 内核参数（零 DNS / WebRTC / 预取 / DoH / 后台联网关闭）
│   ├── networkLock.js       # L2 无监听死胡同代理、webRequest 白名单、URL/下载链校验与 UA 注入
│   ├── clipboardWatch.js    # 剪贴板自动识别 /agent-client/bootstrap?ticket=... 与手动粘贴兜底
│   ├── tabManager.js        # WebContentsView 多标签页生命周期、主/子帧导航守卫、WebRTC 封堵与持久化
│   ├── clientApp.js         # 顶栏壳层窗口、菜单清理、权限/下载链锁与 IPC
│   ├── packaging.js         # server.toml 读取与绿色版 config.json / 使用说明.txt 生成
│   └── shell/               # 40px 深色极简顶栏壳层（独立本地无网 Session）
├── scripts/
│   ├── package-win.mjs      # macOS/Linux/Windows 通用：交叉装配 Windows x64 绿色版
│   └── e2e-verify.mjs       # 真实 Agent Bridge + 真实 Electron 端到端与外联拦截验证
└── test/                    # Node 内置 node --test 单元测试与 E2E 驱动
```

## 安全边界（四层单点死锁）

1. **L1 内核参数**（`app.whenReady()` 前注入，`src/switches.js`）：
   - `host-resolver-rules`：`MAP * ~NOTFOUND`（仅追加 `EXCLUDE <目标IP>`，所有域名与其它 IP 字面量在 OS DNS 之前判死，零 DNS 查询；目标 IP 同样不产生 DNS 查询）；
   - `force-webrtc-ip-handling-policy=disable_non_proxied_udp` + 禁用 `WebRtcHideLocalIpsWithMdns`；
   - `dns-over-https-mode=off`，禁用 `DnsOverHttps`/`AsyncDns`/`UseDnsHttpsSvcb*` 等 DoH 与 SVCB 查询特性；
   - `disable-background-networking`、`disable-component-update`、`disable-component-extensions-with-background-pages`、`disable-domain-reliability`、`disable-sync`、`no-pings`、`disable-client-side-phishing-detection`、`disable-default-apps`、`disable-extensions`；
   - `dns-prefetch-disable`、`disable-preconnect`、`disable-quic` 及 `NetworkPrediction`/`Prerender2`/`SpeculationRulesPrefetch`/`CertificateTransparencyComponentUpdater`/`NetworkTimeServiceQuerying` 等特性关闭；
   - `unsafely-treat-insecure-origin-as-secure=<config.origin>`，保证纯 HTTP 内网 IP 下 `window.isSecureContext === true`（Orca `crypto.subtle` 与原生剪贴板可用）。
2. **L2 无监听固定代理 + `webRequest` 双锁**（`src/networkLock.js`）：
   - **不启动任何本地监听端口**：非目标请求经 Chromium `fixed_servers` 指向死胡同代理 `http://127.0.0.1:1`（本应用不监听该端口，连接立即被拒绝，fail-closed，不产生出站 socket 或 DNS 查询）；
   - 工作台分区（`persist:agent-bridge-workspace`）与默认分区均设 `fixed_servers` + `proxyBypassRules: '<-loopback>;<目标IP>:<端口>'`，叠加 `onBeforeRequest` 仅放行同源 `http:`/`ws:`、同源 `blob:` 及 `data:`/`about:blank`；
   - 顶栏壳层使用独立 `agent-bridge-shell` 分区，仅放行本地 `src/shell/` 文件，禁止一切网络请求。
3. **L3 导航、子帧、弹窗、权限、下载链与菜单锁**（`src/clientApp.js`、`src/tabManager.js`）：
   - 同时监听 `will-frame-navigate`、`will-navigate`、`will-redirect`，覆盖主帧与所有子帧，任何非白名单导航/重定向一律阻断并记录；
   - 同源 `window.open` 在当前窗口新开顶部标签页，非同源直接拒绝并计入拦截记录；全项目禁止 `shell.openExternal`；
   - 下载严格校验 `getURL()` 与完整 `getURLChain()`（含所有重定向）；任一读取失败、链为空或任一项不在白名单即取消下载（fail-closed）；
   - 新标签页在导航到目标前通过 CDP `Page.addScriptToEvaluateOnNewDocument` 在所有帧移除 `RTCPeerConnection` / `RTCDataChannel` / `getUserMedia` / `mediaDevices`（注入失败则 fail-closed 不加载目标页）；
   - 仅对允许源放行剪贴板读写权限，移除默认 Help 外链菜单。
4. **可信 UA**：
   - 从 Chromium 默认 UA 去掉 `Electron/...`，保留 `Chrome/...`，追加 `AgentBridgeClient/1.0`，覆盖 `session`、`WebContentsView` 与 `onBeforeSendHeaders`。

## 配置与启动

配置文件读取优先级：

1. 仅当**未打包运行且显式设置 `AGENT_BRIDGE_CLIENT_TEST_MODE=1`**（显式测试模式）时，可使用环境变量 `AGENT_BRIDGE_CLIENT_CONFIG` 覆盖路径；
2. 打包态：固定为可执行文件同目录 `config.json`（忽略所有环境变量覆盖）；
3. 开发态：固定为 `desktop-client/config.json`。

格式（仅允许 `http://<规范 IPv4 或规范 IPv6>:<端口>`，严格拒绝一切域名、`localhost`、`https://`、凭据、路径与查询参数，以及十进制/十六进制/八进制/简写 IPv4、未指定地址 `0.0.0.0`/`::`、广播/组播/保留地址与非规范 IPv6 写法）：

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
                   # 覆盖：无额外本地监听端口、除目标外无出站连接、子帧/导航/弹窗/下载/WebRTC 封堵、
                   # 配置绕过与生产环境变量测试入口屏蔽
npm start          # 启动隔离客户端
```

> 测试入口（`AGENT_BRIDGE_CLIENT_E2E_SCRIPT`、`AGENT_BRIDGE_CLIENT_USER_DATA`、`AGENT_BRIDGE_CLIENT_CONFIG`）仅在未打包且 `AGENT_BRIDGE_CLIENT_TEST_MODE=1` 时生效；打包运行时一律忽略。

### 启动与直达链接

- 启动时不自动打开 Agent Bridge 页面：显示本地「等待直达链接」引导页，不发起任何服务端请求；
  仅在普通浏览器打开 Agent Bridge「Agent 工作台 › Web 工作台」点击「复制隔离客户端链接」，
  或在顶栏「粘贴直达」/ `Ctrl+Alt+V` 提交链接后才会打开工作台标签页。
- 剪贴板每 500ms 轮询一次（同时监听窗口 `focus`）：兼容 Electron 45 的 Promise 剪贴板 API，
  复制链接后即使不切换窗口也能自动识别并打开；已消费票据按摘要去重。
- 仅恢复上次保存的 `/agent-bridge/workspace/live` 工作台标签页（退出时不覆盖 tabs.json），不恢复 Agent Bridge 后台页面；恢复前校验 SSO Cookie，失效时清空保存的标签并在顶栏提示「登录已失效，请重新复制隔离客户端链接」。
- 「粘贴直达」按钮/快捷键可再次点击收起面板；面板展开时按钮高亮并带 `aria-expanded`。
- 顶栏默认亮色模式，右侧月亮/太阳小按钮切换白天/黑夜模式（保存在 localStorage）；页面底色与 Electron 窗口初始背景同步为浅色。
  切换同时写入 Electron `nativeTheme.themeSource`，工作台页面选「外观：跟随系统」时会跟随切换（页面自身显式选浅色/深色时以页面设置为准）。
- Web 工作台页自带的白色顶栏在隔离客户端内隐藏并合并进标签栏：标签标题同步为「DSH/Pi/DSH Bots 工作台」等，刷新与关闭改用顶栏刷新按钮和标签关闭按钮；原页内顶栏的能力平面提示（`未注入能力平面` / `能力平面：xxx`）以紧凑徽标显示在顶栏右侧；远程浏览器内仍保留页内顶栏。
- 顶栏状态区只显示「已拦截 N」小胶囊；点击打开面板显示当前放行的 IP:端口（`http://host:port`）与最近 20 条拦截记录（含目标 IP:端口）。
- 顶栏右侧控件（能力平面徽标、粘贴直达、主题切换、已拦截计数）统一为同高同圆角样式；窗口标题为「智能中枢 Agent 客户端」。

### 快捷键

- `Ctrl+T` / `Cmd+T` / 顶栏 `+`：打开/收起独立浮层下拉菜单（不挤占下方工作台空间），纵向列出 DeepSeek Harness、Pi Agent、DSH Bots、Orca 四个名称；点击后新开对应个人 Web 工作台标签并由后台自动拉起运行时
- `Ctrl+W` / `Cmd+W`：关闭当前标签页（也支持鼠标中键关闭）
- `Ctrl+R` / `F5`：刷新当前标签页
- `Ctrl+Tab` / `Ctrl+Shift+Tab`：切换标签页
- `Ctrl+1..9`：跳转到指定序号标签页
- `Ctrl+Shift+L` 或 `Ctrl+Alt+V`（macOS `Cmd+Alt+V`）：展开顶栏「粘贴直达」面板（不劫持 `Ctrl+Shift+V`）

## 构建 Windows x64 绿色便携版

无需 Wine，在 macOS/Linux/Windows 上均可直接通过官方 Electron `win32-x64` 压缩包交叉装配绿色目录到 `desktop-client/release/AgentBridgeClient-win32-x64/`：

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
```

输出目录包含 `AgentBridgeClient.exe`、`config.json`、`使用说明.txt` 与 `resources/app/`，解压即用，不写注册表。
