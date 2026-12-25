# Agent Bridge

Agent Bridge 是面向内部可信环境的 Agent 能力与知识管理平台。它把 MCP、OpenAPI、内置知识能力、Coding Agent、工作流、脚本和记忆统一到一个 FastAPI 服务，并提供 Vue 3 管理后台。

## 主要能力

- 注册 MCP 与 OpenAPI 服务，同步工具定义并统一检索、执行和审计。
- 通过 Profile 管理来源级与资源级访问策略，并按 MCP 服务整体将常用工具提升为 pinned tools（该服务全部 active 工具生成 `pin_*` 顶层工具）。
- 管理文档知识库、CodeGraph 代码知识和 claude-mem 记忆。
- 支持 Codex、OpenCode、Pi、DSH 四种 Coding Agent 后端。
- Coding Agent 可按后端配置思考力度（`server.toml` `[agents.<slug>]` 的 `effort`，或「系统设置 →
  模型与接入 → Coding Agent 运行配置」编辑）：Codex 支持
  minimal~xhigh、Pi 支持 off~xhigh，OpenCode 透传 provider 相关的 variant 名。留空使用各 CLI 默认值；
  DSH 后端不支持配置思考力度（其托管供应商路由不暴露 reasoning effort，配置会被拒绝）。
- DSH 可作为 Coding Agent 后端执行后台任务：每次 run 以目标 Linux 用户身份启动独立的
  `dsh --profile acp` 进程，通过标准 Agent Client Protocol（JSON-RPC over stdio）完成一次
  任务并随 stdin EOF 优雅退出；模型接入（Base URL/模型/API Key）复用 DSH Web Runtime 的
  组级配置与用户级配置目录，后台 run 不依赖 Web Runtime 是否启动；`.mcp.json` 转换为 ACP
  的 MCP 声明，Profile 能力平面照常经 MetaMCP 网关生效，MCP 工具调用照常进入「调用日志」。
- OpenCode 由 Agent Bridge 按 run 启动并回收本机 server，通过 HTTP API 执行会话；当前使用
  `prompt_async` + `/event` SSE 实时接收文本、阶段和工具事件，OpenCode V1 事件映射与 server
  生命周期分开，便于未来替换 V2 client；运行时间轴会合并工具调用/结果和文本增量，同时保留
  原始事件用于诊断。
- 通过结构化 DAG 编排 Agent、脚本、任务领取和 Markdown/HTML 产物。
- 托管用户级「Agent 工作台」：支持 **DeepSeek Harness**、**Pi Agent**、
  **DSH Bots**（`@kadaliao/dsh-bots`）与 **Orca**（桌面 AppImage 的 `serve` / Web
  模式）四种 Coding Agent 的交互式工作台进程，
  按业务用户隔离、动态监听 `127.0.0.1` 端口、以所属小组映射的 Linux 用户身份
  运行、长期空闲自动回收；公共 Base URL/模型与组级默认模型、API Key 在每次
  启动时注入对应后端的原生配置。
- 「Agent 工作台」页面按需在新标签页打开站内伪全屏工作台，由后端反代到当前
  登录用户自己的 runtime（HTTP/WebSocket/SSE，服务端完成首次鉴权，浏览器不接触
  动态端口与凭据），进入前可选择 Coding Agent、工作空间范围（个人/小组）与能力
  平面（也可以不选），所选 Profile 以短期 capability 注入 MCP。
- 工作流产物的标题、摘要、路径和正文使用 jieba 预分词与 SQLite FTS5 检索；长度至少 3 的 ASCII 标识符支持前缀匹配，结构化权限与版本过滤仍由 SQLite 普通条件处理。
- `artifacts_search` 使用 DiskCache 缓存检索结果，默认保留 8 小时；缓存时长可在「系统设置 › 知识与检索 › 产物检索缓存」修改，保存后立即按新配置生效。当前版本不主动因新产物写入而清理缓存。
- 「平台概览」使用 DiskCache 缓存聚合结果，默认保留 4 小时；缓存按用户、所属小组、可见资源范围和日期区间隔离，页面上的“刷新”会强制重建当前缓存。
- 管理服务端 Python 脚本、Skill、同步调度和插件更新。
- 在 `/agent-bridge/` 提供管理后台，在 `/api/v1/` 提供第一方 HTTP API，在 `/mcp` 提供 MetaMCP 入口。

在「能力服务」编辑 MCP 服务时，已保存的请求 Header 只显示名称。值留空会保留原值，填写新值可替换，也可添加或删除整项。工具同步失败会在该服务行显示错误，包含可获取的上游 HTTP 状态码，修正配置后可重试。

「系统设置 › 能力网关 › 顶层 MCP 工具」可查看所有可配置的 `/mcp` 顶层工具（`search` 和 `execute` 两个固定入口除外），并临时关闭其中任意工具。关闭会立即使该工具不再出现在 MCP tools/list 和能力目录中，且通过通用 `execute` 调用其对应内置能力同样会被拒绝；重新启用即可恢复。

MCP `execute` 的标准参数仍是 `{"service":"服务标识","tool_name":"工具名","params":{"业务字段":"值"}}`。
兼容模型把业务字段平铺到顶层：网关在 SDK 解析前收纳这些字段，与 `params` 无冲突合并；同名同值去重，同名不同值拒绝执行。`service`、`tool_name`、`params` 是保留字段，同名业务参数必须放在 `params` 内。归一化后按目标工具 Schema 校验，不转换类型；把 `params` 错写成 `path` 等对象包装时只提示重试，不猜测执行。错误响应不会回显业务参数值。

工具不再维护「概览 / 检索 / 明细 / 操作」等工具类型分类，`/tools` 工具目录页已移除。工具可执行只取决于服务已启用、工具状态为 `active`，以及资源范围与 Profile 来源授权；Profile 的置顶（pin）以 MCP 服务为单位配置，pin 一个服务即暴露该服务全部 active 工具，自动 pin 按服务最近 30 天的 `metamcp_execute` 成功调用量选服务。


## 环境要求

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- Node.js 与 npm（构建管理后台时需要）
- CodeGraph CLI（启用代码图索引、查询和 Explore 时必须安装）

安装后端与前端依赖：

```bash
uv sync
cd frontend/capabilities
npm ci
```

## 启动

```bash
uv run agent-bridge server start
uv run agent-bridge server init
uv run agent-bridge server status
```

然后访问（默认 `http` 模式；切换为 `https` 模式后对应改为 `https://`）：

- 管理后台：<http://127.0.0.1:8765/agent-bridge/>
- 健康检查：<http://127.0.0.1:8765/health>
- MetaMCP：<http://127.0.0.1:8765/mcp>

停止服务：

```bash
uv run agent-bridge server stop
```

`server status` 按 PID 进程是否存活报告“运行中”，“健康”单独反映 `/health` 是否可达。`server start` 遇到进程仍存活但健康检查未通过时会拒绝重复启动，需先执行 `server stop`。`server stop` 发送 SIGTERM 后等待进程真正退出（uvicorn 连接排空上限 10 秒 + 服务收尾上限 60 秒 + 余量），超时升级为 SIGKILL，确认退出后才删除 PID 文件。

短命令 `agb` 与 `agent-bridge` 等价。当前 CLI 根命令只有 `server`、`profile`、`memory`；知识库、工作流、Agent 与系统设置通过管理后台或 HTTP API 管理。

### HTTP / HTTPS 监听模式

服务一次只启动一个 uvicorn 监听端口，由 `config/server.toml` 顶层 `mode` 切换监听模式（默认 `http`，旧配置无需修改）：

```toml
host = "127.0.0.1"
port = 8765
admins = ["root"]
mode = "https"                                                    # "http"（默认）或 "https"
ssl_certfile = "/etc/agent-bridge/tls/fullchain.pem"              # https 模式必填（需含信任锚）
ssl_keyfile = "/etc/agent-bridge/tls/privkey.pem"                 # https 模式必填（建议 0600）
```

- **http 模式**（默认）：纯 HTTP，保持既有行为，也适用于放在 HTTPS 反向代理之后的部署。
- **https 模式**：同一个端口直接由 uvicorn 以 TLS 提供 HTTPS（`--ssl-certfile` / `--ssl-keyfile`）。两种模式互斥，不做 HTTP + HTTPS 双端口，也不做自动跳转。`ssl_certfile` / `ssl_keyfile` 的相对路径按 `server.toml` 所在目录解析。
- **证书要求**：PEM 格式证书（自签叶子证书本身，或服务器证书 + 中间证书 + **根 CA** 的完整信任链）与 PEM 私钥；`ssl_certfile` 必须包含信任锚（自签叶子证书本身或根 CA），仅有叶子 + 中间证书且根 CA 不在系统信任库时客户端仍会校验失败。私钥建议仅服务账号可读（`chmod 600`），证书文件与父目录需对 Agent Bridge 服务可读/可遍历；建议放在 `/etc/agent-bridge/tls/` 等所有映射 Linux 用户可遍历的目录，父目录至少具备执行权限 `x`（例如目录 `0755`、证书 `0644`、私钥 `0600`；受管子进程实际读取 Agent Bridge 生成的受管合并 CA 包，见下条）。合并包只提取证书中的 PEM `CERTIFICATE` 块，不会把同文件中的私钥或注释复制给子进程。用户本机浏览器必须信任该证书：内部 CA 需装入用户系统信任库；自签证书不被信任时 Selkies WebSocket、剪贴板等功能仍会失败。远程浏览器容器内的 Chromium 在 https 模式下会自动按 `ssl_certfile` 叶子证书公钥的 SPKI SHA-256 指纹放行本服务器证书（仅此一张证书，不安装 CA），见下方「远程浏览器」。HTTPS 部署（直连或反代）建议同时设置 `[identity] cookie_secure = true`。
- **启动前校验**：https 模式缺少 `ssl_certfile` / `ssl_keyfile`、文件不存在或不可读、PEM 格式非法或证书与私钥不匹配、`mode` 取值非法时，`server start` 会在拉起子进程前明确报错，不会静默回退到 http；http 模式不要求证书字段。
- **内置自访问**：`server start` / `server status` 的健康探测、CLI（`server init`、Hook）、脚本运行环境 `AGENT_BRIDGE_API_BASE`、Agent 运行 `.mcp.json` 与工作台能力平面注入都会按当前模式生成 `https://` 地址。健康探测仅对本机 `/health` 自检跳过证书校验；CLI/Hook 的本机自访问信任 `server.toml` 配置的证书，不放开外部请求的 TLS 校验；未配置 `server.toml`（或默认根目录对当前用户不可访问）时按无配置回落到 `http://127.0.0.1:8765`，已存在但内容非法的配置仍明确报错。脚本、Coding Agent 等独立进程由下方「受管子进程证书信任」自动注入证书信任；远程浏览器容器内的 Chromium 自动放行本服务器证书。
- **受管子进程证书信任**：`https` 模式下，Agent Bridge 拉起受管子进程——工作台（DSH、DSH Bots、Pi 的 Web/TUI、Orca Web）与 DSH ACP、脚本运行、Coding Agent 运行（Codex/Pi/OpenCode/DSH）——时，会生成「系统/公共根 CA + `ssl_certfile`」合并 CA 包（PEM，只提取 `CERTIFICATE` 块）并写入受管子进程可读的受管路径：工作台/ACP 写到目标 Linux 用户配置目录下的 `.agent-bridge-ca-bundle.pem`（`0600` 归属目标用户），脚本与普通 Coding Agent 运行写到数据根 `run/.agent-bridge-ca-bundle.pem`（`0600` 归属服务用户）；内容与权限未变化时跳过重写，变化时原子覆盖同一文件，不累积副本。写入失败/异常或目标用户对受管包不可读时记录明确 warning 并跳过注入，不影响工作台启动、Agent 运行或脚本的 `AGENT_BRIDGE_API_BASE`。系统/公共根 CA 来源包括系统 CA 文件（`ssl.get_default_verify_paths()` 的 cafile/openssl_cafile 及 `SSL_CERT_FILE`）、capath/`SSL_CERT_DIR` 目录（受限枚举：最多 512 个条目、单文件 1 MiB、总量 4 MiB；非空目录无有效 PEM 或截断时记 warning）与 certifi 公共根，按证书去重；复杂企业 CA 布局可能未完整覆盖，必要时请显式预设包含完整信任包的 CA 环境变量。在调用方环境未显式设置对应变量时，默认注入 `NODE_EXTRA_CA_CERTS`、`SSL_CERT_FILE`、`REQUESTS_CA_BUNDLE` 均指向该合并包，绝不设置 `NODE_TLS_REJECT_UNAUTHORIZED=0` 等关闭校验的开关。语义差异：`NODE_EXTRA_CA_CERTS` 是**追加**（Node 在默认根库外追加证书）；`SSL_CERT_FILE`（Python/OpenSSL/curl/Bun 等）与 `REQUESTS_CA_BUNDLE`（requests）是**替代**（替代默认 CA 包），Codex 等客户端按版本/平台可能追加或替代；统一指向包含系统/公共根 CA 的合并包，两种语义下常规 HTTPS 服务与自签/内部 CA 的 Agent Bridge 都可同时使用。若系统/公共根 CA 完全不可读（未安装 certifi 且系统 CA 文件/capath 无有效证书），不注入替代语义变量 `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE`，仅按需注入追加语义 `NODE_EXTRA_CA_CERTS` 并记录 warning。`http` 模式或未配置 `server.toml` 不注入；`https` 模式缺少/非法 `ssl_certfile` / `ssl_keyfile` 在配置加载时明确报错，不会静默跳过。调用方已存在的非空同名变量原样保留（只注入其余变量）；显式值同样可能具有替代语义，使用自定义 CA 包时必须同时包含系统/公共根与服务器证书信任锚。Orca 派生的 Pi/DSH/OpenCode 子进程继承 Orca 进程环境中的这些变量，不额外写入其 `agentDefaultEnv` 设置。

## Agent 工作台（Workspace Runtime）

「Agent 工作台」可为每个业务用户托管交互式 Web 实例，当前支持
**DeepSeek Harness（DSH）**、**Pi Agent**、**DSH Bots**（`@kadaliao/dsh-bots`，
带人格、记忆、多会话与看板的 Bot 功能层）与 **Orca**（桌面 AppImage 内置静态
Web 客户端，经 `serve` 模式启动）四种 Coding Agent，并提供**个人**与
**小组共享**两种工作空间范围。实例按需启动、只在 `127.0.0.1` 上监听动态端口、
以业务用户所属小组映射出的 Linux 用户身份运行；同一小组的多个业务用户共享
Linux uid。各 Agent 与范围的配置目录互相独立：

```text
DSH    个人：/home/<linux-user>/.config/dsh/<business-user>/
DSH    小组：/home/<linux-user>/.config/dsh/<linux-user>/   # 同组业务用户共享
Pi     个人：/home/<linux-user>/.config/agent-bridge/pi/<business-user>/
Pi     小组：/home/<linux-user>/.config/agent-bridge/pi/<linux-user>/   # 同组共享
DSH Bots 个人：/home/<linux-user>/.config/dshbot/<business-user>/
DSH Bots 小组：/home/<linux-user>/.config/dshbot/<linux-user>/   # 同组共享（独立 DSH_HOME）
Orca   个人：/home/<linux-user>/.config/agent-bridge/orca/<business-user>/
Orca   小组：/home/<linux-user>/.config/agent-bridge/orca/<linux-user>/   # 同组共享（独立 ORCA_USER_DATA）
```

浏览器入口前缀（地址栏始终是 Agent Bridge 域名）：

```text
DSH 个人：/agent-workspace/          DSH 小组：/agent-workspace-shared/
Pi  个人：/agent-workspace-pi/        Pi  小组：/agent-workspace-pi-shared/
DSH Bots 个人：/agent-workspace-dshbot/    DSH Bots 小组：/agent-workspace-dshbot-shared/
Orca 个人：/agent-workspace-orca/    Orca 小组：/agent-workspace-orca-shared/
```

### 网页终端（Chrome 90）

终端顶部“重新进入”左侧支持“深夜 / 海洋 / 暖纸”配色（默认深夜），即时切换且不重启会话；
选择保存在浏览器 localStorage，Pi 与 DSH 共用，刷新后恢复，不上传服务端。

终端进入后先选择启动目录，默认取所属小组映射 Linux 用户的 home（例如
`/home/zhangsan`）；支持输入路径或逐级浏览，确认后才启动。选择原目录复用
现有会话，切换目录重新启动当前个人终端。左侧文件栏可折叠，支持在所选目录
内浏览、刷新、上传和下载；单文件最多 32 MiB，同名不覆盖，软链不可进入或下载。
文件操作经统一 launcher 以对应 Linux 身份执行，不继承平台密钥环境；用目录 fd
与设备/inode 快照防止软链、`..` 和根目录替换逃逸。文件根不会随 Agent 自行 cd 改变。


进入「Agent 工作台」后，先选择 Coding Agent 和界面，再选择工作空间范围与能力平面。
界面按钮依次为「远程浏览器」「网页终端」「Web 工作台」。普通浏览器默认选中远程浏览器
（后端报告远程浏览器可用即可，纯 HTTP 非回环地址同样支持）；远程浏览器不可用时
回退网页终端，终端不可用的 Agent 再保留现有降级。若远程浏览器与网页终端均不可用
（例如远程浏览器运行或镜像不可用时的 DSH Bots/Orca），直达页展示无可用界面原因；
选择页仍可选中「Web 工作台」卡片。侧栏快捷入口与不带 `mode` 的 `/workspace/live`
也会读取 `/agents` 的远程浏览器可用性后决定默认/回退界面，不会在远程浏览器不可用时
直接进入报错页；回退网页终端时自动把范围收敛为个人并同步 URL（终端仅支持个人范围），
全部模式不可用时直达页展示明确错误与「返回工作台入口」。
**Web 工作台统一 UA 守门**：Web 工作台只允许携带专属 User-Agent 标识
`AgentBridgeClient/<版本号>`（例如 `AgentBridgeClient/1.0`）的客户端访问。独立隔离
客户端（`desktop-client/`）与远程浏览器容器内 Chromium 都带该标识；普通浏览器访问
工作台前缀（HTTP 403 中文提示页 / WebSocket 1008 关闭）或公开的 `mode=web`
授权/启动接口（校验错误）都会被拒绝。普通浏览器在选择页选中「Web 工作台」后，主按钮
变为「复制隔离客户端链接」，调用 `POST /api/v1/agent-workspace/client/handoff` 签发
一张 5 分钟有效、只能消费一次、只存摘要的内存票据并复制 `/agent-client/bootstrap?ticket=...`；
隔离客户端打开该链接后经 UA 校验、`sso_secret` 校验与一次性票据兑换 12 小时 HttpOnly
SSO Cookie，再 303 跳转到 `/agent-bridge/workspace/live?...&mode=web`（`next_path` 只
允许该直达页白名单，杜绝开放重定向）。普通浏览器误粘贴引导链接会收到 403 且不消费票据；
日志中 `ticket=` 查询值统一脱敏为 `ticket=***`。隔离客户端内「Web 工作台」为默认界面
并保留 Chrome 111+ 内核能力检查；远程浏览器、网页终端与隔离客户端内默认/回落逻辑保持
可用。后端总开关仍为 `agent_bridge/agent_workspace/web_mode.py` 的
`WEB_WORKSPACE_ENABLED`（默认 `True`，显式设为 `False` 可一键全局关闭）；前端对应
`WEB_WORKSPACE_ENABLED` 在 `frontend/capabilities/src/lib/workspaceBrowser.ts`。
DSH Bots 与 Orca 不提供网页终端，只能使用远程浏览器或隔离客户端 Web 工作台
（不可用时按钮禁用并说明原因）。

### 专用隔离客户端（`desktop-client/`）

仓库内置基于 Electron 的独立隔离客户端（`desktop-client/`，不影响根 Python 与管理后台构建）：

- **四层单点死锁与零 DNS**：仅允许访问同目录 `config.json` 中配置的单个 `http://<IPv4/IPv6>:<端口>`（拒绝一切域名、`localhost`、`https://`、凭据与路径）。通过 L1 `host-resolver-rules`（屏蔽全部域名解析）、`force-webrtc-ip-handling-policy=disable_non_proxied_udp` 与 `unsafely-treat-insecure-origin-as-secure`（纯 HTTP 内网 IP 下保持 `window.isSecureContext === true`），叠加 L2 本机 403 阻断代理（`<-loopback>;<IP>:<端口>`）与 `webRequest` 白名单，以及 L3 导航/重定向/弹窗/权限/下载锁（同源 `window.open` 转为新标签页，非同源拦截，禁止 `shell.openExternal`）。
- **剪贴板自动识别与顶栏多标签**：窗口获得焦点时自动识别剪贴板中的 `/agent-client/bootstrap?ticket=...` 一次性链接，立即清空该条票据并新开/复用标签页直达工作台；顶栏保留「粘贴直达」（`Ctrl+Alt+V` / `Ctrl+Shift+L`）与右侧隔离状态胶囊/拦截明细弹层。
- **开发测试与 Windows x64 绿色版交叉构建**（无需 Wine，详见 `desktop-client/README.md`）：

```bash
cd desktop-client
npm ci
npm test
npm run e2e
npm run pack:win -- --server-url http://192.168.0.118:8765
# 或从 ../config/server.toml 读取：npm run pack:win -- --from-server-toml
```
终端仅开放
个人范围，每种 Agent 每人一个会话，同时只允许一个页面连接；关闭或断线后保留
120 秒，期间刷新可连接原进程并重放最近最多 512 KiB 输出。Agent 退出后终端不会
自动重连：页面会显示退出码并提示关闭页面（可手动「重新连接」或「重新进入」）。
只有网络抖动才做有限退避重试（最多两次，连接稳定存活 10 秒后才重置计数），重试前
会先确认终端进程仍存活。超过宽限、空闲回收或服务重启后需重新进入；不承诺服务重启
后的终端续跑。
终端自动退出也会回收完整后代树；Linux 下用每会话独立标记补收已脱离父链的孤儿，
拒绝 SIGTERM 的进程会升级 SIGKILL，其他会话不受影响。

前端固定 `@xterm/xterm@6.0.0` + `@xterm/addon-fit@0.11.0`，默认 DOM 渲染；
modern 与 legacy 构建都明确面向 Chrome 90（6.x 原始包含旧内核不能解析的语法）。
终端沿用同一组级 Linux 用户、模型接入与 Profile MCP 权限，Web/终端分别托管，
不修改上游页面、不提供任意 shell 启动入口。API `/api/v1/agent-workspace/*` 使用
`mode=web|terminal`；`mode=web` 的授权/启动入口要求隔离客户端 UA，终端使用
`mode=terminal`。终端 WS 为 `/api/v1/agent-workspace/terminal/{agent}`，
校验登录身份与同源 Origin，目标及凭据只从当前用户 runtime 状态取得。

依赖：Python 的 POSIX PTY（无需 node-pty）、Node ≥22.19（DSH 0.2.2 要求
Node ≥24.9.0）、可用的 `pi` 与 `dsh` CLI。
DSH 验证版本为 `@deepseek-ai/dsh@0.2.2-rc.5`（不升 0.3.0）；TUI 使用社区插件
`@deepseek-harness-tui/dsh-tui@0.21.3`，单独锁在 `dsh/dsh-tui-plugins.txt`，启动前安装
到 `tui` profile。TUI 插件失败会拒绝启动、下次重试，并在报错中提示旧插件版本与当前
DSH 运行时不兼容或 pnpm 升级冲突；Web 插件不会装进 TUI profile。
社区 TUI 首次可能显示仅面向 DeepSeek 官方密钥的向导；已使用平台模型接入时按 Esc
跳过，模型与能力平面已由平台配置，无需重复输入密钥。
部署机可预先执行：

```bash
npm install -g @deepseek-ai/dsh@0.2.2-rc.5
# 平台以各 Linux 用户身份在自己的 DSH_HOME 安装；以下用于当前用户的独立 TUI：
dsh plugin --profile tui add @deepseek-harness-tui/dsh-tui@0.21.3
dsh --profile tui
```

终端配置目录：`~/.config/agent-bridge/dsh-terminal/<business-user>/` 与
`~/.config/agent-bridge/pi-terminal/<business-user>/`。社区 DSH TUI 的偏好固定写入
`HOME/.dsh-tui`，因此终端为它分配配置目录下的独立 `home/`，避免同 Linux 用户下的
业务用户互相读取偏好与历史；操作系统 uid 与初始工作目录仍来自组级 Linux 用户。
密钥只经环境变量传递，Pi 的配置文件仍通过公共安全文件 helper 写入。

### 远程浏览器（Docker / Podman）

「Agent 工作台」选择页提供三种界面模式，按「远程浏览器」「网页终端」「Web 工作台」
排列并默认选中远程浏览器：
进入时在**新标签页**打开 `/workspace/live?mode=browser`，后端为当前业务用户授权所选
Agent/范围/能力平面，启动其 LinuxServer Chromium 容器，随后跳转到
`/agent-browser/`（Selkies 流页面）。容器内 Chromium 通过一次性引导票据自动登录
Agent Bridge 并打开对应工作台页面（DSH 个人/小组、Pi 个人/小组、DSH Bots 个人/小组、
Orca 个人/小组）。
容器运行时、浏览器镜像或该功能开关不可用时，入口按钮禁用并在按钮旁显示原因，
不影响网页终端。远程浏览器容器内 Chromium 通过挂在 `/etc/chromium.d/agent-bridge-ua`
的一行只读脚本自动注入 `AgentBridgeClient/1.0` UA（不重打镜像、不放入未加引号的
`CHROME_CLI`），因此容器内访问工作台同样通过统一 UA 守门。

部署前置条件与配置：

```bash
# Docker：
docker pull lscr.io/linuxserver/chromium:version-4e17f678
# Podman：
podman pull lscr.io/linuxserver/chromium:version-4e17f678
```

容器 CLI 默认为 `docker`，可通过环境变量 `AGENT_BRIDGE_DOCKER_BIN` 指定（例如
`AGENT_BRIDGE_DOCKER_BIN=podman`）。使用 podman-docker 提供的 `docker` 兼容命令时，
服务会按可执行文件名/软链与实际版本输出自动识别为 Podman 并缓存检测结果。

- 每个业务用户至多一个容器，按需启动、空闲回收（默认 30 分钟）、服务启动清理遗留
  受管容器、退出时回收；镜像、空闲时长、最大并发容器数（1–50，与本地端口池一致）、
  内存上限（管理界面按 GB 输入/展示，允许小数如 1.5、4.5，范围 0.25–64 GB，后端换算为
  整数 MB 保存）、CPU 上限（只接受 1–64 的整数，拒绝小数）、GPU 模式/设备/透传方式、
  开关与容器内访问地址都在「系统设置 › Agent 工作台 › 远程浏览器」配置。
- **GPU 硬件编码（可选）**：`dsh_runtime_config` 新增 `browser_gpu_mode`（默认 `auto`：
  仅在检测到 NVIDIA 设备与 `nvidia-container-toolkit` 运行时/CDI 规格时启用 NVENC；
  `off` 仅 CPU 且不接受设备值；`nvidia` 显式 NVIDIA；`vaapi` 显式透传 `/dev/dri`）、
  `browser_gpu_device` 与 `browser_gpu_method`（`auto`/`gpus`/`cdi`，auto 在 Docker 优先
  `--gpus`、Podman 用 CDI `--device nvidia.com/gpu=...`）。设备字段按模式统一归属：
  `auto`/`nvidia` 只接受 NVIDIA 选择器（`all`、`0`、`0,1` 等，留空为 `all`）；`vaapi` 只接受
  `/dev/dri` 或 `/dev/dri/renderD<n>` 渲染节点（留空为 `/dev/dri`，`card*` 等非渲染节点会
  被拒绝并提示）；`off` 需留空。仅切换模式且未显式提交设备时，服务端自动清空不兼容的旧
  设备值（例如 `nvidia` ↔ `vaapi` ↔ `auto`）；显式提交不兼容设备返回明确字段归属错误；
  前端切换模式时同步清空不兼容设备。宿主探测按模式懒执行并缓存 15 秒（`off` 或远程浏览器
  关闭时不探测）：NVIDIA 检查 `/dev/nvidiactl`、`/dev/nvidia[0-9]*` 与运行时/CDI
  （CDI 规格按结构化 `kind`/`devices` 解析并覆盖 `*.yaml`/`*.yml`/`*.json`）；VAAPI 检查
  `/dev/dri/renderD*`；`auto` 不自动启用 VAAPI（当前镜像 Mesa 25.0.7 在 Radeon 860M 有
  已确认 VPE 缺陷，需升级 Mesa 或显式选择）。GPU 模式只追加设备/运行时参数与
  `NVIDIA_VISIBLE_DEVICES`/`NVIDIA_DRIVER_CAPABILITIES=compute,video,utility`（保留
  `compute` 以提供 NVENC 编码器初始化所需的 CUDA 驱动 `libcuda.so`，不申请
  `display`/`graphics`/`ngx`；或
  `--device /dev/dri`），不添加 `--privileged`、不挂载容器运行时 socket，也不额外添加宿主
  驱动库 bind mount；`--gpus`/CDI 由 NVIDIA 容器运行时按自身机制注入所需驱动库与
  `/dev/nvidia*` 设备节点，这是该透传方式的固有行为。不设置 `SELKIES_ENCODER`，保留现有
  CRF/帧率/分辨率/编码器菜单等行为（Selkies 在 H.264 下自动使用硬件编码，切到 JPEG 仍走
  软件编码）。设备或运行时不可用时按现有 CPU 参数启动；GPU 参数下「启动容器 + 等待就绪」
  作为重试单元：`run` 抛错、容器启动后退出或就绪超时时均清理容器并以
  `SELKIES_USE_CPU=true` 的纯 CPU 参数重试一次（失败尝试的引导票据立即撤销，重试签发新票据），
  状态记录 `gpu_effective`/`gpu_effective_method`/`gpu_effective_device`/`gpu_fallback`/`gpu_reason`，
  回退后的 CPU 容器保持复用。GPU 请求配置纳入 `config_digest`（受管规则版本递增），
  `availability().gpu` 区分 `plan`（下次启动计划）与 `runtime`（指定用户最新持久化运行态：
  实际生效模式、回退标记与原因；按当前登录身份读取，不跨用户显示），
  `/api/v1/agent-workspace/browser/status` 与管理页展示二者（管理页运行态按当前管理员身份显示，
  全量实例仍通过 `/api/v1/agent-workspace/browser/runtimes` 查看）；GPU 不可用不会使远程浏览器
  入口整体不可用。
  需安装 `nvidia-container-toolkit`（Docker）或生成 NVIDIA CDI 规格（Podman），VAAPI 需
  透传 `/dev/dri` 渲染节点且宿主机渲染节点对容器运行用户（映射的 PUID/PGID 或附加渲染组）
  可访问、容器内驱动支持。实测参考（`docs/design/remote-browser-remote-runtime-and-gpu.html`）：
  同机 NVENC 把编码进程 CPU 从约 19.4% 降到 4.7%（DSH 场景总 CPU 23.3% → 17.1%），显存增量
  约 299 MB；同卡大模型推理影响为低个位数百分比～噪声级，但仍建议每会话预留约 0.5 GB
  显存并优先核显 VAAPI/第二块 GPU，同时留意 GeForce 并发 NVENC 会话上限。GPU 透传只作用于
  本地运行时；远程运行时阶段 A 仅支持 CPU 软件编码，不传 GPU 参数也不探测远端 GPU。
- **远程容器运行时（阶段 A：CPU 软件编码 + SSH 仅管理操作 + 直连远端端口）**：默认所有用户
  运行位置为 `local`（本地运行时行为不变）。管理员在「系统设置 › Agent 工作台 › 远程浏览器」的
  「远程运行时」分组配置 `browser_remote_ssh_target`（`root@host`）、`browser_remote_ssh_port`
  （默认 22）、`browser_remote_ssh_key_path`（仅保存路径，只写不回显；API 仅返回
  `browser_remote_ssh_key_path_set`，不进入日志/前端/实例列表）、`browser_remote_proxy_host`
  （可选，Agent Bridge 直连远端 Selkies 端口的主机名或 IP，留空沿用 SSH 目标主机；IPv6 规范为
  `[addr]`）、`browser_remote_data_root`
  （默认 `/var/lib/agent-bridge/browser`）、`browser_remote_home_root`、
  `browser_remote_port_pool`（默认 `58900-58949`）、`browser_remote_cpus`（默认 4，整数）、
  `browser_remote_memory_mb`（界面按 GB 小数展示/输入，默认 8192 MB）与
  `browser_remote_internal_base_url`（远端必填，绝不回落 `host.docker.internal`）；写入
  严格校验并纳入编辑令牌快照，读取对非法旧值宽松回落。远程配置不完整时用户端「远程」选项
  禁用并显示原因，保持本地；`GET /api/v1/agent-workspace/browser/remote-status`（仅管理员）
  返回远程配置/运行时/镜像状态摘要（不含私钥路径）。
  用户级运行位置偏好保存在 `browser_user_preferences.runtime_location`（默认 `local`），与
  分辨率共用 `GET/PUT /api/v1/agent-workspace/browser/preferences`；入口浏览器按钮右侧设置
  面板提供「运行位置：本地 / 远程」与分辨率，保存后下次启动生效；远程未配置时拒绝保存
  `remote`，已保存但管理员后来移除配置时自动回落本地且不阻断本地使用。运行位置、远程配置、
  分辨率、资源与内部访问地址纳入 `config_digest`；切换运行位置会停止旧运行时中的容器并在
  目标运行时重建，不迁移容器数据（本地 `/config` 与远端数据根分别持久化）；不同运行位置
  状态互不混用。远端不可达时明确报错（会话启动/状态返回原因，代理返回不可用）并保留本地
  状态文件与其他用户容器；`recover()` / `stop_all()` 仅在确认远端删除成功后移除对应状态。
  SSH 连接使用 `BatchMode=yes`、`StrictHostKeyChecking=accept-new`、持久
  `run/browser-remote/known_hosts`（首次记录 host key，之后严格校验）、`IdentitiesOnly=yes`、
  私钥路径、端口与连接/命令超时；**SSH 只用于管理操作**：远端 `docker`/`podman` 生命周期
  （run/inspect/rm/ps/list/logs/exec/network/image）、受管文件写入、清理与列表全部经 SSH 执行。
  容器挂载源为 `<remote_home_root>/<linux_user>` 映射到容器内本机 `identity.home`；远端数据根下按用户
  路径键保存 `profiles/<key>`（`/config`）、`policies/<key>`（目录 0700、策略文件 0600）、
  `secrets/<key>.selkies-password`（0600，仅本次启动有效）与 `wm-rc.xml`（0644），均以映射
  uid/gid 原子写入。写入、建目录与删除都在单次远端脚本内逐段用 `-L`/`-d` 校验全部祖先
  （拒绝软链、越界与非目录），并在 `chown`/`chmod`/`mv`/`rm` 前重新校验祖先及目标类型，
  临时文件通过 `mktemp` 同目录创建后原子改名；这些仍是基于路径的 shell 操作，不是内核
  `openat`/`O_NOFOLLOW` 目录 fd 原子操作，同 uid 进程在检查与操作之间的并发替换 TOCTOU
  窗口无法完全消除，远端主机管理员、同 uid 用户与共享文件系统仍属受信边界。
  **浏览器流量不走 SSH 隧道**：远端容器把 Selkies 端口发布到远端宿主机
  `0.0.0.0:<远端端口池端口>:3000`（远端端口池在远端宿主机分配并做占用探测，冲突时改选，
  启动失败清理并报错）；Agent Bridge 的 `/agent-browser/**` HTTP/WS 代理与就绪探测直接连接
  `http://<远端代理主机>:<远端端口>`（内网直连，仍是 Agent Bridge 代理目标；目标只来自状态
  与管理员配置，不接受客户端输入）。远端主机默认取 SSH 目标中的 host/IP，可用
  `browser_remote_proxy_host` 覆盖。状态记录
  `runtime_kind`/`remote_endpoint`/`remote_proxy_host`/`remote_proxy_target`/`port`
  （`port` 与 `remote_port` 均为远端发布端口）；旧版本状态中的 `tunnel_pid` 等本地转发字段在
  读取时直接忽略并清理，不会尝试终止任何进程。现有 `/agent-browser/` 代理、同源校验与
  Selkies Basic Auth（每次启动随机密钥）保持不变，容器 `SELKIES_ALLOWED_ORIGINS` 与代理
  改写后的 Host/Origin 一致，均使用远端 target origin `http://<proxy_host>:<remote_port>`
  （本地模式仍为回环 `http://127.0.0.1:<port>`）。由于远端端口监听在远端 `0.0.0.0`，部署
  时**必须用防火墙只允许 Agent Bridge 管理机访问远端端口池**（默认 `58900-58949`），不得
  暴露到公网；远端端口仍受随机 Selkies Basic Auth 与 origin 允许列表保护。引导票据记录
  实际生效内部地址的 scheme，SSO Cookie 的 `Secure` 标志以远端用户实际使用的远端内部地址
  （或旧票据按用户运行位置推导）为准，而非只看本机配置，混合 http/https 组合下仍与容器
  访问地址一致。远端模式不添加 `--add-host host.docker.internal`，容器引导 URL 使用远端内部
  访问地址；禁止 `--privileged`、`--network host`、挂载 docker.sock、放宽 TLS 校验或仅按
  根标签之外的条件清理远端容器。已知未覆盖：未在真实远端 SSH 主机/Docker/Podman 上端到端
  实测，当前离线测试使用 fake SSH 传输层覆盖管理命令、受管文件、直连代理目标、端口发布、
  探测、切换与降级；远端 GPU 透传留待阶段 B。
- 容器参数固定为 `--shm-size=1gb`、无 `--privileged`、不挂载 Docker/Podman socket，发布
  Selkies 端口到 `127.0.0.1:48900-48949` 动态端口；启用 `HARDEN_DESKTOP=true` /
  `START_DOCKER=false` / `SELKIES_MODE=websockets` / `SUBFOLDER=/agent-browser`，并带
  `com.agent-bridge.managed=true`、`com.agent-bridge.browser=true` 等标签；设置
  `NO_DECOR=true`（LinuxServer 入口转为 `SELKIES_WM_DECORATIONS=false`）去掉窗口管理器
  标题栏与边框。容器内 Chromium 以 `--app=<引导 URL>` 启动 chromeless 应用窗口，没有
  地址栏、标签栏和窗口标题栏/边框。画面顶部保留一条 26px 高的 Selkies 桌面壳任务栏
  （`SELKIES_DESKTOP=true`、`SELKIES_WM=true`、`SELKIES_SESSION_SWITCH=false|locked`、
  `SELKIES_DESKTOP_PANEL_POSITION=top`，隐藏时钟/音量/显示桌面按钮和托盘区域），只显示
  已打开目标窗口的标题按钮，左键点击即可在多个目标窗口之间切换；顶部 26px 被自动计入
  工作区，最大化窗口从任务栏下方开始、不遮挡页面；任务栏按钮本身不提供最小化/关闭按钮，
  窗口无标题栏与装饰按钮。Selkies 2.3.1 面板只支持 `bottom`/`top`，不支持左侧或右侧
  面板；`BROWSER_DESKTOP_ENV`（含面板位置）纳入 `config_digest`，修改位置会使已有容器
  在下次会话重建。
  服务把受管 rc.xml 只读挂载到容器 `/etc/xdg/labwc/rc.xml` 与 `/etc/xdg/openbox/rc.xml`，
  让所有应用窗口默认最大化，保留 `Alt+Tab` / `Alt+Shift+Tab` 切换，并把
  `Ctrl+W`、`Ctrl+Shift+W`、`Ctrl+F4`、`Alt+F4`、`Ctrl+Shift+Q` 等关闭/退出快捷键绑定为
  无操作，防止误关 chromeless 应用窗口（也因此在容器内会拦截页面的同名快捷键）；窗口
  管理器菜单通过 `SELKIES_WM_MENUS=false` 关闭，按钮通过 `SELKIES_WM_BUTTONS=none` 关闭。
  已知限制：右键点击任务栏窗口按钮仍会弹出桌面壳自带的窗口菜单（含最小化/最大化/关闭），
  任务栏左端保留桌面壳开始菜单（内建「文件」与「设置」应用），且浏览器/操作系统若拦截
  `Alt+Tab`，该快捷键到不了远端，此时使用任务栏按钮切换；服务端 `browser/stop` 与空闲
  回收仍通过容器 CLI 停删容器。`HARDEN_DESKTOP=true`
  默认关闭 Selkies 文件传输与文件侧栏，因此启动参数显式设置
  `SELKIES_FILE_TRANSFERS=upload,download` 与 `SELKIES_UI_SIDEBAR_SHOW_FILES=true` 恢复
  文件侧栏与上传/下载；不开启应用侧栏、终端或 sudo，其他 HARDEN 限制保持不变。
  远程浏览器默认下载目录、Selkies 侧栏文件区与侧栏上传/下载统一指向
  `/home/<linux-user>/<业务用户ID>/Downloads`（宿主同路径，即组映射 Linux 用户 home 下的
  业务用户目录，例如 `/home/ablinux1/alice/Downloads`）：启动参数设置
  `SELKIES_FILE_MANAGER_PATH` 为该目录，并按业务用户 ID 严格校验（拒绝 `/`、`\`、空白与
  控制字符、`.`/`..`、绝对路径等）后，从 home 目录 fd 逐段 `O_NOFOLLOW` 创建/校验
  `<业务用户ID>/Downloads`，拒绝软链、非目录与越界路径，root 运行时也只通过已打开 fd 做
  `fchown`/`fchmod`，确保目录位于 `identity.home` 内且归属映射 Linux 用户（PUID/PGID）并可写。
  同时为该用户生成仅包含 `{"DownloadDirectory": "<下载目录>"}` 的 Chromium managed policy
  （`run/browser-runtimes/policies/<safe-user-key>/agent-bridge-downloads.json`，文件 0600、
  目录 0700、属主为映射 Linux 用户），只读挂载到容器 `/etc/chromium/policies/managed`，
  固定容器内 Chromium 的默认下载目录。下载目录由业务用户与组映射决定，不随工作台目标变化；
  下载目录、策略内容与受管浏览器规则版本纳入 `config_digest`，变化时重建容器；停止、回收或
  启动失败会清理策略目录与状态，但保留用户下载目录及文件。Selkies 侧栏「文件」入口列出该目录，
  上传落同一目录、下载经平台代理返回；Selkies 2.3.1 自身也会拒绝 `..` 越界与软链上传/下载
  （实测分别返回 403/400）。本地浏览器与容器之间因此多了一条文件传输通道，访问仍需通过
  平台登录与每容器随机 Selkies Basic Auth，容器端口不直接暴露。
  Podman 4.9 下对 Chromium/Selkies 直接 `rm -f` 的优雅停止可能超过 10 秒并让容器停在
  `Stopping`：停止路径先执行 `podman stop -t 2 <ref>`（超时自动 SIGKILL）再
  `podman rm -f <ref>`，Docker 保持 `rm -f` 原行为；停止浏览器会话期间工作台代理会跳过
  按需启动，避免残留容器继续请求页面把刚停止的 runtime 重新拉起。
  每次启动生成
  随机 Selkies Basic Auth 密钥（仅在当前启动期间保存于 0600 状态文件、0600 密钥文件与内存中），启用 `SELKIES_ENABLE_BASIC_AUTH=true` 且只允许目标回环 origin；平台代理在 HTTP
  与 WebSocket 握手注入 `Authorization`，直连容器端口无凭据返回 401。
- 容器内默认使用中文语言环境：启动参数注入 `LANG=zh_CN.UTF-8`、`LC_ALL=zh_CN.UTF-8`、
  `LANGUAGE=zh_CN:zh`，并通过 `CHROME_CLI` 向 Chromium 传 `--lang=zh-CN` 与
  `--accept-lang=zh-CN,zh`（位于 crash restore 抑制参数之后、https 模式 SPKI 参数或
  http 模式不安全来源放行参数与 `--app=<引导 URL>` 之前，引导 URL 始终作为最后的
  `--app=` 参数）。固定镜像的 LinuxServer 入口在检测到 `LC_ALL` 时会派生
  `LANG`/`LANGUAGE`，若系统缺少对应 locale 则用 `localedef` 生成；镜像已预装 Noto Sans CJK
  中文字体与 Chromium `zh-CN` 语言包，中文界面与页面字体可正常显示。该设置只影响远程浏览器
  容器，不改变宿主机、工作台后端或网页终端；目前不提供管理界面配置项，如需更换默认语言，
  修改 `agent_workspace/browser_service.py` 中的 `BROWSER_LOCALE`、`BROWSER_LANGUAGE` 与
  `BROWSER_CHROMIUM_LOCALE_FLAGS` 常量即可。
- 容器默认使用低画质、仅视频流的参数（集中定义在 `browser_service.py` 的
  `BROWSER_STREAM_ENV`）：`SELKIES_VIDEO_CRF=40,5-50`、`SELKIES_FRAMERATE=20,8-240`
  （Selkies 2.3.1 的 `<初始值>,<最小>-<最大>` 语法：默认初始 CRF 40、帧率 20，允许用户在
  侧栏「视频设置」中调整并立即生效，设置按浏览器 localStorage 持久化；不设置
  `SELKIES_ENCODER`，保留镜像默认编码器菜单）。**分辨率按业务用户偏好设置**：入口
  「远程浏览器」按钮右侧紧贴一个分段齿轮设置按钮，打开面板可选择「自适应」、「1280×720」、
  「1600×900（默认）」或「1920×1080」；偏好通过 `GET/PUT
  /api/v1/agent-workspace/browser/preferences` 保存在服务端 `browser_user_preferences`
  表，按当前登录用户隔离、跨设备一致，只影响该用户自己的浏览器容器。固定分辨率写入
  `SELKIES_MANUAL_WIDTH`/`SELKIES_MANUAL_HEIGHT` 且 `SELKIES_MANUAL_RESOLUTION=true`
  （Selkies 2.3.1 会令 `manual_resolution.locked=true`，**侧栏屏幕设置无法调整分辨率**）；
  「自适应」只写 `SELKIES_MANUAL_RESOLUTION=false`，**不传** `SELKIES_MANUAL_WIDTH`/
  `SELKIES_MANUAL_HEIGHT`：Selkies 2.3.1 只要看到任一宽高设置就会锁定手动模式（即使
  `SELKIES_MANUAL_RESOLUTION=false` 也会忽略客户端窗口 resize），不传宽高后由 Selkies
  跟随客户端浏览器窗口尺寸动态调整（实测 1280×720 → 1024×768 可实时切换；手动模式与
  误传宽高的配置实测均锁定 1600×900 并忽略 resize）。分辨率偏好纳入容器 `config_digest`，
  容器运行期间不热改：保存后显示“下次启动生效（将重建浏览器容器）”，再次进入远程浏览器时
  若已有容器与当前偏好不一致会停止旧容器并重建，已挂载的 home 与 `/config` 数据保留；
  受管配置版本已递增至 `BROWSER_MANAGED_CONFIG_REVISION=9`（含隔离客户端 UA 启动脚本
  挂载），升级后已有容器会在下次进入时重建以应用受管流参数、不安全来源放行规则与 UA；
  首次使用默认仍为固定 1600×900。同时关闭音频、麦克风、摄像头与
  游戏手柄：`SELKIES_AUDIO_ENABLED=false|locked`、`SELKIES_MICROPHONE_ENABLED=false|locked`、
  `NO_WEBCAM=true`、`SELKIES_WEBCAM_ENABLED=false|locked`、`NO_GAMEPAD=true`、
  `SELKIES_GAMEPAD_ENABLED=false|locked`。**同用户多页面共享**：保留
  `SELKIES_ENABLE_SHARING=true|locked`，同一用户的多个本地浏览器/多个页面可同时加入同一
  Selkies 会话，作为控制器并行观看与操作同一远端 Chromium 画面，后连接的页面不会把先连接
  页面顶下线；同时用 `SELKIES_ENABLE_SHARED=false|locked`、`SELKIES_ENABLE_PLAYER2/3/4=false|locked`
  与 `SELKIES_ENABLE_COLLAB=false|locked` 关闭所有分享链接与只读/多人角色，并隐藏
  `SELKIES_UI_SIDEBAR_SHOW_SHARING=false`（不生成分享链接，直接访问 `#shared` 等角色会被
  Selkies 拒绝）。同时隐藏音频/摄像头/游戏侧栏
  `SELKIES_UI_SIDEBAR_SHOW_AUDIO_SETTINGS` / `SELKIES_UI_SIDEBAR_SHOW_WEBCAM` /
  `SELKIES_UI_SIDEBAR_SHOW_GAMEPADS=false`（音频/麦克风控件不显示）。**固定左侧布局（Chrome 90
  兼容）**：设置 `SELKIES_UI_LAYOUT=default`（Selkies 2.3.1 对枚举设置单值即锁定并隐藏布局
  切换按钮；注意不是 `default|locked`，后者不会锁定，`allowed` 仍为全部三种布局），固定
  左侧默认侧栏、不再提供顶部 `wish` / 右上角 `edge` 布局切换。原因：Selkies 2.3.1 dashboard
  使用 Tailwind v4 的 `@layer utilities`，Chrome 90 不支持 CSS cascade layers 会丢弃整个
  utilities 层，而顶部/右上角布局的 `fixed` 定位依赖这些工具类，切换后会消失且无法恢复；
  默认左侧栏的 `position: fixed` 在非分层 `sidebar.css` 中，Chrome 90 仍可显示。已保存过
  `ui_layout=wish`/`edge` 的浏览器刷新后因 `allowed` 仅含 `default` 自动回退左侧布局，
  无需手工清理 localStorage。`HARDEN_DESKTOP=true`
  关闭的打印/应用/终端保持关闭；已显式开启的文件
  上传/下载（`SELKIES_FILE_TRANSFERS=upload,download`、`SELKIES_UI_SIDEBAR_SHOW_FILES=true`）
  与默认剪贴板能力保持不变。需要调整默认画质、帧率或范围时修改 `BROWSER_STREAM_ENV`
  （`<初始值>,<最小>-<最大>` 写法；`min-max` 或 `<值>-<值>` 会锁定范围）；暂不提供管理界面
  配置项，且只影响远程浏览器容器。
- 容器加入按 `$AGENT_BRIDGE_ROOT` 隔离的独立 bridge 网络。Docker 下创建网络时强制
  `com.docker.network.bridge.enable_icc=false`，已存在同名网络但未关闭 ICC 时明确失败，
  禁止容器间直接通信。Podman 不支持该 bridge 选项，因此只在需要时执行
  `network create --driver bridge`（不传 `enable_icc`），并用 `network inspect` 检查
  网络是否存在；**网络层不阻止同一网络内容器互访**，这是明确的隔离降级——容器间流量
  与直连端口仍受每个容器独立随机 Selkies Basic Auth 保护（随机 Basic Auth 始终是主要
  认证边界）。Podman 的 `--opt isolate` 语义是隔离不同 bridge 网络（默认 `strict`），
  并不等价于关闭同一网络内的 ICC，且旧版本不支持该选项，因此不传入该参数。首次处理
  该网络时会记录一条 Podman 降级告警；可用性状态中的 `docker`
  对象返回 `runtime`（`docker`/`podman`）与 `network_isolation`（Docker 为
  `icc_disabled`，Podman 为 `basic_auth_only`），管理端实例状态记录
  `container_runtime`。
- 容器以所属小组映射 Linux 用户的 `PUID`/`PGID` 运行，挂载该用户的 home 目录（同路径、
  读写）与按业务用户隔离的 `/config` 持久目录
  `$AGENT_BRIDGE_ROOT/data/browser-profiles/<safe-user-key>/`（安全前缀 + 哈希，防止
  不同用户 ID 撞目录）；停止容器保留 `/config`。状态文件位于
  `run/browser-runtimes/<safe-user-key>.json`。
  注意：容器内页面因此可以读写该 Linux 用户 home（按需求设计），且容器本身不是强
  隔离边界；宿主 root / Docker 或 Podman 管理员仍可读取容器与密钥。
- 同一业务用户在容器本身兼容时，仅切换工作台目标（Agent、个人/小组范围、能力平面、
  运行时重启或目标路径变化）会**复用现有容器与容器内 Chromium 进程**，不会停止/重建
  容器：服务以容器内映射的 Linux 用户身份通过 `docker/podman exec -d` 调用镜像自带的
  `/usr/bin/with-contenv /usr/bin/wrapped-chromium`，由 `with-contenv` 读取 s6 容器环境
  （`DISPLAY`/`WAYLAND_DISPLAY`/`XDG_RUNTIME_DIR`/`XAUTHORITY`/`PIXELFLUX_WAYLAND`/`PATH`
  等，与镜像初始化脚本一致，兼容 Wayland/X11 切换；该路径依赖固定镜像中的这两个入口，
  升级镜像时必须重新验证），由 Chromium 单实例机制在现有进程内以 `--app=<新引导 URL>`
  打开新的无边框应用窗口，新票据写入 SSO Cookie 并跳转到新工作台页面；原有应用窗口保留，
  Selkies 端口与随机 Basic Auth 密钥不变。由于 `--app` 模式没有标签栏，切换目标会新开一个
  无地址栏/无标题栏窗口而不是在原窗口内新增标签页（同一 Chromium 主进程复用、不重启容器；
  旧窗口仍保留，并在顶部任务栏出现对应按钮，可随时点回旧目标）。`exec -d` 的 CLI 返回 0 不代表容器内导航成功，因此服务会等待
  **新票据被 `/agent-browser/bootstrap` 消费（最长 10 秒）** 作为导航成功确认；确认后才
  更新状态文件中的目标字段与 `last_access_at`。若旧 Chromium 已退出，wrapper 会直接把它
  启动到新目标并在消费票据后完成切换；若 exec 启动失败、超时/异常、或票据在超时内未被
  消费（Chromium 崩溃/卡死、锁残留、显示异常等），服务会撤销未消费票据、不更新目标
  状态并回落到回收并重建容器。容器配置在下次会话启动时生效：镜像、内存、CPU、内部访问
  地址、小组归属/映射 Linux 用户、用户分辨率偏好、下载目录、受管流参数、http 模式不安全
  来源放行参数、受管浏览器规则版本或 https 证书 SPKI 变化、容器已停止或 Selkies 不健康、
  正在停止/回收时仍先回收旧容器再重建；
  仅空闲阈值变化不会重建。**旧应用窗口影响**：切换
  目标不会关闭旧的无边框应用窗口，旧工作台页面仍在同一 Chromium 中运行，其后台请求可能继续刷新
  旧工作台 runtime 的活跃时间，甚至把已停止的旧 runtime 按需拉起；需要时请手动关闭旧
  应用窗口或停止对应 runtime。`browser/stop` 仍明确停止容器并保留停止期间的 runtime
  自动启动抑制（PR #70 保护不受影响）。关闭远程浏览器开关后，已有容器会在下次代理访问
  或空闲回收扫描时被停止，新会话启动被拒绝。
- 容器内 Chromium 访问 Agent Bridge 的地址由 `browser_internal_base_url` 配置，留空
  时按服务监听地址与监听模式推导为 `<scheme>://host.docker.internal:<port>`（http 模式
  `http`，https 模式 `https`；回环/通配监听自动替换主机名）。Linux 宿主机需让服务监听
  可被容器访问的地址（例如 `server.toml` 的 `host = "0.0.0.0"` 或用内部反向代理/网桥
  地址）并用防火墙仅允许容器网段访问该端口。
  **https 模式自动放行服务器证书**：启动远程浏览器容器时，服务读取 `server.toml` 的
  `ssl_certfile`（链式证书取第一张叶子/服务器证书），计算公钥 SPKI 的 SHA-256 指纹
  （Base64，RFC 7469），把 `--ignore-certificate-errors-spki-list=<指纹>` 与引导 URL
  一起经 `CHROME_CLI` 传入容器内 Chromium（`--app=<引导 URL>` 同样带该 SPKI 参数）；镜像的 LinuxServer 入口以未加引号的
  `${CHROME_CLI}` 展开为多个参数，且其 wrapper 已带 `--user-data-dir`，因此 flag 生效。
  该参数只放行这一张服务器证书，**不安装 CA，也不使用全局 `--ignore-certificate-errors`**；
  本机用户浏览器对自签证书仍可能需要手动确认（除非已信任该 CA/证书）。http 模式不追加
  SPKI 参数。指纹按证书路径与 mtime/size 缓存，`ssl_certfile` 内容变化后重新计算并因容器
  复用指纹变化触发重建。证书公钥指纹解析失败时记录 warning 并保持原行为（不追加参数），
  不阻断容器启动。若显式配置的 `browser_internal_base_url` 指向外部 HTTPS 反向代理且证书
  与 `ssl_certfile` 不同，仍需在容器内安装该反代的内部 CA 或改用 `mode = "https"` 直连。
  **http 模式自动放行容器内访问地址**：当 `browser_internal_base_url` 推导或配置为
  `http://` 且 hostname 不是原生安全上下文（如 `host.docker.internal` 或内网 IP）时，
  `CHROME_CLI` 追加 `--unsafely-treat-insecure-origin-as-secure=<scheme>://<netloc>`（仅纯
  origin，拒绝空白或凭据以免参数拆分），使容器内 Chromium 打开 Orca/DSH/Pi 时仍保持完整
  `window.isSecureContext === true`（`crypto.subtle` 与设备密钥持久化零降级）；回环
  `localhost`/`127.0.0.1`/`::1` 与 HTTPS 不追加。该参数纳入 `config_digest`，切换
  http/https 或修改内部访问地址会触发容器重建。
  远程浏览器要求
  `[identity] sso_secret` 已配置：引导端点用它签发 12 小时 HttpOnly SSO Cookie（容器内
  地址为 HTTPS 时带 `Secure`）。
  **HTTP 与 HTTPS 访问均支持**：外部浏览器在纯 HTTP 非回环地址（例如
  `http://10.0.0.222:18080/`）访问时 `window.isSecureContext === false`，镜像自带的
  Selkies 2.3.1 预检会直接报错中止。Agent Bridge 代理在 `GET /agent-browser/selkies-core.js`
  且请求 scheme 非 HTTPS 时拉取容器上游脚本（去掉 `If-None-Match`/`If-Modified-Since`/
  `Accept-Encoding` 避免 304 或压缩绕过），以稳定字面量锚定预检三元表达式并仅改写
  `window.isSecureContext` 的 false 分支：改为 `console.warn` 后调用镜像原生的 jpeg 回落
  函数返回成功，使 Selkies 自动协商 `jpeg` 编码并通过 `ws://` + Canvas 出帧；安全上下文
  分支（`window.VideoDecoder === undefined` 与正常 WebCodecs）原样保留，因此本机回环访问
  仍可走完整 WebCodecs H.264。响应去掉 `content-encoding`/`content-length`/`etag`、按改写
  后 UTF-8 字节重算 `content-length` 并加 `Cache-Control: no-cache`；HTTPS 请求原样流式
  透传；正则未命中（上游镜像改版）时记录 warning 并原样返回响应体（响应头仍去掉
  `etag`/`Cache-Control` 等缓存校验头、按原始字节重算 `content-length` 并加
  `Cache-Control: no-cache`），不损坏 JS。HTTP 非安全上下文下，浏览器自动剪贴板同步受
  W3C 规范限制仍会降级为 Selkies 侧栏剪贴板框（文件上传/下载不受影响）；容器内 Chromium
  因显式放行内部 origin 仍保持安全上下文。会话接口与 `/workspace` 不再要求
  客户端安全上下文；HTTPS 反向代理（浏览器看到 HTTPS）仍按上文保留 `Host` 与
  `X-Forwarded-Proto: https` 并让 uvicorn 信任代理来源。
- 生产环境通过 HTTPS 反向代理暴露 Agent Bridge 时使用默认 http 监听模式，代理必须保留原始 `Host` 并传递
  `X-Forwarded-Proto: https`，且 uvicorn 必须信任该代理来源（`server start` 启动的
  uvicorn 默认开启 `--proxy-headers`，默认仅信任本机回环代理；反向代理在其他地址时
  应为服务进程设置 `FORWARDED_ALLOW_IPS=<代理 IP>`，并禁止外部客户端直达服务端口伪造
  转发头）。这样 `/agent-browser/**` 的 HTTP 与 WebSocket 同源校验才能按外部 `https`
  scheme 通过；否则会出现 HTTPS 页面请求被误判为跨站而返回 403/1008。
- 容器内的 Chromium 启动 URL 携带一次性、5 分钟有效的引导票据；票据注册表只保存在
  当前单 uvicorn worker 进程内存，不写入 Agent Bridge 持久配置或状态文件。引导端点
  `/agent-browser/bootstrap` 先确认 `sso_secret` 已配置再消费票据，写入 SSO Cookie 并
  303 跳转到所选工作台前缀。票据仍可能出现在容器 `CHROME_CLI` 命令行参数、Chromium
  持久 History/会话恢复数据以及进程参数中，因此它只是短时一次性票据，不能当作长期
  凭据；引导与错误响应带 `Referrer-Policy: no-referrer` 且不缓存，访问日志会把
  `ticket=` 查询值脱敏为 `ticket=***`。重新进入同一目标复用容器，切换目标/能力平面、
  组映射/组归属变化或影响容器参数的配置变化时重建容器并重新引导。
- `/agent-browser/**` 的 HTTP 与 WebSocket 均由 Agent Bridge 代理到当前登录用户已登记
  的容器端口，复用现有登录态、同源校验（Origin / Sec-Fetch-Site）与 64 MiB 帧上限；
  平台 Cookie 不透传给容器，Selkies 流使用 WebSocket 模式、不启用 WebRTC。容器端口
  只绑定回环，不接受客户端指定端口或 URL。代理不会直接暴露 Selkies 端口；宿主机本地
  进程访问 127.0.0.1 动态端口仍需随机 Selkies Basic Auth 凭据。

### Pi Agent

Pi 官方没有 Web 服务模式，工作台界面由社区实现 `@agegr/pi-web` 提供，Agent Bridge
只依赖其公开启动契约，不 fork、不打补丁；版本钉死在包内 `pi-versions.txt`
（`@agegr/pi-web@0.22.2`，对应 `@earendil-works/pi-coding-agent@1.10.0`）。

部署依赖 **Node ≥ 22.19**。其内置终端依赖 node-pty，当前版本自带
linux-x64/arm64 预编译二进制，无需在服务器上准备编译工具链。

模型接入与能力平面分别写入 `models.json` / `settings.json` / `mcp.json`，只合并
托管条目并保留用户自有配置；API Key 与 capability 只经环境变量传递，不落盘。

该目录同时是 DSH 的 `DSH_HOME`：DSH 自身在其中创建 `profiles/`、`storages/`
与 `.credentials.yaml`。目录由 Agent Bridge 在首次启动时创建并归属该 Linux
用户，不进入 `AGENT_BRIDGE_ROOT/data`；停止或回收实例不会删除其中的 DSH 配置
与 session 数据。

工作台进入页的界面模式按钮统一为胶囊分段样式，顺序为「远程浏览器 → Web 工作台 → 网页终端」；Web 工作台右侧提供下载按钮，指向 `GET /api/v1/agent-workspace/client/download`，文件固定放在 `<AGENT_BRIDGE_ROOT>/downloads/AgentBridgeClient.exe`（默认 `/root/agent-bridge/downloads/AgentBridgeClient.exe`），未放文件时返回 404 提示。

管理员在「系统设置 › Agent 工作台」维护两层配置：

- **公共接入（全局）**：`base_url`、可用模型目录（`model_configs`）和全局默认模型
  （`default_model`）。可用模型通过「从端点获取模型列表」从 OpenAI 兼容
  `GET {base_url}/models` 自动拉取，不再手工添加或手填上下文长度；每个模型只可编辑
  单次输出上限和图片输入。调用的管理接口为 `POST /api/v1/agent-workspace/runtime-config/models`
  （`/api/v1/dsh/runtime-config/models` 为等价别名），请求可临时提供本次拉取用
  `api_key`，只用于该次请求，不保存、不写日志。Base URL 不允许携带凭据、查询串或片段，
  日志也不记录这些内容。上下文长度按
  `context_window` / `context_length` / `max_input_tokens` / `max_model_len` 第一个正整数解析，
  缺失时依次尝试管理接口 `/api/models/details`（保留 Base URL 的路径前缀）与单模型
  `/models/{id}`（保留 `provider/model` 中的斜杠，并校验返回 ID 匹配），兜底查询受 30 秒
  总时限与 20 次单模型请求上限约束，仍拿不到则为 0（不声明，交回 DSH/Pi 内置目录）；
  图片输入从输入模态（`modalities.input` 或 `text->image` 的箭头左侧）自动判断，拿不到时保留原设置。
  表单清空 Base URL 时显式回落到公共模型连接（原公共模型配置）的 Base URL，拉取结果会回显实际地址与来源；
  请求省略 Base URL 时则沿用已保存的运行配置。
  同一配置页还可设置启动命令模板（默认 `dsh web {patch} --host 127.0.0.1 --port {port} --no-open`）和空闲
  回收阈值（分钟，默认 720 = 12 小时；升级不会覆盖已显式保存的值）。`base_url`
  留空时回落为系统「公共模型连接」（原公共模型配置）的 Base URL；`--no-open` 关闭 DSH 的浏览器
  自启（工作台经站内反向代理访问）。空闲回收严格按最后一次实际访问/操作时间
  （`last_access_at`）判断，进入工作台、反向代理访问与保活查询都会刷新。
  个人工作台同一能力平面重复进入时复用有效的 MCP capability；capability
  失效或 Agent Bridge 重启后重新进入，会重启 DSH 以加载新的 MCP patch。
- **LiteLLM 模型目录自动同步**：开启 `model_sync_enabled`（默认关闭）后，调度器按
  `model_sync_interval_minutes`（默认 10，1–1440）定时调用 `GET {base_url}/v1/models`
  与 `GET {origin}/model/info`，用专用 `model_sync_api_key`（只写不回显，响应只返回
  `model_sync_api_key_set`，可用 `clear_model_sync_api_key` 清除）认证，自动增删
  `model_configs`，无需管理员手动「获取模型 + 保存」。Base URL 解析与工作台一致
  （`base_url` 留空回落公共模型连接）；没有 Base URL 时跳过并记录 `last_error`。
  已有模型的上下文长度、单次输出上限与图片设置保持不变；新模型的输出上限未给出时
  按 `min(输出上限, 65536)`，否则 `clamp(floor(context_window × 0.125), 16384, 65536)`；
  `/model/info` 失败只告警降级为 `/v1/models` 的字段。主列表失败保持现有目录与默认模型，
  空列表按有效结果清空目录。目录变更后失效的全局默认模型回落到上下文最大的模型
  （并列取靠前、空目录清空），失效的小组默认模型清空。同步只影响下次启动的
  DSH/Pi/终端/ACP，不重启运行中的实例。`GET /api/v1/agent-workspace/runtime-config`
  返回 `model_sync_last_run_at` / `model_sync_last_success_at` / `model_sync_last_error` /
  `model_sync_last_summary`；管理员可用
  `POST /api/v1/agent-workspace/runtime-config/models/sync`（别名
  `/api/v1/dsh/runtime-config/models/sync`）立即同步。管理页「立即同步」使用已保存配置：
  若运行配置表单有未保存修改（如刚填写的专用 Key 或 Base URL），会先自动保存运行配置
  （包含编辑令牌刷新与 `model_sync_api_key_set` 状态更新），保存失败则中止同步并显示保存错误。
  同步路径不覆盖已有模型的人工配置，
  也不受手动保存「默认模型必须在列表/被小组引用不能删」的校验约束。已知限制：虚拟 key
  与更多 LiteLLM 版本语义未做端到端验证；`/model/info` 不可用时图片能力回落为关闭。
- **组级配置**：`linux_user`（小组映射的 Linux 用户，默认取小组标识）、
  `default_model`（必须取自全局可用模型列表）与敏感的 `api_key`（只写不回显）。
  小组默认模型优先。小组留空时使用全局默认模型，两处都留空时由 Agent 决定。
  删除还被小组引用的模型前，先更改小组默认模型。
- **AI Vision 接入（全局）**：启用并填写 `ai_vision_url`、登录邮箱、登录密码（只写不回显，
  响应只返回 `ai_vision_password_set`，用 `clear_ai_vision_password` 清除）、可选空间 ID 覆盖
  与采集模式（`full` / `privacy`）。默认不填空间 ID：首次接入会按工作台归属用户自动查找
  同名 AI Vision 空间（`Agent Bridge · <归属用户>`，个人工作台按业务用户、共享工作台按
  Linux 用户），不存在则自动新建并复用，空间 ID 记入 0600 本地标记；显式填写时沿用指定
  空间。启用后，Pi / DSH 的 Web 工作台、终端与工作流 ACP 启动前会按需执行官方
  `aiv connect pi|dsh`：宿主机需为目标 Linux 用户预装 `aiv` CLI（PATH 或 `~/.local/bin`，
  也可用 `AGENT_BRIDGE_AIVISION_BIN` 指定路径），账号登录态保存在该用户 HOME 的
  `~/.aivision/config.json`。接入按配置指纹幂等（平台 URL、账号密码摘要、空间模式与解析到
  的空间 ID、采集模式、DSH profile 与 `aiv` 版本）：首次、配置变化或本地登记缺失时才重新
  登录并接入，已接入且未变化时每次启动只做本地检查，不重复下载/安装；失败只记日志不阻塞
  启动，下次启动重试。清空 URL 或关闭启用后，下次启动会移除托管的原生登记（Pi settings
  包条目与 `observ-pi.json`；DSH 托管 `cordis.patch.yml` 块与
  `dsh plugin remove observ-dsh`），保留其他用户配置与远端空间。

在「可用模型」里勾选对应模型的「支持图片」，例如只给同一网关下的视觉模型勾选。
拉取后的模型清单可删除不需要的条目，但仍被小组默认模型引用的模型必须先改小组默认才能删除。
保存后，下次启动 DSH 或 Pi 的 Web 工作台或终端时生效。已经运行的实例不热更新。终端可通过文件侧栏上传图片，
再让 Agent 读取该文件。模型和网关都需要接受图片输入。新增模型默认关闭，升级前已有且
尚未设置的模型沿用上游能力。

从按组保存 Base URL/模型的早期版本升级时，迁移会把各组已保存的值回填到全局
公共接入（只填全局为空的字段，不覆盖新值）再删除旧列。
从共享 token 上限升级时，系统先将旧值应用到每个存量模型，保留原有的图片设置与小组默认模型。
首次保存时写入独立的逐模型设置，不需要手动抄录旧值。

启动时 Agent Bridge 把公共接入与解析后的默认模型生成为 DSH 的 `--patch` 覆盖文件
`<DSH_HOME>/agent-bridge-model.patch.yml`（`llm-pi-ai.providers.agent-bridge` 声明
Base URL、模型目录、可选的每模型 `contextWindow` / `maxTokens` 与承载密钥的环境变量名，
`agent-default-model` 指定默认模型），
随启动命令的 `{patch}` 叠加生效；API Key 只经 `AGENT_BRIDGE_DSH_API_KEY` 环境变量
传给 DSH 进程，不写入文件。DSH 0.2 起不再读取 `settings.yaml`，Agent Bridge 也不再
写它；注入前会读取 DSH 当前生效的供应商配置并只合并 `agent-bridge` 一项，用户在
DSH 中自配的其他供应商与遗留 `settings.yaml` 中的供应商都会保留。由于 DSH 不允许
在界面中修改被命令行覆盖层接管的配置，注入期间 DSH 设置页中的供应商与默认模型
为只读，需在 Agent Bridge 的 DSH 运行配置中调整。

`context_window` 与 `max_tokens` 对 DSH 与 Pi 两个工作台同时生效，按模型逐条写成
`contextWindow` / `maxTokens`（Pi 的 `models.json` 同名键），因此自定义网关上的模型也按
配置的长度计算，而不是各自 CLI 的内置假设。上下文长度不能用 DSH 的
`defaultContextWindow`：同名 shipped 模型（如 `deepseek-flash`）会被内置目录的值抢先。
取值必须是正整数——DSH 的 schema 拒绝非整数，Pi 则在任一字段 `<= 0` 时让**整份
`models.json` 失效**（连用户自有的 provider 一起丢失），因此非法值在保存配置时就被
拒绝。留空或填 0 表示不声明该键；两个字段各自独立，互不影响。

显式设置 `context_window` 时，托管模型统一采用总压缩预留
`R = max(ceil(context_window × 15%), 35000)`，目标触发点为 `context_window - R`。
例如窗口 200000 时在约 165000 tokens 触发，窗口 1000000 时在约 850000 tokens 触发。
该规则覆盖 DSH Web、终端和工作流 ACP，也覆盖 Pi Web 和终端。
工作流 ACP 的模型选择优先级保持不变。独立的 Pi Coding Agent 后端不使用这份工作台配置。填 0 沿用上游默认。
小窗口（≤35000）不再拒绝保存，仍按 35000 预留压缩预算。实测 DSH `compaction-basic`
要求 `thresholdRatio > 默认 retainRatio(0.16)` 且压力预算为正，窗口 ≤35000 时无法成立；
因此注入时会把显式窗口抬升到最小兼容值 41667 tokens（`ceil(35000 / 0.84)`），Pi 与 DSH
共用该有效窗口与 35000 预留。配置在工作台停止后重新启动时生效，运行中的实例不热更新。

DSH 按托管供应商与模型写入 `modelPolicies`，把已声明的输出上限计入总预留，
额外余量为 `max(R - max_tokens, 0)`，摘要输出上限单独设为 16384。
当输出上限超过 R 或请求临时提高输出上限时，DSH 的输出空间保护会使压缩更早触发，
并在启动配置注入阶段对已知冲突记录警告；不会静默降低管理员保存的输出上限。
覆盖层必须合并实际 preset 内的压缩器及其余插件、用户策略和 YAML 标签，不能只改
Web 和 TUI 中已禁用的顶层 `compaction-basic`。TUI 的内置 preset 在运行期注册，
通过其公开 `preset-patch` 接口注入预算。同名的用户声明 preset 仍直接合并。
读取生效配置失败或找不到压缩器时，显式窗口的启动明确失败。已有手动压缩模式
`auto: false` 保持不变。

Pi 将预留写入 `settings.json` 的
`compaction.modelOverrides["agent-bridge/<模型>"].reserveTokens`，启用自动压缩，
保留用户的近期历史预算及其他供应商设置。修改模型列表或清空窗口时移除旧托管预留。
项目级 `.pi/settings.json` 仍遵循 Pi 的上游优先级，可以覆盖工作台的设置。
可运行 `PYTHONPATH=src python scripts/verify-compaction.py --pi-root <pi-coding-agent 包目录>`，
用已安装的 DSH profile 合成器与 Pi 设置解析器验证。加 `--with-tui` 会在临时
`DSH_HOME` 安装钉版 TUI 插件并检查五个运行期 preset。验证无需调用模型。

插件首装：通用 Web 插件名单内置于包内（`src/agent_bridge/dsh/dsh-plugins.txt`，
随版本发布；每行一个 spec，如 `@scope/name@0.4.21`，支持 `#` 注释；全部钉住精确
版本以保证同一版本各部署插件集一致，升级插件即改版本号随版本部署）。DSH 0.2.2
会按插件的 `engines.dsh` / `@deepseek-ai/dsh` peerDependencies 拒绝不兼容版本，
因此名单钉在兼容 `@deepseek-ai/dsh@0.2.2-rc.5` 的最新版本（如 better-sidebar
`0.33.0`、task-board/skill-explorer `0.4.21`；更新的 `0.35.x`/`0.4.28` 要求
DSH ≥0.3.0）。插件在 **web 进程启动之前**
以目标 Linux 用户身份逐个执行 `dsh plugin --profile web add <spec>` 安装完毕
（运行中的 DSH 不会热加载 profile 变更，先启动后安装会出现首访无插件的竞态），
成功条目记入 `<DSH_HOME>/agent-bridge-plugins.txt`；已就位的条目不会重装，
失败或超出总预算的条目不阻塞启动、会在下次 runtime 启动时自动重试，从名单
移除条目不会卸载已装插件。在此之上维护依赖指纹
`<DSH_HOME>/.agent-bridge-plugin-state.json`（受管清单规范化后的 SHA-256）：
依赖未变化且上次全部安装成功时，冷启动直接跳过全部插件命令；任一插件失败或
超时不写成功指纹，下次启动重试。指纹状态按 DSH_HOME 隔离，个人与小组共享
工作台互不影响；启动日志明确区分「依赖未变化，跳过安装」与「依赖发生变化，
开始安装」并记录插件阶段耗时与 Runtime 总启动耗时。

原生依赖构建：安装前会初始化 profile 并显式声明**不构建**原生依赖
（`pnpm-workspace.yaml` 的 `allowBuilds: {node-pty: false}`，`BLOCKED_BUILDS` 随
版本维护）——pnpm 10 默认拦截依赖的 install/postinstall 脚本并留下待定告警，
而 node-pty 只随包附带 win32/darwin 预编译、Linux 必须本地 node-gyp 编译
（需要工具链与 Node headers）：默认跳过构建可保证插件名单整体装得上，依赖
node-pty 的能力（如 dsh-better-sidebar 的终端）由插件自身降级并给出提示。
内网若需要终端能力：把 node-pty 移出 `BLOCKED_BUILDS` 并预置 python3/make/g++
与匹配 Node 版本的 headers（`nodedir` 或 `~/.cache/node-gyp/<版本>/`）。

pnpm 策略与旧 profile 恢复：受管 profile 的 `pnpm-workspace.yaml` 会合并写入
`minimumReleaseAge: 0`（保留用户已有的其余键），避免 pnpm 11 默认 1440 分钟的
发布龄期校验因老 profile 旧锁文件条目在内网源缺 metadata 时失败；受管插件均钉住
精确版本。若发现当前受管 profile 目录内遗留 `.plugin-manager/run.json` 锁，
会限定清理该 profile 的 `node_modules`、`pnpm-lock.yaml` 与锁文件（不触碰
DSH_HOME 根级锁，避免误删同 DSH_HOME 其他 profile 的锁），并按命令行包含该
profile 路径且属于目标 Linux 用户的限定终止残留 pnpm 进程；`dsh plugin add` 报
`ERR_PNPM_EEXIST`（旧 profile 包目录内嵌 `node_modules`，pnpm 11 原地升级重命名
冲突）时，只在受管 profile 内清理并重试一次（重置安装标记后重装完整名单，保留
`package.json` 等用户配置）。写入成功指纹前与指纹命中路径都会校验精确版本插件
实际存在且版本一致；缺失/不一致时不写成功状态、重置标记并清理受管 profile 后
重装（按提示手工清理后下次启动会重装）。TUI 启动失败的报错会包含旧版本不兼容/
EEXIST 诊断及手工清理 `node_modules`、`pnpm-lock.yaml`、`.plugin-manager/run.json`
的步骤。Web/TUI/DSH Bots 的受管 profile 目录与策略互相隔离；其他失败仍不阻塞
启动并在下次启动自动重试。内网 npm 镜像缺包/500 属于运维侧配置，本仓库无法替代。

### DSH Bots

「DSH Bots」入口与 DSH、Pi 并列，使用 `@kadaliao/dsh-bots@0.26.1` 作为 DSH Web
的 Bot 功能层（创建 bot、bot 对话、看板、记忆等）。它复用 DSH 的全部基础设施
（启动命令、模型 `--patch`、能力平面 `--patch`、首访 token 鉴权与进程回收），
但使用独立 DSH_HOME（`<linux home>/.config/dshbot/<runtime-owner>/`，个人/小组
共享语义与 DSH 一致）、独立状态目录 `dshbot-runtimes`、端口段 `48800-48849` 和
进程标记 `AGENT_BRIDGE_DSHBOT_RUNTIME`，停止/回收与普通 DSH 工作台互不影响。
Bots 作为 DSH `web` profile 插件安装（依赖 web profile 的 `sessionController`），
安装前同样在 web 进程启动前以目标 Linux 用户执行；其插件集为通用 Web 插件名单
（排除 `@vectorize-io/hindsight-coding-agents`）+ `src/agent_bridge/dsh/dshbot-plugins.txt`。
按 #55 约定，dshbot 暂不安装 Hindsight 原生记忆插件；平台记忆工具仍可经所选
Profile 的 MCP 能力平面使用。Bots 的团队、会话与看板数据落在其独立 DSH_HOME 下。
dshbot 仅提供 Web 工作台（需在专用隔离客户端中打开，或经远程浏览器使用），不注册网页终端。

### Orca

「Orca」入口与 DSH、Pi、DSH Bots 并列。Orca 是桌面 IDE，但其 AppImage /
安装包内同时打包了静态 Web 客户端（`web-index.html` 与 `assets/`），`serve`
模式会在同一回环端口上提供静态页面与 WebSocket RPC。工作台按以下方式托管：

- **启动**：管理员在「系统设置 › Agent 工作台 › 运行与模型」配置 `orca_command`
  模板（默认 `orca-ide serve --port {port} --bind 127.0.0.1 --json`；使用
  AppImage 时可填 `/path/orca-linux.AppImage serve --port {port} --bind 127.0.0.1 --json`）。
  `{port}` 由 runtime 动态分配；`--json` 让 Orca 在就绪后打印
  `orca_server_ready` 行，runtime 从日志捕获配对入口（`pairing.url` 与
  `webClientUrl`）。不要附加 `--no-pairing` 或 `--supervise`（后者会隐藏配对
  URL）；若安装包不含静态 Web 客户端（例如仅 server 的 tarball），启动会明确
  失败。
- **数据隔离**：`ORCA_USER_DATA_PATH` / `ORCA_USER_DATA` 指向独立 0700 目录
  `<linux home>/.config/agent-bridge/orca/<runtime-owner>/`（个人按业务用户、
  共享按 Linux 用户），Orca 的项目、worktree、终端、标签页、配对设备与会话
  状态都落在该目录；进程以组映射 Linux 用户身份运行，进程标记
  `AGENT_BRIDGE_ORCA_RUNTIME` 独立于其他 Agent，停止/回收同时覆盖 Orca 脱离
  父进程的终端 daemon 与终端进程。
- **Web 代理与鉴权**：Orca Web 客户端要求浏览器持有配对设备 token 并自行完成
  WebSocket E2EE 握手，不能靠代理注入 Cookie。根导航 `/agent-workspace-orca/`
  由 adapter 返回引导页，浏览器把配对入口中的 `endpoint` 改写为
  `ws(s)://<Agent Bridge 域名>/agent-workspace-orca/ws` 后再跳转到
  `web-index.html#pairing=...`；服务端下发引导页前会剥离内部回环 endpoint（HTML
  不含 `127.0.0.1:<port>`），响应带 `X-Frame-Options: SAMEORIGIN` /
  `Content-Security-Policy: frame-ancestors 'self'` / `Referrer-Policy: no-referrer`
  / `X-Content-Type-Options: nosniff`，解析失败只显示可读错误。配对 token 保存在
  0600 runtime 状态文件与浏览器本地存储，不出现在用户态 API 响应、公开状态或失败
  日志摘要中。静态资源与 WebSocket 均复用站内代理，浏览器地址栏不暴露 Orca 动态
  端口；所有工作台 WebSocket（含 Orca 前缀路由）强制同源 Origin 校验。
- **默认 Chat 与 Agent 范围**：Orca 默认把新会话/Agent 的交互面设为 Terminal，
  且默认启用全部 TuiAgent。Agent Bridge 在每次启动 Orca 前（无论是否选择 Profile、
  个人或共享范围）都会向当前 Profile 的 `settings` 文档写入
  `agentDefaultSurface: "chat"` 和 `disabledTuiAgents`（Orca v1.4.318 全部 47 个
  TuiAgent 中除 `dsh`、`pi`、`opencode2` 外的 44 个），因此默认进入 Chat 模式，
  Agent 选择器只启用 `dsh`、`pi`、`opencode2`；`defaultTuiAgent` 与其他 Orca 设置
  保持原样（若它指向被禁用 Agent，由 Orca 自动回退到已安装且启用的 Agent）。
  托管默认使用独立状态文件 `<ORCA_DATA>/.agent-bridge/orca-defaults-state.json`
  （0600，记录注入时 `profile_id`/`store_kind` 与原值），与能力平面 `state.json`
  互不冲突；停止、空闲回收、启动失败与切换 Profile 时只恢复仍等于注入值的原值，
  运行期间用户在 Orca 设置里做的显式修改会被保留。每次启动都会重新应用托管默认，
  因此运行期间把交互面改回 Terminal 或启用其它 Agent 只在该次运行（以及停止后的
  用户设置）中保留，下次从 Agent Bridge 进入会再次回到默认 Chat 与仅启用
  `dsh`/`pi`/`opencode2`；需要永久变更默认时应修改部署端托管常量。
  Orca Web 客户端 v1.4.318 的界面默认值来自浏览器 localStorage
  （`orca.web.settings.v1`），Host Profile 的 `agentDefaultSurface` 只作用于
  Host 自己启动的会话；因此 Agent Bridge 的根导航引导页还会在跳转
  `web-index.html` 前把 `agentDefaultSurface: "chat"` 与 `disabledTuiAgents`
  合并进 localStorage，并用 `agent-bridge.orca.defaults.v1` marker 记录上次注入值：
  首次进入与当前值仍等于上次注入值时更新，用户在浏览器里显式改过的单个键保留。
  该引导页对个人/共享代理前缀都生效，是 Web 工作台实际显示默认 Chat 与仅启用
  `dsh`/`pi`/`opencode2` 的来源。
- **能力平面注入**：Orca 与 DSH/Pi 一样在入口页选择能力平面，进入或切换 Profile
  会按需重启 Orca。Agent Bridge 在 Orca 停止时按修订号/哈希语义写入
  `profile-state.db`（遗留 `orca-data.json` 写 JSON；保留用户已有 Orca 设置），
  只托管 `pi`、`dsh`、`opencode` 三个 harness 的环境键，并在状态文件中记录注入时
  的 `profile_id` 与 `store_kind`，恢复时精确回写原 Profile（不受运行期间切换
  Orca active profile 影响）：
  - Pi：`PI_CODING_AGENT_DIR` 指向持久镜像目录
    `<ORCA_DATA>/.agent-bridge/pi-agent`，镜像用户真实 Pi 配置/会话/扩展并合并
    `mcp.json` 的 `agent-bridge` server；
  - DSH：`agentDefaultEnv.dsh.DSH_HOME` 与 Orca 进程环境 `DSH_HOME` 指向持久镜像
    目录 `<ORCA_DATA>/.agent-bridge/dsh-home`，在 `cordis.patch.yml` 追加 0600
    托管 MCP 行；DSH TUI 与 Orca DSH Native Chat（ACP）都加载该 home patch，
    不再改写用户的 `agentCmdOverrides.dsh`；启用能力平面前已创建的 DSH Native Chat
    会保留原 `DSH_HOME` 路径而不会自动注入，新建会话生效；
  - OpenCode：`OPENCODE_CONFIG` 指向合并后的托管配置（支持用户 `.jsonc` 注释/
    尾逗号，非法配置明确报错而不是静默清空），同时把 `XDG_STATE_HOME` 隔离到本次
    runtime 的 capability 目录，避免 OpenCode 2.x 后台服务在同组共享 Linux HOME
    下复用他人服务。
  capability token 由 Orca 进程环境 `AGENT_BRIDGE_ORCA_CAPABILITY` 传给子进程，
  不写入设置库或 Pi/OpenCode 配置。停止、回收或清空能力平面时恢复原设置、移除
  Pi/DSH 镜像中的注入条目并保留镜像空壳，使 Orca 固化在 Native Chat 会话记录中的
  配置目录仍可用；OpenCode 隔离状态目录随能力平面清理。进程未确认退出时不会
  回写设置库。用户配置源路径必须逐段无软链、位于所属 Linux 用户 home 内且归属该
  用户，绝不对用户源目录执行 root chmod/chown；SQLite 主库与 `-wal`/`-shm`/
  `-journal` 均拒绝软链并以 `O_NOFOLLOW` 文件描述符收紧权限。模型接入仍沿用
  Orca 自身配置。
- **仅 Web**：Orca 不注册 `TERMINAL_ADAPTERS`，终端模式请求返回明确校验错误；可选择
  「远程浏览器」或按统一 UA 守门在专用隔离客户端中打开 Web 工作台（普通浏览器可复制
  一次性直达链接）：
  服务端按所选 Profile/范围启动或复用 Orca runtime（应用能力平面注入），容器内 Chromium
  经一次性引导票据登录并打开 `/agent-workspace-orca/` 或 `/agent-workspace-orca-shared/`。
- **引导页字段说明**：Orca 根引导页为了让已登录浏览器改写配对入口并完成 WebSocket E2EE
  握手，会在登录 Cookie 鉴权后的 HTML 中下发配对 offer 的 `deviceToken`/`publicKeyB64`
  等字段（剥离内部回环 `endpoint` 与裸 `orca://pair?code=` 地址）；状态文件仍为 0600，
  这些字段只面向已登录用户，不应被视为完全不进入浏览器响应。
- **配对链接复用边界**：Orca 每次启动打印的配对链接在 runtime 存活期间可重复用于
  多个浏览器（`orca pair --rotate` 才替换未使用 offer，已配对客户端保持访问），
  共享工作台成员复用同一静态链接；多浏览器同时真实 E2EE 配对未端到端验证，如遇
  配对异常可停止并重新进入工作台获取新链接。

### DSH Workspace 与能力平面

「DSH 工作台」页面先选择**工作空间范围**——个人（默认）或小组，再选择能力
平面后点「进入 DSH」，会在**新标签页**打开伪全屏工作台 `/workspace/live`；
浏览器地址始终是 Agent Bridge，不暴露 DSH 端口。页面列出当前工作台状态
（运行中/未运行、Linux 用户、当前能力平面、空闲时长，可一键停止；停止小组
共享工作台会影响同组成员，操作前有明确提示）。浏览器用 localStorage 记住
上次的选择 `{agent, scope, profileKey}`（首次默认 personal），只记忆选择、不因打开
页面自动启动 Runtime。侧栏「Agent 工作台」右侧的方形快捷按钮复用这份记忆：点击
直接在新标签页进入上次的 Coding Agent；没有历史选择时按钮禁用并提示「暂无历史
选择」，首次使用仍从选择页开始。快捷入口不写死界面模式，由 `/workspace/live`
读取当前 `/agents` 可用性后按远程浏览器优先、不可用回退网页终端（仍不可用则展示
明确错误）落定。

**小组共享工作台**：同一 Linux 用户下全部业务用户复用**同一个** DSH Web
进程、端口与 `DSH_HOME`（session/记忆/工作区状态全组共享），相当于多个浏览
器窗口访问同一个 DSH Web。共享 Runtime 启动前由首位进入的成员选择能力平面
（该选择成为本次共享 Runtime 的 active profile）；已运行时后续成员直接进入
现有 Runtime、能力平面锁定只读，不会因平面不同并行启动第二个进程；空闲回收
或显式停止后，下次进入重新允许选择。共享工作台的 MCP 注入使用 **runtime 级
稳定 capability**（绑定 Linux 用户 + active profile，不设独立过期、随 Runtime
生命周期撤销/重建，共享 MCP 调用以共享 runtime/Linux 用户身份审计）：后续成员
进入只校验 active profile 权限，不改写注入配置；Agent Bridge 重启时存活的共享
实例会被安全停止（capability 不跨进程复用），下次进入按原 active profile 重新
启动并重建注入；个人工作台的 capability 与共享的互不影响。任一成员的访问都刷新
共享 Runtime 的空闲时间；目标只能由当前业务用户所属小组映射的 Linux 用户
推导，无法访问他人小组的共享 Runtime。共享 Runtime 正在注入能力平面时，
无该平面权限的成员会被拒绝进入。

反向代理 `/agent-workspace/**`（个人）与 `/agent-workspace-shared/**`（小组）
复用 dashboard 代理的流式转发骨架，支持 HTTP、WebSocket 与 SSE 长连接；
Host/Origin 指向目标，`Location` 重写回各自前缀。代理目标只能来自当前登录
业务用户已登记的 runtime，不接受 URL 指定端口；代理命中即刷新空闲时间，
未运行时自动按需启动。

DSH 前端（DSH 0.2.2 渲染 `<base href="./">`，旧版或部分插件仍用根绝对路径）
会请求资源、插件模块、`/api/**` 与实时通道（`/api/remote.mux`）；前缀外的请求由
代理按 Referer（HTTP）与同源 Origin（WebSocket）认领给对应 `(agent, scope)` 的
工作台（Referer 带哪个前缀就是哪个 agent/scope；嵌套文档的子资源按“最近认领该
路径的 agent/scope”继续归属），`/api/v1/**`、`/agent-bridge/**` 等平台自身路径
不受影响；上游 `Origin` 改写为目标 origin，会话 Cookie 保持 `Path=/`，使前缀外
的请求与 WS 握手同样携带会话。

DSH 的首次访问必须携带启动 token（``GET /?token=…`` 换取会话 Cookie，否则返回
"authentication required"）：代理在服务端完成这次换取——每次根导航都用捕获的
token 换取新鲜会话 Cookie（DSH 的 303 在服务端消化），浏览器直接拿到页面与
Cookie，token 不出现在地址栏。DSH 会话 Cookie 由 DSH 进程内密钥签名，runtime
重启后旧 Cookie 必然失效，因此代理不依据“浏览器已带 Cookie”跳过换取。

能力平面（Agent Bridge Profile）是 Workspace/会话级选择，**可以跳过**（此时不
注入任何 MCP）：授权时服务端校验该 Profile 对当前用户的可见性，签发绑定
(用户, Profile, 归属组) 的 24 小时短期 capability，并生成 DSH 的 loader patch
覆盖文件（`<DSH_HOME>/agent-bridge-mcp.patch.yml`，插入 `dsh-mcp-client`
streamable-http 实例并携带 Profile 与 capability 头），通过启动命令的
`{patch}` 占位符以 `--patch` 注入。DSH 作为 MCP client 携带 capability 请求
`/mcp`，服务端按既有 Profile 权限体系过滤工具并归属业务用户审计；个人范围下
切换（含退出）能力平面会回收重启实例，重复进入同一平面只刷新 capability；
小组共享范围下运行期间平面锁定为 active profile，各进入成员获得绑定自己身份
的 capability（平面即 active profile），停止后重选。

## 模型评估运行时

「系统设置 › 模型评估」只支持本地 Docker，不会向 Agent Bridge 主 Python 环境安装 OpenCompass。评估按五个能力维度组织：通用知识（C-Eval、MMLU-Pro）、数学（GSM8K）、指令遵循（IFEval）、代码（HumanEval、MBPP）和 Agent（SWE-bench Lite）。页面可设置“每个数据集最多题数”（默认 64、范围 1–1000），并选择固定前 N 条或带 seed 的随机抽样；所有勾选数据集按相同上限执行，SWE-bench 中对应最多任务数。评估详情提供五维雷达图：同维度的已选测试集按百分比分数等权平均，未选维度或未产生有效分数的已选测试集均按 0 分计。

部署机需要预先构建或导入两份镜像。OpenCompass、HumanEval 与 MBPP 数据在构建时打入镜像，运行时不下载、不挂载 OpenCompass cache：

```bash
docker build -t agent-bridge-opencompass-runner:latest docker/model-evaluation/opencompass
docker build -t agent-bridge-agent-worker:latest docker/model-evaluation/agent-worker

export AGENT_BRIDGE_EVAL_OPENCOMPASS_IMAGE=agent-bridge-opencompass-runner:latest
export AGENT_BRIDGE_EVAL_AGENT_WORKER_IMAGE=agent-bridge-agent-worker:latest
```

镜像构建前需按 [docker/model-evaluation/README.md](docker/model-evaluation/README.md) 放入固定版本的 OpenCompass、HumanEval 与 MBPP 数据。SWE-bench manifest 默认从 `AGENT_BRIDGE_ROOT/data/model-evaluation/swebench-manifest.json` 以只读方式挂入 `agent-worker`；也可通过 `AGENT_BRIDGE_EVAL_SWEBENCH_MANIFEST` 指定宿主机绝对路径。修改 manifest 无需重编 worker 镜像。各 task 对应的 testbed 镜像仍须提前导入本机 Docker。Docker daemon 或任一指定镜像缺失时，模型评估功能会直接显示为不可用，不创建任务。

普通题集在一次性 `opencompass-runner` 容器中执行；HumanEval/MBPP 的每个 case 会启动无网络、无 API Key 的独立代码沙箱；SWE-bench 按任务启动独立 testbed。HumanEval/MBPP 代码生成阶段单次模型补全请求超时 300 秒，单题生成失败只记录该题的 `generation_error` 并按失败计分，不会中止整批评估。SWE Agent 单次模型请求最多 6 分钟、最多 40 轮，单条命令最多 3 分钟、最终验收最多 15 分钟；当前不设置单题总时长上限。API Key 只作为容器运行时环境变量传递，不保存到 SQLite、运行请求文件或日志。

评估执行目录以 bind mount 挂入容器；Linux 会按宿主 uid 校验写权限，因此启动容器前会把挂载根目录放开为 1777（含 sticky 位），镜像内的非 root 用户才能创建 `output` 等产物目录。容器异常退出时，失败信息会附带对应日志（`runner.log` / `generation.log`）的尾部内容；完整日志保留在 `AGENT_BRIDGE_ROOT/run/model-evaluations/<run_id>/executions/<runner>/` 下。

若公共模型配置的 Base URL 指向宿主机的 `localhost`，容器默认会改用 `host.docker.internal`；Linux 部署可通过 `AGENT_BRIDGE_EVAL_DOCKER_HOST` 指向可从容器访问的宿主机地址或网关。没有可访问的 Docker 环境或指定镜像时，不存在 venv/CLI 后备，评估功能直接不可用。

## Profile 接入与 Claude 后端升级

在 Agent 工作台中选择能力平面并启动 DSH、DSH Bots、Pi 或 Orca。Understand Anything 技能安装至项目 `.agents/skills/`（旧 `.claude/skills/` 仅作为已有资源读取兼容），可用性 API 使用通用的 `agent_available` 字段。后台 Agent 和 Understand Anything 使用系统默认后端，工作流使用节点配置的后端。全新安装的默认后端为 DSH；运行前需完成组级模型接入和 Linux 身份配置，缺少配置时会明确报错。

Claude / Claude Code 执行后端和 SDK 已移除。升级读取旧 `server.toml` 时会隔离 `agents.claude`（包括以其他 slug 指定 `type = "claude"` 的旧条目），并在配置 API 与管理页提供迁移提示；原文件不会自动改写。旧的 `default = "claude"` 保留为停用状态，默认执行明确拒绝，不会自动换用其他后端。管理员必须在 Coding Agent 运行配置中明确选择 DSH、Pi、Codex 或 OpenCode 并保存。新配置和新执行请求中的 `claude` 都会被拒绝。

已有工作流节点绑定 `claude` 时，定义和历史运行仍可查看；保存、导入和执行预检会提示后端已停用。请逐项修改节点后端，再显式恢复任务调度。历史运行、事件、旧 transcript 和 claude-mem 数据继续保留。Hindsight 记忆接入由 [Issue #38](https://github.com/KyyNor/agent-bridge/issues/38) 跟踪，配置见下方「记忆后端」。

旧 `profile use` / `profile sync` 已停止写入 Claude MCP、Hook 与说明块。`profile unuse` 仍会列出当前项目和用户级旧接入，交互选择后只清理 Agent Bridge 托管配置，保留用户自己的 MCP server、Hook、文档及历史记忆数据。非交互卸载可使用 `--scope project|user --yes`。既有记忆 Hook 接收和查询接口保留兼容。

```bash
uv run agent-bridge profile list
uv run agent-bridge profile show safe-readonly
uv run agent-bridge profile unuse
uv run agent-bridge profile pins refresh safe-readonly
```

## 记忆后端

「系统设置 › 记忆」可在 claude-mem 与独立部署的 Hindsight 之间选择记忆后端。
Hindsight 需填写 API URL 和可选的上游 API Token，保存后可测试连接；服务必须能从
Agent Bridge 服务器访问。连接配置保存于 `data/memory/backend.json`（0600），API
响应只返回凭据是否已配置。空凭据仅适用于已由部署网络隔离的无鉴权服务。

记忆区块、Profile 绑定和归属组规则保持一致。每个区块首次使用 Hindsight 时绑定一个
随机且持久的 bank ID，不根据 cwd 选 bank。同一 Profile 的 Pi Web、Pi 终端、DSH Web
和 DSH 终端共享该 bank。进入时必须选择已启用记忆的 Profile；不选或未绑定时不采集，
也不注册原生记忆工具。运行中撤销绑定或变更归属后，网关立即拒绝读写。DSH Bots
工作台按 #55 约定不安装 Hindsight 原生插件，不参与原生记忆采集。

四个入口（Pi Web、Pi 终端、DSH Web、DSH 终端）在启动前以目标 Linux 身份安装官方
`@vectorize-io/hindsight-coding-agents@0.8.7`，需要 Node.js/npm 及 npm registry 网络。
Pi 使用隔离目录的 `settings.json` extension。DSH 的 web/tui 静态插件清单均包含同一
记忆包，无论是否启用记忆都按通用首装机制安装；关闭时通过托管 `disabled` 配置阻止
工具注册和会话采集。Pi 和 DSH 共用该 npm 包，分别加载 `dist/pi.js` 和 `dist/dsh.js`。
不另配 Hindsight MCP。插件自动保存会话，默认轻量 recall，可通过原生 reflect 工具
按需综合；自动更新、Git 导入、代码扫描和自动 seed 默认关闭。
插件使用独立 `HINDSIGHT_CONFIG`；capability 只经环境变量传递，所有 HTTP 读写经
平台网关校验 capability、现行 Profile 绑定和归属组，并限制为对应 bank 的必要操作。
上游管理凭据留在平台，不交给客户端。

后端和连接配置在实例下次启动生效；运行中的共享实例保持原 Profile 锁定及启动配置。
切换后端保留旧 claude-mem 数据，不迁移、不自动回退。Hindsight 控制台独立部署；平台
通过现有检索/时间线展示记忆，不代理其全库管理控制台。删除平台区块会撤销访问并清理
本地数据，上游 bank 保留，由部署管理员按数据保留策略清理。

## 测试与质量检查

推荐从仓库根目录执行：

```bash
./scripts/test.sh fast -q
./scripts/test.sh full -q
# 需要真实外部服务/CLI/本地进程时再运行：
./scripts/test.sh all -q
```

- `fast`：不运行 e2e、真实 CLI、进程和外部知识后端测试；前端运行单元测试。
- `full`：运行完整的自包含后端测试；前端运行测试、类型检查和生产构建。
- `all`：清除默认 marker 排除，运行包括真实 CLI、进程和外部后端在内的全部测试。
- `integration`：运行需要真实 RagFlow/Weknora 的集成测试。

`full` 和 `all` 都会先运行 Ruff 基础静态检查。CI 在全新 checkout 中执行 `full`，随后构建 wheel、安装到隔离环境并验证管理后台静态文件已经打包。

前端单独开发：

```bash
cd frontend/capabilities
npm run dev
npm test
npm run typecheck
npm run build
npm run check
```

Vite 产物写入 `src/agent_bridge/static/capabilities/`。该目录不提交到 Git；发布 wheel 前必须先执行 `npm ci && npm run build`。管理后台使用 Vue Router 的 History 路由：部署入口为 `/agent-bridge/`，服务端会将其下的深链接刷新回退到同一前端入口；第一方 HTTP API 统一位于 `/api/v1/`，`/mcp` 与 `/health` 保持独立入口。`npm run dev` 同样可通过 `/agent-bridge/` 验证客户端路由。

CodeGraph 不提供 SQLite 文本索引降级。CLI 缺失、索引未建立或查询失败时，API 会明确返回后端不可用；安装 CLI 后需要重新同步受影响仓库。

## 系统设置中心

维护管理员可从侧栏「系统设置」进入 `/settings` 二级导航设置中心：

- 基础：概览（状态摘要与模块入口）、通用与安全（管理员访问密码、管理员会话、`server.toml` 只读说明）；
- 模型与运行：模型与接入（公共模型连接、Coding Agent 运行配置）、Agent 工作台（运行与模型、AI Vision、远程浏览器、组级配置、依赖版本）；
- 知识与数据：知识与检索（文档知识后端、产物检索缓存、代码仓库分类）、记忆、调度与任务、数据保留；
- 网关与权限：能力网关（顶层 MCP 工具、MCP 超时）、用户与权限（沿用 `/access-control` 页面并统一为维护管理员术语）。

旧地址 `/system-config` 重定向到 `/settings`，`/access-control` 与 `/access-control/groups` 重定向到 `/settings/users`（小组页）。设置页提供全局配置搜索（按 `/` 聚焦，直达模块、Tab 与字段锚点）、未保存变更的离开确认、底部粘性保存栏与危险操作确认；窄屏下主导航可折叠、设置子页导航可横向滚动。Phase 1 仍由各页面提交现有整行 `POST /api/v1/sync-config`，保存时从已加载的完整行合并当前页面字段以保留其他页面原值；`/sync-config` 部分保存、按模块独立编辑令牌与 `server.toml` 只读摘要 API 留待 Phase 2。

## 数据与配置

默认数据根目录是 `/root/agent-bridge`，可通过 `AGENT_BRIDGE_ROOT` 覆盖：

```text
/root/agent-bridge/
├── config/
├── data/
├── logs/
├── repos/
└── run/
```

服务配置位于 `config/server.toml`，数据库和运行数据位于 `data/`。主业务库为 `data/agent-bridge.db`，高频工具调用与 Agent 运行审计独立保存到 `data/agent-bridge-logs.db`；升级时会安全复制历史 `wiki.db` 到新的主库文件名。日志默认写入 `logs/agent-bridge.log`。升级后的首次启动会为任务队列和日志聚合构建查询索引，数据量较大时该过程可能耗时数分钟，属一次性成本。

历史数据由统一的数据生命周期任务治理（系统配置页「数据生命周期」：详情保留天数 `retention_detail_days` 默认 20、历史保留天数 `retention_history_days` 默认 60、每日清理时间 `retention_cleanup_time` 默认 22:00，按部署机器本地时间执行）。每天在清理时间执行一次：详情窗口内的运行详情、工具调用请求/响应、Agent 运行目录与脚本运行目录完整保留；超过详情窗口清理大字段只留轻量摘要（状态、耗时、错误、审计摘要）；超过历史窗口删除整行，工作流节点运行/运行产物关联与模型评测执行随外键级联，历史工作流产物（`is_current = 0` 且未被仍保留的 run 经 `workflow_run_artifacts` 复用引用的）按窗口清理而当前产物永久保留，`workflow_run_logs` 超过详情窗口直接删除，`sync_jobs`/`codegraph_sync_runs` 与过期导入预览按 60 天/到期清理。业务台账、知识库与文档、用户权限、Script/Skill/Workflow 定义、`workflow_tasks` 不做时间清理。运行中/待处理的活动任务（`status` 为 `running`/`pending` 的 agent run、工作流 run 与模型评测）不做 TTL 删除，长跑任务的运行目录因此始终受保护；脚本运行在结束后才写入 `script_runs` 行（不存在 `running` 行），`run/scripts` 下的 `script_run_*` 目录按目录 mtime 超过详情窗口（默认 20 天）回收，脚本执行超时上限远小于该窗口，运行中的目录因 mtime 较新而不会被删除。脚本目录清理只处理名称匹配 `script_run_` 前缀的真实目录（跳过软链与越界路径），日志只输出聚合计数与少量抽样。日常任务只分批 DELETE 加 `wal_checkpoint`、不 VACUUM；首次升级到该版本时按 `2026_09_data_retention_v1` marker 自动执行一次历史清理与各库 VACUUM（台账库仅在 freelist 偏高时），**该迁移在应用就绪前阻塞执行**（大库 VACUUM 期间服务暂不可用，避免与业务 SQLite 请求争锁），分阶段记录进度、中断后下次启动重跑未完成阶段。旧的「运行日志保留天数」独立清理机制已退役，显式设置过的保留期会在首次升级时迁移为对应历史保留天数。

Web 入口使用内部总账户系统签发的短期 JWT：浏览器访问
`/api/v1/auth/sso/callback?token=<JWT>&next=/` 后，后端校验 `server.toml` 的
`[identity]` 配置并写入 HttpOnly Cookie。前端不读取用户身份，也不自行添加鉴权 Header。
Agent Bridge CLI 和由 CLI 启动的 MCP/Agent 调用使用当前 Linux 用户名，通过内网可信的
`X-Agent-Bridge-User` Header 传给后端；该 Header 入口可用
`identity.allow_cli_header = false` 关闭。无 Cookie 且无受信 Header 的请求返回 401。

浏览器侧另提供全局管理员密码入口：无论当前是裸访问还是已经持有 SSO Cookie，都可以从页面左下角输入密码进入管理员模式。系统尚未设置密码时，第一次成功提交会直接完成初始化；密码只以 PBKDF2-SHA256 哈希保存到主业务库，浏览器获得有效期 12 小时的 HttpOnly 管理员 Cookie。管理员模式复用 `server.toml` 中的维护管理员身份，可跨组查看和维护全部数据，但不会改变资源已有的 `owner_group_key` 或 `visibility`。可通过 `GET /api/v1/auth/admin/status`、`POST/DELETE /api/v1/auth/admin/session` 管理提权会话；系统设置 › 通用与安全通过 `PUT /api/v1/auth/admin/password` 修改密码，改密会立即使所有旧管理员 Cookie 失效。首次设置属于内网部署初始化动作，不额外引入验证码、互联网限流或页面路由鉴权。

系统在业务库分别维护用户目录、小组目录和“用户 ID → 单一小组”的归属关系。用户可以暂未分配小组；换组或取消归属只更新该关系，不删除用户。普通用户只能修改本小组资源；同组用户可以互相读取和修改。共享白名单资源可标记为 `shared`，此时其他小组只能读取和使用，不能修改、删除或变更共享状态。管理员可通过 `/api/v1/access/users`、`/api/v1/access/groups` 和 `/api/v1/access/memberships` 接口维护目录和归属，并保留跨组故障处理旁路。删除含成员的小组会被拒绝，需先处理成员归属。升级前已有映射会回填为用户目录记录；无法确认归属的数据保持组内范围并仅允许维护管理员修复，不会自动扩大为共享。`GET /api/v1/access/me` 返回当前用户显示名（`user_name`，来自 SSO claim 或 CLI Header，缺省回退用户 ID）与所属小组；`GET /api/v1/access/group-names` 提供登录即可读的 `group_key → 组中文名` 目录，前端各资源列表用它展示归属小组中文名。

知识库、MCP/OpenAPI 服务、代码仓库、业务台账和工作流产物接受 `visibility=group|shared`，默认 `group`。知识库除创建时选择范围外，归属组和管理员可随时通过 `PUT /api/v1/kbs/{slug}/visibility` 在组内与共享之间切换（沿用 defaults 编辑令牌做并发护栏）；工作流产物可在详情中逐项切换共享范围；定义、任务、运行过程和日志不会随产物共享。后端在列表、详情、编辑、删除、工具执行、查询、导出、事件流和 Dashboard 代理入口统一检查资源归属；能力 Profile、记忆块及其绑定保持组内可见，Profile 的 allow 列表与小组可见范围取交集，也可以引用其他组显式共享的资源。用户后来换组不会迁移既有资源，资源仍由创建时的归属组维护。

工作流手工运行要求调用者对定义有组内写权限；定时运行使用工作流自身的归属组，不使用维护管理员旁路。运行期间 Agent MCP 和脚本 helper 会携带服务端签发的短期 capability，并与 Profile、workflow 和 run ID 一起校验；单独伪造这些 Header 不能领取或修改其他组任务。运行产生的工具日志、Agent 记录和产物始终归父工作流 run 所属组。

工作流编辑器对归属组用户开放：列表、详情、脚本/技能/能力平面引用都按登录身份读取，节点后端下拉改由 `GET /api/v1/agent-runtime/backends` 提供，只返回默认后端与各后端的 slug、展示名、能力和思考力度，不含各后端的命令与模型配置。`GET /api/v1/agent-runtime/config` 仍只对维护管理员开放，仅供系统设置页面使用；保存、运行、停止、删除等写入按工作流的 `owner_group_key` 判定组内写权限。

节点配置面板支持修改节点 ID，并同步更新连线、条件与提示词、输出路径/标题、嵌套脚本参数中的引用；总结型工作流的系统输出节点 ID 锁定。删除节点前会列出需要清理引用的节点与字段路径，确认后统一清理。节点 ID 参与执行语义判定，重命名会影响历史结果的增量复用。

业务台账保存于 `data/agent-bridge-ledgers.db`。每个台账最多 100 个字段、200,000 行记录；服务启动后异步构建内存快照，管理读写和后续的受控查询均使用同一份完整快照。共享台账允许其他组查询和导出，但定义、记录和导入操作仍只能由归属组修改。

业务台账的 Excel 导入窗口可下载当前字段定义生成的空白 `.xlsx` 模板；模板只包含字段标识表头，不会携带台账中的已有数据。

新建或编辑业务台账定义时可使用“AI 设计”：Agent 先返回可视化字段草案，管理员确认“采纳并保存”后才会写入定义；该能力不会由 Agent 直接新增、修改或删除记录。

能力平面通过 `business_ledger` 资源规则显式授权业务台账。获授权的 Agent 使用顶级 MCP 工具 `query_business_ledger` 查询；所有字段默认支持精确匹配和排序，文本字段可额外开启字面包含检索，数字、日期与日期时间字段默认支持大于、小于、大于等于、小于等于和范围筛选。排序可按多个字段依次传入；台账、字段和查询方式自动注入 Profile，上下文外的台账不可发现也不可查询。

Agent 运行记录采用 SQLite 与运行目录混合存储：`data/agent-bridge-logs.db` 保存 `agent_runs` 摘要、固化的数据组、终态结果和规范化事件；工具调用日志、统计及 Agent 运行的列表、详情、事件、SSE、payload、子 Agent 和停止操作均按运行所属组过滤，维护管理员可跨组排障。每次运行的 `messages.jsonl`、实时 `events.jsonl` 和较大的工具输入/输出保存在 `run/agent-runs/<run-key>/` 下。运行中的时间轴通过 `GET /api/v1/agent-runs/{run_key}/events/stream` SSE 接收已落盘的新事件，以 `Last-Event-ID` 断线重放；`GET /api/v1/agent-runs/{run_key}/events` 仍用于初始快照和重同步。浏览器客户端使用 fetch 流沿用同源会话 Cookie，并通过 `Last-Event-ID` 请求头续传，不直接使用原生 `EventSource`。若经反向代理部署，必须关闭 SSE 响应缓冲并将读取超时设置为大于最长 Agent run。事件时间轴展示短 payload，较大的 payload 通过 `/api/v1/agent-runs/{run_key}/payload?ref=...` 按需读取；Agent 运行详情、工作流批量执行详情、任务展开日志和运行进度复用同一组输入提示词和执行结果卡片，每张卡片均可打开详情。Markdown 在详情中正常渲染，JSON 先格式化再展示，HTML、Python、JavaScript 使用语法高亮；工具输入、输出和模型详情同样提供“查看”入口。

工作流 Agent 的 JSON 输出 Schema 按 JSON Schema Draft 07 校验和传递给 Coding Agent。已有
Draft 2020-12 Schema 中的 `$defs` 及其本地 `$ref` 会自动转换为 Draft 07 的 `definitions`；
无法无损转换的 2020-12 专属关键字会在工作流校验阶段被拒绝。

工作流的 `agent` 与 `output` 节点可分别设置 `timeout_seconds`（默认 600 秒，范围 1–86400 秒）。它是运行控制参数，不改变节点处理语义；单独调整该值不会使增量运行失去既有节点结果复用资格。工作流名称、描述、节点显示名称和 Output 节点的展示标题同样不参与增量复用或重跑判定。调整这些展示/运行控制字段会产生新的版本号并在 diff 中可见（版本历史口径），但不会触发任务重跑（执行语义口径不变）。

工作流编辑页每次进入时都会重新读取最新定义。保存请求携带独立的 `edit_version` 乐观锁；如果定义已被其他页面更新，服务端返回 `409` 并保留当前页面草稿，避免旧标签页覆盖新内容。`edit_version` 只用于并发编辑保护，与增量运行使用的 `revision_no` 无关。

编辑工作流时可以选择任务刷新策略：默认“保存并安排增量刷新”（`task_refresh_policy=auto`）会将受影响的最新完成任务标记为 `stale`；“仅保存，暂不刷新”（`task_refresh_policy=defer`）只创建新 revision，不改变任务队列、不创建运行。此时任务仍显示为 `completed`，但任务列表会通过 `needs_refresh` 标记其结果来自旧执行语义；之后可以在任务页按任务或批量调用刷新操作，再安排增量运行。`content_hash` 仍按当前定义计算，不通过伪造 hash 规避版本一致性检查。

其他管理页采用统一的 `edit_token` 乐观并发协议。代码仓库、分类、知识后端、知识库默认检索配置、能力服务、Profile 配置、脚本和 Skill 在进入编辑时会读取最新详情；保存时传回 `expected_edit_token`。系统级配置页也会携带加载时取得的令牌。若另一个标签页已先保存，服务端返回 `409`，当前页面保留草稿并提示刷新，不会用历史数据覆盖新配置。令牌是服务端根据可编辑字段生成的不透明摘要，不包含或暴露 API Key、认证头等秘密。

文档知识库详情中的「上传同步策略」按后端选择「上传后立即同步」「定时同步」或「暂不同步」。新建知识库的默认检索后端为定时同步，其余后端暂不同步。切换默认检索后端时，尚未单独设置的后端会跟随变化，已手动设置的策略继续生效。升级前的知识库沿用原策略。

PageIndex 内置后端已移除。升级到新版本首次启动时会在服务就绪前自动清理存量 PageIndex 数据：删除当前 PageIndex 后端配置、关联知识库后端目标、同步任务/状态与目录映射，清空知识库默认检索后端与 Profile 检索后端对它的引用，并安全删除 `data/backend/pageindex/` 工作区目录（拒绝跟随软链/越界/非普通条目）。知识库本身、文档、原始归档、其他后端配置与工作区均保留；历史上改过类型或复用同名 slug 的非 PageIndex 后端只修复陈旧 target 类型，不会误删当前同步数据或引用。没有后端/目标行可佐证的孤儿默认后端引用无法判定来源，不会猜测清理，需管理员手工修正。清理以 `data_retention_meta` 的 `remove_pageindex_v1` marker 守卫，重复启动幂等；磁盘目录为软链、包含非普通条目或删除失败时不写 marker，下次启动重试。旧 `server.toml` 中残留的 PageIndex 配置及顶层 `default_backend` 会被跳过并记录 warning，不会自动改写原文件；如需新增或编辑知识后端，请使用 RagFlow、Weknora 或 Mock。

管理后台上传完成后只触发设为立即同步的后端。定时任务按 `doc_sync_cron` 执行定时同步，并处理立即同步后端的待办和失败重试。暂不同步的后端保留待办和远端数据，恢复同步后继续处理。手动同步也跳过暂不同步的后端。HTTP 上传的 `later` 默认为 `true`，显式传 `false` 可立即处理已启用同步的后端。

例如，设 Weknora 为默认检索后端，并让其他后端暂不同步。API 可用 `PUT /api/v1/kbs/team-docs/sync-policy` 提交 `{"backend_sync_policies":{"weknora":"scheduled","ragflow":"paused"}}`，也可用 `POST /api/v1/kbs/team-docs/sync?backend=weknora` 立即处理 Weknora 的待办。

Bridge 每 6 小时分批向 Weknora 核对待处理和失败的文档。文档列表会显示「解析中」「解析失败」「待核对」或「已同步」。在 Weknora 手动重新解析成功后，Bridge 会更新状态。也可以在知识库的「同步」页点「立即同步」主动核对。上传返回 HTTP 500 或超时时，重试前先检查同一远端库中有无匹配当前版本的文件。

在知识库的目录视图或「全部文档」中，点击文件行的「下载」可取得当前版本原件。归属组成员和平台管理员可下载本地已归档的文件，远端同步失败时也可用。ZIP 展开后的文件可逐个下载。

知识库详情的「默认检索后端」对归属组普通用户开放编辑：后端与 Weknora Agent 选项来自登录可读的目录接口（`GET /api/v1/backends-catalog`、`GET /api/v1/backends/{slug}/agents`），不需要平台管理员权限。Agent 列表加载失败会显示明确提示并可重试；此时保存不会清空已配置的默认 Agent。

当前部署模型是内部可信 VM，不提供互联网级认证。浏览器身份来自总账户系统换取的会话 Cookie；CLI、MCP 与 Agent 进程身份来自受信的 Linux 用户名 Header。部署方必须限制监听地址、网络访问和反向代理边界，并禁止外部请求直接进入 CLI Header 信任通道。

## 目录概览

```text
src/agent_bridge/
├── api/                       # FastAPI 路由与页面入口
├── app/                       # 应用装配与兼容门面
├── capability_hub/            # 能力来源、治理、MetaMCP
├── knowledge_management/      # 文档、代码与记忆知识
├── agent_runtime/             # Coding Agent 抽象与执行
├── automation/workflows/      # 结构化 DAG 工作流
├── system_config/             # 脚本、Skill、插件调度
├── server_runtime/            # uvicorn 服务进程管理
└── storage/                   # SQLite schema 与 repositories

frontend/capabilities/         # Vue 3 管理后台
examples/workflows/            # 当前格式的工作流导入示例
tests/                         # 后端测试
```

开发约定与架构不变量见 [AGENTS.md](AGENTS.md) 和 [CLAUDE.md](CLAUDE.md)。

## 工作流示例

- `examples/workflows/fine-report-analysis/workflow.json`
- `examples/workflows/hellogithub-summary/workflow.json`

示例均使用 `agent-bridge.workflow` / `format_version=1` 导入信封，并由测试校验结构化 DAG。

## 工作流增量复用

增量执行会复用配置、运行资源和历史产物均一致的已完成节点。条件分支的实际路径依赖节点输出，预览会将该分支及其下游标为“待条件结果”；运行时仅在条件命中后决定复用或重新执行，未命中的分支不会使汇合节点失效。

## 工作流首次使用导览

工作流列表及编辑器、文档知识、能力接入、工具调试、能力平面配置、记忆区块和脚本管理均使用 Driver.js 提供简洁的首次使用导览，并提供“新手指南”按钮供随时回看。导览脚本位于 `frontend/capabilities/src/lib/onboardingTours.ts`，每个导览以稳定的 `data-tour` 锚点、独立 `key` 与 `version` 定义；用户完成、跳过状态则独立保存在主库的 `onboarding_tour_statuses`，按当前请求身份、导览 key 与版本隔离。前端仅在页面主要内容加载后自动检查；动态、空数据或无权限而未渲染的锚点会安全跳过。前端通过 `GET/PUT /api/v1/onboarding/tours/{tour_key}` 读写状态；提升导览 `version` 即会为所有用户提供新版导览，无需删除旧记录。其他页面只需新增导览定义，并把 `TourReplayButton` 与 `useOnboardingTour` 接入其已完成渲染的页面。

## 工作流任务版本演进

`task_key` 是任务的唯一身份，`task_version` 是它的版本演进线。当同一 `task_key` 出现新的 `task_version` 时：

- 尚未运行的旧版本（`pending`/`stale`）以及无需继续重试的旧版本（`failed`/`abandoned`）被标记为 `superseded`，调度器永不领取它们；
- 正在运行的旧版本（`running`）让它跑完，不被取代；
- 已成功完成（`completed`）的旧版本保留为历史产物，其产物仍按 `task_key` 聚合、按版本归档。

跨版本禁止增量复用：新版本首次执行因无同 `task_version` 的基线而全量运行（不同版本的报表内容与解析结构不同，不能复用）。`workflow_set_task`（MCP 单发/批量）与 Excel 导入确认共用同一下发入口，取代行为一致。存量库中“同 `task_key` 多个 version 都在排队”的数据会在启动迁移中自动回填为 `superseded`，每个 `task_key` 仅保留最新版本参与执行。

## 工作流自动调度并发

「系统设置 › 调度与任务 › 工作流调度」可分别设置自动调度的全局并发数（默认 4）和单个工作流并发数（默认 2）。调度器按工作流轮转分配运行槽位，既不会超过全局上限，也不会让单个工作流占用超过自身上限的槽位。`workflow_max_runs` 仍表示每个调度窗口内的自动运行次数上限，与并发配置独立。

服务重启时会将上一进程遗留的工作流运行标记为失败，关闭未完成的节点并释放精确任务租约；启动调度器前会恢复当前窗口的自动运行计数，避免概览永久显示“执行中”或在同一窗口重复调度。页面上的批量任务队列仍是前端队列，重启页面或服务后不会续跑未提交的队列项。

### Agent 节点助手

工作流编辑器的 AI 功能只生成或修改选中的 `agent` 节点。新建时先添加 Agent 节点，
再打开“AI 节点助手”；模型只填写名称、提示词及必要的输出契约。预览后应用到当前
节点，再通过工作流的正常保存操作落库。节点 ID、位置、后端、技能、权限及超时由
编辑器保留；连线和分支由用户管理。完整 DAG 生成接口和 `design_workflow` 技能已移除，
新接口为 `POST /api/v1/agent-runs/design/agent-node`，技能为 `design_agent_node`。

节点助手应用输出契约变化时，会列出直接引用该输出的节点、字段和连线条件。
当前编辑会话的画布以红色提醒标记这些节点，助手会收到上游 before/after 与受影响引用。
移除受影响引用或恢复旧输出会消除提醒；保留引用时请检查语义后点击「确认兼容」。
连线条件和脚本参数需手工调整，助手仅修改当前 Agent 节点。提醒属于当前编辑会话，刷新页面后不保留。

### 知识库文档 API

进入知识库详情，点击“API 接入”。选择「列出」「上传」或「删除」，然后点击「复制命令」。这里也可以下载当前知识库的
OpenAPI JSON，并生成或重置自己的 API Key。每个用户只有一把 Key，跨知识库通用，
访问范围和读写权限与该用户当前权限一致。完整值只在生成/重置后显示，关闭弹窗后
只显示掩码；重置使旧 Key 立即失效。数据库只保存随机 Key 的 SHA-256 摘要。

程序调用使用 `Authorization: Bearer <API Key>`，仅支持以下三个操作：

- `GET /api/v1/knowledge-api/kbs/{kb_slug}/documents?limit=50&offset=0`：分页列出文档，
  返回 `items/total/limit/offset`，每项包含 `slug/title/status/sync_status/current_version_no`。
- `POST /api/v1/knowledge-api/kbs/{kb_slug}/documents`：以 multipart 的 `file` 字段上传，
  单文件最多 32 MiB，沿用平台格式与 ZIP 展开规则。HTTP 202 和 `accepted=true` 只表示
  文档已接收，`documents` 返回文档标识，ZIP 的跳过数量在 `skipped_count` 中；后续处理
  遵循知识库同步策略，可从列表查看状态。相同内容沿用既有去重规则。
- `DELETE /api/v1/knowledge-api/kbs/{kb_slug}/documents/{doc_slug}`：从当前库移除文档，
  保留其他库关联；最后一个关联移除时沿用平台软删除规则。

Key 不作为管理接口或 MCP 的登录凭据。OpenAPI 定义由这三个实际路由生成，页面通过
登录可读的 `GET /api/v1/kbs/{kb_slug}/openapi` 获取。个人凭据管理使用登录态的
`GET /api/v1/personal-api-key` 和 `POST /api/v1/personal-api-key/reset`，只能管理本人。
常见错误：400 输入无效、401 凭据失效、403 无权限、404 资源不存在、413 文件过大、
422 参数格式错误。完整 Key 不会放进调用示例、OpenAPI 文件或浏览器持久化存储。

个人 Key 始终绑定基础登录主体（SSO 用户或受信 CLI 用户）；进入维护管理员模式不会
改变 Key 的归属或提升其权限。只有匿名维护管理员 Cookie、没有个人登录身份时，
不能查看或生成个人 Key。
