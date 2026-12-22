# Agent Bridge 开发约定

本文件适用于整个仓库。更完整的架构背景见 `CLAUDE.md`；命令与使用方式见 `README.md`。

## 开发原则

1. 应用层只编排领域服务和 adapter，不根据具体后端类型写 `isinstance` 或多段 `if/elif`。
2. 同一能力的不同实现必须通过 Protocol、adapter 和 registry 接入。新增实现时优先注册，不修改中心分发链。
3. 不通过 monkeypatch、动态 `setattr` 或修改任意异常对象传递业务状态。错误上下文使用明确类型，并通过 `raise ... from exc` 保留原因。
4. 重复出现的进程生命周期、网络传输、JSONL 解析、过滤和状态管理应提取为共享组件；保留各协议真实差异。
5. `AgentBridgeService` 是装配与兼容门面，不承载大段具体领域逻辑。新增业务进入对应领域 service。
6. Python 和 Vue 单文件应保持单一职责。文件持续增长到约 800 行时必须评估拆分；超过 1200 行原则上不再增加新职责。

## 后端与标识约束

- 通用 MCP `execute` 仅兼容平铺参数收纳和无冲突合并；在 SDK 参数解析前完成，不改对外标准 Schema。目标 Schema 校验在统一执行审计内完成，不强转、不猜测包装字段、不联网解析 Schema 引用；冲突与校验失败不得执行目标工具。

- 文档知识后端实现 `BackendAdapter`；可选能力通过独立 runtime-checkable Protocol 表达。
- MCP 服务配置响应只返回 Header 名称和掩码。逐项编辑通过 `header_updates` 保留未提交的值，`null` 删除。同步失败记录安全分类与上游状态码，禁止把原始异常、响应正文或 Header 值写入用户可见错误。上游鉴权失败与平台登录失败使用不同的 HTTP 状态。
- 能力来源实现 `CapabilitySourceAdapter` 并注册到来源 registry。
- 能力工具不维护 `tool_type` 四分类且移除「工具目录」页面：导入、同步、列表和详情不得返回或校验工具类型；执行仅校验服务已启用、工具 `status = active` 并经过资源范围与 Profile 来源授权。Profile pin 以 `(profile_key, service_key)` 唯一，pin 一个 MCP 服务即生成该服务全部 active 工具的 `pin_*` 顶层工具；自动 pin 按服务的 `metamcp_execute` 成功调用量聚合，比例模式对候选服务数向上取整。旧 `profile_pin_rules` 含 `tool_type` 的行由幂等启动迁移按服务去重，并清空 `profile_pin_settings.auto_cache_json`。
- 记忆后端通过 `knowledge_management/memory/backends.py` 的 Protocol/registry 接入。Hindsight 的区块 bank ID 必须持久且不按 cwd 派生；原生插件固定版本、独立配置，capability 只经环境传递。DSH Web/TUI 均通过各自静态插件清单始终安装 Hindsight，安装不得依赖记忆开关；关闭时以托管 disabled 配置阻止采集与工具注册。DSH Bots 工作台按 #55 约定不安装 Hindsight 原生插件、不接入 `memory.native`，普通 DSH/Pi 清单中的 Hindsight 条目保持原样。HTTP 网关必须在所有读写路径重新校验 capability、Profile 绑定、归属与 bank，并按白名单限制操作；不得向客户端传递上游管理凭据或完整 bank config。切换配置只在工作台下次启动生效，旧数据不自动迁移或静默回退。
- Coding Agent 的配置暂时要求 `slug == type`。在支持实例级差异配置之前，不创建同一 type 的多个无差异 slug。
- 面向归属组普通用户的业务页面只能依赖登录即可读的接口。工作流编辑器（含新建）的表单首屏只可调用脚本/技能/能力平面列表与 `GET /api/v1/agent-runtime/backends`——后者由 `_available_agent_backends_payload` 投影，只下发默认后端与各后端 slug/展示名/能力/思考力度；管理员专用的 `GET /api/v1/agent-runtime/config`（含各后端命令与模型配置）不得再被业务页面引用。工作流写入权限仍由 `owner_group_key` 判定，测试见 `tests/test_workflow_editor_access.py`。
- Coding Agent 后端可选 `effort` 思考力度字段，留空表示不传参、保持各 CLI 默认。各实现通过类属性 `supported_efforts` 声明自己的取值集合（Codex：minimal~xhigh；Pi：off~xhigh），由 `create_coding_agent_registry` 统一校验；OpenCode 的 variant 名由 provider 决定，`supported_efforts` 为 `None` 时不做枚举校验。保存接口必须先构建 registry 校验再写 `server.toml`，禁止把非法取值落盘导致服务重启失败。
- OpenCode 使用由 Agent Bridge 按 run 管理的 server HTTP 模式；server 启动、就绪探测、SSE framing、请求和回收集中在 `opencode_server.py`，adapter 只负责 OpenCode V1 API 事件与统一事件模型的映射，便于未来替换 V2 client。
- DSH 作为 Coding Agent 后端走标准 Agent Client Protocol：每次 run 启动独立、短生命周期的 `dsh --profile acp --patch <模型路由>` 进程（JSON-RPC over stdio），不解析 TUI 文本、不与 DSH Web Runtime 共享进程。模型路由必须经 run 目录中的 `--patch` 覆盖 `dsh-acp` 行（acp profile shipped 行钉死 deepseek-official，默认模型配置不会覆盖它）；组级模型接入与 Linux 身份由 `dsh/agent_runtime.py` 统一解析，模型接入条目与路由行写入同一份 run patch，后台 run 不依赖 Web Runtime。全新 DSH_HOME 必须预创建标准子目录（sessions/storages/change-ledger/task-board），否则 provider 注册失败；DSH 侧 LLM provider 注册可能晚于 ACP 应答开始，adapter 对 `no adapter registered` 做退避重试。`.mcp.json` 在 adapter 内转换为 ACP `session/new` 的 stdio/HTTP MCP 声明（Profile 能力平面照常经 MetaMCP 网关），不得把 Profile 规则复制进 DSH。权限请求按无人值守语义自动放行（优先 allow_* 选项，沙箱仍由 DSH 执行）；取消走 `session/cancel` + stdin EOF 优雅退出。effort 为空集合（托管供应商路由不暴露 reasoning effort，配置即拒绝）；原始 ACP update 全量进 `messages.jsonl` 供诊断。
- Mock 后端只能由显式 `type = "mock"` 使用，不得作为未知或缺失配置的静默回退。
- CodeGraph CLI/MCP 是同一正式后端的两种调用通道，统一通过 `CodeGraphBackend` 使用。
- 文档知识库上传同步策略按后端分为 `immediate` / `scheduled` / `paused`。新库未显式设置的目标随当前默认检索后端计算，默认后端为 `scheduled`、其余为 `paused`。切换默认后端时保留显式策略，存量库继承旧布尔配置。手动与定时同步跳过 `paused` 目标并保留待办；指定后端时建库、补排、领取和恢复均限定在该后端。
- 文档解析状态由 `DocumentReconciliationBackend` 提供，按文档版本、知识库和后端保存。后台每 6 小时核对解析状态，常规上传调度独立处理待办。状态核对只读远端，核对后重新确认目标仍启用，再回写或发起重试。移动产生的上传也记录发送指纹。结果不明确时，先核对实际发送的文件指纹和远端路径，唯一匹配才恢复关联。确认缺失后才能重传。有当前版本待办时，旧版上传任务不得再次发送当前版本。
- 文档原件下载允许知识库归属组和平台管理员操作。接口检查文档在请求库内的有效关联，并从本地归档返回当前版本。个人 API Key 只授权文档列表、上传和移除。
- 知识库默认检索配置的后端选项来自登录可读的 `GET /api/v1/backends-catalog` 投影（slug/backend_type/runtime_status/supports_agents，不含接入配置与密钥），Weknora Agent 列表 `GET /api/v1/backends/{slug}/agents` 登录即可读（响应已脱敏）；后端管理 payload（`GET /backends`）、agent-types 与创建 Agent 仍管理员专属。前端保存默认检索配置时，后端类型无法判定必须保留已保存的 `default_agent_id`，不得强制清空；Agent 列表加载失败要给出明确提示与重试。
- 禁止为 CodeGraph 恢复 SQLite 隐式文本索引降级；后端缺失或索引未就绪必须明确失败。
- 仓库文件读取和文件列表基于 Git 镜像，不应依赖 CodeGraph 后端。
- 工作流产物的文本检索使用 jieba 预分词与 SQLite FTS5；结构化范围条件（Profile、current/history、标签、格式和路径前缀）必须继续在 `workflow_artifacts` 主表上过滤。中文查询按分词后的关键词组合匹配，长度至少 3 的 ASCII 标识符支持前缀匹配，短 token 和带分隔符的路径/标识符保持字面匹配。
- `artifacts_search` 的结果使用公共 `DiskCacheStore` 磁盘缓存，`artifact_search_cache_ttl_hours` 默认 8 小时并可由系统配置页面调整；当前不要求因新产物写入主动失效缓存。
- 平台概览通过 `DashboardOverviewService` 聚合，使用公共 `DiskCacheStore` 缓存 4 小时；缓存键必须隔离用户、所属小组、可见资源范围和日期区间，页面手动刷新必须重建当前缓存。
- 工作流 `agent` 与 `output` 节点的 `timeout_seconds` 仅为运行控制参数；工作流名称/描述、节点显示名称和 Output 配置标题均为展示字段。调整这些字段不能改变增量复用判定或触发下游重跑。版本判定走双口径：执行语义口径（`content_hash`，剥离 name/description/timeout/title）喂重跑与 stale 判定，必须稳定不变；版本历史口径（`version_hash`，含这些字段）喂版本号递增与 diff，会随之变更并产生新 `revision_no`，但版本号递增本身不触发重跑。不要用 `revision_no` 作为并发/复用令牌，并发控制用独立的 `edit_version`。
- 工作流保存支持 `task_refresh_policy=auto|defer`：`auto` 将受影响的最新完成任务标记为 `stale`，`defer` 只创建新 revision、不改变任务队列；延期结果保持 `completed` 并通过派生的 `needs_refresh` 标记，后续必须经显式刷新操作才进入增量队列。不得通过伪造 `content_hash` 隐藏执行语义变化，运行中的任务仍受版本快照护栏保护。
- `task_key` 是工作流任务的唯一身份，`task_version` 是版本演进线。同 `task_key` 出现新 `task_version` 时，尚未运行或无需继续重试的旧版本（`pending`/`stale`/`failed`/`abandoned`）必须由下发入口（`_apply_workflow_tasks`，`workflow_set_task` 单发/批量与 Excel 导入共用）统一标为 `superseded`，调度器永不领取；`running` 旧版本让它跑完、`completed` 旧版本保留为历史产物。跨版本禁止增量复用：`select_baseline` 的 `task_version` 硬等值不得放宽，新版本首次执行必须全量。存量“同 task_key 多 version 排队”数据由 `backfill_workflow_tasks_superseded` 启动迁移幂等回填。
- Coding Agent 的结构化输出 JSON Schema 统一按 Draft 07 传递和校验；历史 2020-12 的 `$defs` 与本地 `$ref` 仅可无损改写为 `definitions`，其余无法等价转换的专属关键字必须明确拒绝，不得静默弱化校验。
- Claude 执行后端已移除。旧配置只在读取时隔离并返回 `migration_warnings`，旧默认值不得静默替换；保存和新 run 必须明确拒绝。历史运行、transcript 和 claude-mem 数据保留，记忆替换由 #38 单独处理。
- `profile use` / `profile sync` 不再安装或更新 Claude 专用 MCP、Hook 和说明块；受管 Agent 的能力平面正文写入 `AGENTS.md`。
- `profile unuse` 必须同时扫描当前项目和 user scope，交互选择卸载目标；卸载只删除对应范围的 Agent Bridge MCP、托管 Hook 和说明块，必须保留用户自有配置。
- 工作流服务启动必须回收上一进程遗留的 `running` 运行、节点和任务租约，并恢复当前调度窗口的持久化自动运行计数；手动/批量运行终态后必须刷新工作流概览聚合，前端批量队列不承诺服务重启后续跑。
- 「Agent 工作台」的通用进程托管在 `agent_bridge/agent_workspace/`：状态文件、端口分配、就绪探测、uid 切换、进程树+环境标记回收、空闲回收、`recover`/`stop_all`、capability 记账与 personal/shared runtime key 解析都与具体 Agent 无关。每种 Agent 实现 `WorkspaceAgentAdapter` 并注册到 `agent_workspace/adapters.py` 的 `ADAPTERS`，服务、路由、代理与 MetaMCP 按 `agent` 参数分发，**禁止**写中心 `if/elif`（与能力中心 `CapabilitySourceAdapter` 规范一致）。新增一种工作台 Agent 必须只新增 adapter，不修改通用 runtime、`workspace_proxy.py` 的转发骨架或前端通用组件。
- 各 Agent 的 runtime 进程标记环境变量必须**相互独立**（DSH `AGENT_BRIDGE_DSH_RUNTIME`、Pi `AGENT_BRIDGE_PI_RUNTIME`、DSH Bots `AGENT_BRIDGE_DSHBOT_RUNTIME`、Orca `AGENT_BRIDGE_ORCA_RUNTIME`），否则回收一种 Agent 时会误杀另一种的进程；命名不得以后端自身的环境前缀开头、也不得含 KEY/PASSWORD/SECRET/TOKEN（会被后端的环境清洗剥掉）。
- Pi 工作台只依赖 `@agegr/pi-web` 的公开启动契约（CLI 参数 + 环境变量），不 fork、不打补丁，版本钉死在包内 `agent_bridge/agent_workspace/pi-versions.txt`（精确版本、成对升级、护栏测试 `test_version_manifest_*`）。三条不可违背的上游约束（均为实测结论）：**鉴权禁止靠代理注入 Basic Auth**（页面请求只认 `pi_web_session` Cookie，且失败限流是全局单一计数器、成功不重置，漏发会锁死整实例），**必须拦截 `/sw.js`**（其 `scope: "/"` 的 service worker 会 `clients.claim()` 接管整个源站，含本平台 dashboard 与 DSH 工作台），**不支持 basePath**（只能走剥前缀 + 根路径认领）。工作台配置目录以 root 身份写入用户可控路径，必须经 `agent_workspace/safe_files.py`（随机名临时文件 + `O_NOFOLLOW|O_EXCL`、写入后立即 `fchmod(0600)` 再原子改名；读取拒绝软链），不得直接用 `write_text`/`read_text`——固定名临时文件可被预置软链导致 root 覆盖任意文件。API Key 与 capability 只经环境变量传递，不得落盘。
- 工作台代理的路由键是 `(agent, scope)`；新增 Agent 前缀必须同时加入 `RESERVED_PATH_PREFIXES`，且**共享前缀必须先于个人前缀匹配**（否则 `/agent-workspace-pi-shared` 会被 `/agent-workspace-pi` 抢先命中；dshbot 同理）。根路径逃逸记忆键必须包含 agent 维度，避免不同 Agent 的同名嵌套路径互相串扰。发往上游的 Cookie 收敛为该后端自己的范围（DSH/DSH Bots 的 `dsh-auth-*` 与 `dsh-*` 应用 Cookie、Pi 的 `pi_web_session` 与 `pi_*`），平台 Cookie（`agent_bridge_admin` 等）与统计 Cookie 一律不透传。DSH 系（DSH 与 DSH Bots）的根导航 token 换取与刷新必须按 agent 解析 runtime，禁止在代理中固定读取 `service.dsh`。
- DSH Web Runtime 按 `agent_bridge.dsh` 领域包演进：进程生命周期沿用 claude-mem worker 的状态文件与 SIGTERM→SIGKILL 升级语义；DSH 的子进程（bash 工具、终端、agent 会话）全部由 dsh-subprocess-local 以 `detached`（独立进程组/会话）方式启动，主进程组信号覆盖不到，停止时必须按「主进程 + 后代进程树 + 环境标记 `AGENT_BRIDGE_DSH_RUNTIME=<scope>:<runtime_key>` 命中的孤儿」完整集合发信号（枚举集中在 `dsh/process_tree.py`：Linux 走 `/proc`、其余平台走 `ps`；先收集后发信号，避免中间父进程先退出导致后代失联），不得退回只杀主进程组。uid/gid 切换只允许经 `dsh/launcher.py`（`Popen(user=, group=)`，禁止 `preexec_fn`）；一次性命令（如插件安装）同样经 launcher 的 `run_once` 降权执行。工作空间分 personal/shared 两个 scope：个人 DSH_HOME 固定为 Linux 用户 home 下 `.config/dsh/<business-user>/`，共享为 `.config/dsh/<linux-user>/`（同一 Linux 用户一个共享实例，runtime key = linux_user，共享期间能力平面锁定、不并行起第二个进程），均不得迁入 `AGENT_BRIDGE_ROOT/data`；组级 `api_key` 按敏感配置模式保存与脱敏（只返回 `api_key_set`）。每个业务用户至多一个个人实例，动态端口不通过用户态接口暴露。
- DSH Bots 工作台（`agent=dshbot`）复用 DSH 的启动命令、模型/能力平面 `--patch`、首访 token 代理与生命周期，但必须：使用独立 DSH_HOME `<linux home>/.config/dshbot/<runtime-owner>/`、独立状态目录 `dshbot-runtimes`、端口 `48800-48849`、进程标记 `AGENT_BRIDGE_DSHBOT_RUNTIME`、个人/共享代理前缀 `/agent-workspace-dshbot[-shared]/`。`@kadaliao/dsh-bots` 是 DSH **web profile** 插件（依赖 sessionController），因此 dshbot 在自己的 DSH_HOME 中仍使用 shipped `web` profile；插件集为 `read_bot_workspace_plugin_list()`（通用 Web 名单排除 `@vectorize-io/hindsight-coding-agents` + `dshbot-plugins.txt`），Bots 团队/会话/看板数据随 DSH_HOME 隔离。dshbot 仅提供 Web 工作台：不得注册 `TERMINAL_ADAPTERS`，`/agents` 返回 `supports_terminal=false`，终端模式请求返回明确校验错误；共享与个人语义、capability 记账仍由通用 runtime 承担。
- DSH 插件首装：名单内置于包内 `src/agent_bridge/dsh/dsh-plugins.txt`（每行一个 spec、必须钉住精确版本，`#` 注释；随版本发布，护栏测试见 `test_packaged_plugin_list_is_pinned`）；DSH Bots 另有 `dshbot-plugins.txt`（组合时排除 Hindsight 包）。插件版本必须兼容当前验证的 DSH `0.2.2-rc.5`（不升 0.3.0）：DSH 0.2.2 会按 `engines.dsh` / `@deepseek-ai/dsh` peerDependencies 拒绝不兼容包（例如 better-sidebar 0.34+ / task-board 0.4.22+ 要求 ≥0.3.0，因此钉在 0.33.0 / 0.4.21），不得用版本豁免绕过。插件**在 web 进程启动前**以目标 Linux 用户身份同步执行 `dsh plugin --profile web add <spec>` 装完（运行中的 DSH 不热加载 profile 变更，先启动后安装即首访竞态），成功条目记入 `<DSH_HOME>/agent-bridge-plugins.txt`（0600）；依赖指纹 `<DSH_HOME>/.agent-bridge-plugin-state.json`（清单 SHA-256 + 格式版本）只在全部所需插件成功安装后写入，命中即跳过全部插件命令，损坏视为需重新校验，失败绝不写成功指纹；指纹按 DSH_HOME 隔离（个人/共享、dsh/dshbot 互不影响）。失败/超出总预算的条目不阻塞启动、不写 marker、下次启动自动重试；名单移除条目不卸载已装插件；安装环境不得携带组级 API Key。安装前必须在 profile `pnpm-workspace.yaml` 显式声明不构建原生依赖（`allowBuilds` map，`BLOCKED_BUILDS` 当前为 node-pty；pnpm 10.33 正式键，等价于 `ignoredBuiltDependencies`，并清理历史放行条目）：pnpm 10 默认拦截依赖构建并留待定告警，node-pty 无 Linux 预编译、构建需工具链与 Node headers，默认跳过保证整份名单装得上，依赖它的能力由插件自行降级；内网需要终端能力时再把该依赖移出名单并预置 python3/make/g++ 与 Node headers。同一 `pnpm-workspace.yaml` 还必须合并写入 `minimumReleaseAge: 0`（保留用户已有键），关闭 pnpm 11 默认的发布龄期校验，避免老 profile 旧锁文件在缺 metadata 的内网 npm 源上全量校验失败；Web/TUI/DSH Bots 各自受管 profile 共用该策略且目录隔离。安装前发现当前受管 profile 目录内遗留 `.plugin-manager/run.json` 锁时，仅清理该 profile 的 `node_modules`、`pnpm-lock.yaml` 与该锁文件（不触碰 DSH_HOME 根级锁，避免影响同 DSH_HOME 其他 profile），并按命令行含该 profile 路径且属目标 Linux 用户限定终止残留 pnpm 进程；`ERR_PNPM_EEXIST` 等可恢复冲突只在受管 profile 内清理并重试一次（重置 marker 后重装完整名单，保留 `package.json` 等用户配置），其他失败保持「失败不阻塞启动、下次启动自动重试」。写入成功指纹前与指纹命中路径都必须校验精确版本插件实际存在且版本一致，缺失/不一致时不写成功状态、重置 marker 并清理受管 profile 重装（手动清理后下次启动会重装）。TUI 启动失败须给出旧版本不兼容/EEXIST 的明确提示及手工清理 `node_modules`、`pnpm-lock.yaml`、`.plugin-manager/run.json` 的步骤，Web/DSH Bots 失败仍只记 warning 不阻塞。
- Orca 工作台（`agent=orca`）复用通用 runtime 生命周期，但必须：使用独立 `ORCA_USER_DATA_PATH` / `ORCA_USER_DATA` 目录 `<linux home>/.config/agent-bridge/orca/<runtime-owner>/`（0700，个人/共享语义同上）、独立状态目录 `orca-runtimes`、端口 `49000-49049`、进程标记 `AGENT_BRIDGE_ORCA_RUNTIME`、个人/共享代理前缀 `/agent-workspace-orca[-shared]/`。启动命令模板存于 `dsh_runtime_config.orca_command`（默认 `orca-ide serve --port {port} --bind 127.0.0.1 --json`，只支持 `{port}`；AppImage 可填 `<AppImage> serve ...`），不要附加 `--no-pairing` 或 `--supervise`（后者会隐藏配对 URL），就绪后只扫描本次启动新增的日志偏移（追加日志不得误捕上次运行已作废的配对入口，且校验端点端口与本次分配端口一致；新输出 `pairing.available=false` 立即失败），从 `orca_server_ready` JSON 或 `Pairing URL` / `Web client URL` 行捕获配对入口并写入 0600 状态文件（`auth_secret` 只存状态文件；运行日志同样 0600，失败日志摘要必须脱敏 `orca://pair?code=`、`#pairing=` 与 `deviceToken`）；缺少静态 Web 客户端时必须回收进程并明确失败。Orca Web 客户端由浏览器持有设备 token 完成 WebSocket E2EE 握手，代理不得尝试注入 Cookie/Basic；根导航由 adapter 的 `browser_bootstrap_html` 返回引导页（服务端先剥离内部回环 `endpoint`，响应带 `X-Frame-Options: SAMEORIGIN`、`Content-Security-Policy: frame-ancestors 'self'`、`Referrer-Policy: no-referrer`、`X-Content-Type-Options: nosniff`，解析失败显示可读错误而不再跳转原始回环地址），在浏览器端把配对入口 `endpoint` 改写为站内代理 `ws(s)://<bridge>/<prefix>/ws` 后跳转 `web-index.html#pairing=...`；静态 `/assets/**` 与 WebSocket 复用现有代理转发骨架，所有工作台 WebSocket（含前缀路由）必须通过同源 Origin 校验（缺失/跨域以 1008 关闭）。Orca 仅提供 Web 工作台：不注册 `TERMINAL_ADAPTERS`，`/agents` 返回 `supports_terminal=false`，终端模式请求返回明确校验错误；当前不注入能力平面或模型配置：adapter 声明 `supports_profile=false`，通用 runtime 对这类后端忽略 `profile_key`（不校验 Profile 权限、不签发 capability、不因 Profile 变化重启或使共享成员 403），`/agents` 下发 `supports_profile`，前端隐藏能力平面选择并说明 Orca 在工作台内自行管理 MCP。
- DSH 插件首装：名单内置于包内 `src/agent_bridge/dsh/dsh-plugins.txt`（每行一个 spec、必须钉住精确版本，`#` 注释；随版本发布，护栏测试见 `test_packaged_plugin_list_is_pinned`）；DSH Bots 另有 `dshbot-plugins.txt`（组合时排除 Hindsight 包）。插件版本必须兼容当前验证的 DSH `0.2.2-rc.5`（不升 0.3.0）：DSH 0.2.2 会按 `engines.dsh` / `@deepseek-ai/dsh` peerDependencies 拒绝不兼容包（例如 better-sidebar 0.34+ / task-board 0.4.22+ 要求 ≥0.3.0，因此钉在 0.33.0 / 0.4.21），不得用版本豁免绕过。插件**在 web 进程启动前**以目标 Linux 用户身份同步执行 `dsh plugin --profile web add <spec>` 装完（运行中的 DSH 不热加载 profile 变更，先启动后安装即首访竞态），成功条目记入 `<DSH_HOME>/agent-bridge-plugins.txt`（0600）；依赖指纹 `<DSH_HOME>/.agent-bridge-plugin-state.json`（清单 SHA-256 + 格式版本）只在全部所需插件成功安装后写入，命中即跳过全部插件命令，损坏视为需重新校验，失败绝不写成功指纹；指纹按 DSH_HOME 隔离（个人/共享、dsh/dshbot 互不影响）。失败/超出总预算的条目不阻塞启动、不写 marker、下次启动自动重试；名单移除条目不卸载已装插件；安装环境不得携带组级 API Key。安装前必须在 profile `pnpm-workspace.yaml` 显式声明不构建原生依赖（`allowBuilds` map，`BLOCKED_BUILDS` 当前为 node-pty；pnpm 10.33 正式键，等价于 `ignoredBuiltDependencies`，并清理历史放行条目）：pnpm 10 默认拦截依赖构建并留待定告警，node-pty 无 Linux 预编译、构建需工具链与 Node headers，默认跳过保证整份名单装得上，依赖它的能力由插件自行降级；内网需要终端能力时再把该依赖移出名单并预置 python3/make/g++ 与 Node headers。
- DSH 的模型接入必须走 `--patch` 覆盖层而非自定义环境变量或 `settings.yaml`（DSH 0.2 已移除该文件，只做一次性迁移）：公共 Base URL（留空回落系统「公共模型配置」）与可用模型、组级默认模型生成 `llm-pi-ai`（`providers.agent-bridge`）+ `agent-default-model` patch 行，Web 写入 `DSH_HOME/agent-bridge-model.patch.yml` 并与 MCP 覆盖文件按序叠加，ACP 写入 run patch。patch 整体替换行 config 且 `llm-pi-ai` 只能单实例，注入前必须经 `dsh --profile <p> --dump-config` 读取生效配置并只合并托管供应商（保留 `!!js` 标签与遗留 `settings.yaml`/`.imported` 中的用户供应商）；读取失败只注入托管供应商并告警。API Key 只经环境变量传递、不落盘。启动命令模板只支持 `{port}` 与 `{patch}` 占位符，默认带 `--no-open`；就绪后必须从 `dsh web: …?token=…` 横幅捕获鉴权入口，供 Workspace 代理完成首次 token→Cookie 换取。`dsh_group_configs`/`dsh_runtime_config` 的分层迁移必须先回填再删列：旧组级 `base_url`/`available_models_json` 合并进全局行（只填全局为空的字段），不得静默丢弃用户已保存的接入配置。
- 工作台用 `dsh_runtime_config.model_configs_json` 保存逐模型设置。每个规范化 ID 对应上下文长度、单次输出上限和图片输入。旧全局上限与图片设置在升级时按 ID 无损展开。旧客户端不能通过全局字段覆盖已分开的值。保存与编辑快照使用完整目录，省略已有模型的字段须保留原值。
- 可用模型通过管理接口 `POST /api/v1/agent-workspace/runtime-config/models`（别名 `/api/v1/dsh/runtime-config/models`）从 OpenAI 兼容端点自动获取。临时 `api_key` 只用于本次请求，不持久化、不写日志或异常；Base URL 不得含凭据、查询串或片段，日志只记录 scheme+host+path。上下文取 `context_window` / `context_length` / `max_input_tokens` / `max_model_len` 的第一个正整数，缺失时依次尝试管理接口 `/api/models/details`（保留 Base URL 路径前缀）与单模型 `/models/{id}`（保留 `provider/model` 斜杠，仅接受 ID 匹配或无 ID 响应），兜底受 30s 总预算与 20 次单模型上限约束，均失败则置 0；图片输入只解析 `modalities.input` / 架构输入模态（`->` 左侧），拿不到不设置。请求省略 `base_url` 沿用已保存配置（缺省回落公共配置），显式空串则直接回落公共配置；响应回显实际 `base_url` 与 `base_url_source`。配置页不再手工添加模型或编辑上下文长度，只保留单次输出上限与图片输入编辑；删除仍被小组默认引用的模型必须拒绝。
- DSH 与 Pi 的 Web 和终端共用模型目录。每个模型的 `contextWindow` 和 `maxTokens` 只在非零时下发，不能使用 DSH 的 `defaultContextWindow`。两个上限独立校验，0 表示不声明。图片设置写 `[text, image]` 或 `[text]`，未设置的旧模型省略 `input`，新模型默认关闭。
- 工作台默认模型按小组设置、全局设置、Agent 自身行为的顺序解析。仍被全局或小组引用的模型不能被静默删除。两类配置保存都在事务内校验引用。默认模型和目录在进程下次启动时生效。DSH ACP 保留原模型选择顺序及图片输入边界。
- AI Vision 接入配置（全局 `ai_vision_*`）只由管理员保存；登录密码沿用敏感配置模式（只写不回显、仅内部原值快照参与编辑令牌，禁入日志/异常/命令行/环境）。空间 ID 可留空（默认），留空时按工作台归属用户自动管理空间：以确定性名称 `Agent Bridge · <归属用户>`（个人按业务用户、共享按 Linux 用户、ACP 按触发业务用户）经 `aiv space list` 解析 tabwriter 文本查找并复用，不存在才 `aiv space create`，创建失败/输出异常时复查列表，再 `aiv space use`；列表解析失败必须按失败处理，不能误判无空间而新建。显式 `ai_vision_space_id` 时沿用覆盖行为。解析到的空间 ID 与模式记入 0600 标记并纳入指纹。同一 Linux HOME 的 `agent-bridge` 账号 profile 的选中空间共享，登录→选空间→connect 按 HOME+profile 串行。接入统一走 `agent_workspace/ai_vision.py`：每次 Pi/DSH 启动只做本地指纹与登记核验，首次、配置变化或登记缺失才以目标 Linux 用户身份执行 `aiv auth login --password-stdin`、空间解析/`aiv space use` 与 `aiv connect <pi|dsh> --config-dir ... [--profiles ...]`；禁止每次启动无条件重接，失败不阻塞启动且下次重试。钩子覆盖 Pi Web/终端、DSH Web/终端与 ACP 四类入口，DSH 同配置目录的 web/tui/acp 按各自块标记隔离。停用时按官方指引只移除 AI Vision 托管登记（Pi 包条目/`observ-pi.json`，DSH 托管 `cordis.patch.yml` 块与 `dsh plugin remove observ-dsh`），保留用户其他插件、配置与远端空间；不得把 Privacy 模式当作停采。
- DSH Workspace 代理目标只能来自当前登录业务用户已登记的 runtime 状态（个人 `/agent-workspace/**`、共享 `/agent-workspace-shared/**`，共享目标由所属小组映射的 Linux 用户推导），禁止接受 URL 参数指定端口；HTTP/WS 转发复用 `dashboard_proxy` 骨架，新增请求头/响应头/查询串改写走 hook 而不是复制转发实现。DSH 前端以 `<base href="/">` 用根绝对路径请求资源与 `/api/**`（含 WS `/api/remote.mux`），这些前缀外请求由 `workspace_escape_path` 按 Referer（HTTP，两个前缀分别决定 scope，嵌套文档子资源按代理内“路径→最近认领 scope”短期记忆归属）与同源 Origin（WebSocket，默认 personal）认领，`RESERVED_PATH_PREFIXES`（`/api/v1`、`/agent-bridge`、`/agent-workspace`、`/agent-workspace-shared`、`/static/capabilities`、`/dashboard`、`/memory-dashboard`、`/health`）永不参与；工作台内嵌套文档（插件 studio 等页面本身也服务在根路径下）的子资源请求按同 authority 且非保留路径的 Referer 一并认领，外部站点 Referer 因 authority 不同必须排除。上游 Origin 必须改写为目标 origin，DSH 会话 Cookie 必须保持 `Path=/` 原样透传，不得收窄到前缀；部分 DSH 插件（如 task-board）的控制面路由要求请求携带浏览器信号（`Sec-Fetch-Site: same-origin` 或 `Origin` 之一，缺失即 403），代理作为已认证入口必须在两种信号都缺席时补齐 `Sec-Fetch-Site: same-origin`，浏览器已带值的（含显式 `cross-site`）一律原样透传、不得改写。首访鉴权在服务端完成：每次根导航都用 `?token=` 换取新鲜会话 Cookie 并吞掉 DSH 的 303，token 不得出现在浏览器地址栏，交换请求也不带任何浏览器 Cookie。DSH 的启动 token 绑定进程内 owner、随 Connection 重载静默轮换并重印 `dsh web:` 横幅（签名密钥持久化在 DSH_HOME，会话 Cookie 可跨进程重启存活），因此交换失败必须经 `refresh_workspace_auth` 重扫日志取最新横幅重试一次；仍失败则不带 token 直接代理原请求（既有会话有效则 200，否则如实 401），禁止把带 token 查询的 303 回放给浏览器——DSH 对“已认证 + token 查询”只回去掉查询串的 303 且不下发 Set-Cookie，回放即无限重定向。能力平面注入经 `dsh/workspace.py` 的 capability（个人按用户唯一、24h TTL；共享为 runtime 级稳定 capability，绑定 Linux 用户 + active profile、不设独立过期，随 runtime 停止/回收/重启撤销重签，recover 必须停止跨进程遗留的共享实例）与 DSH loader patch 覆盖文件（`<DSH_HOME>/agent-bridge-mcp.patch.yml`，0600，经 `{patch}` → `--patch` 生效）；`/mcp` 校验后以业务用户身份沿用 Profile 权限体系；覆盖文件只写 DSH 配置目录，不进 `AGENT_BRIDGE_ROOT/data`。
- DSH Workspace 代理目标只能来自当前登录业务用户已登记的 runtime 状态（个人 `/agent-workspace/**`、共享 `/agent-workspace-shared/**`，共享目标由所属小组映射的 Linux 用户推导），禁止接受 URL 参数指定端口；HTTP/WS 转发复用 `dashboard_proxy` 骨架，新增请求头/响应头/查询串改写走 hook 而不是复制转发实现。DSH 前端（DSH 0.2.2 渲染 `<base href="./">`；旧版或部分插件仍用根绝对路径请求）会请求资源与 `/api/**`（含 WS `/api/remote.mux`），这些前缀外请求由 `workspace_escape_path` 按 Referer（HTTP，前缀决定对应 agent/scope，嵌套文档子资源按代理内“路径→最近认领 agent/scope”短期记忆归属）与同源 Origin（WebSocket，默认 personal）认领，`RESERVED_PATH_PREFIXES`（`/api/v1`、`/agent-bridge`、`/agent-workspace`、`/agent-workspace-shared`、`/agent-workspace-dshbot`、`/agent-workspace-dshbot-shared`、`/static/capabilities`、`/dashboard`、`/memory-dashboard`、`/health`）永不参与；工作台内嵌套文档（插件 studio 等页面本身也服务在根路径下）的子资源请求按同 authority 且非保留路径的 Referer 一并认领，外部站点 Referer 因 authority 不同必须排除。上游 Origin 必须改写为目标 origin，DSH 会话 Cookie 必须保持 `Path=/` 原样透传，不得收窄到前缀；部分 DSH 插件（如 task-board）的控制面路由要求请求携带浏览器信号（`Sec-Fetch-Site: same-origin` 或 `Origin` 之一，缺失即 403），代理作为已认证入口必须在两种信号都缺席时补齐 `Sec-Fetch-Site: same-origin`，浏览器已带值的（含显式 `cross-site`）一律原样透传、不得改写。首访鉴权在服务端完成：每次根导航都用 `?token=` 换取新鲜会话 Cookie 并吞掉 DSH 的 303，token 不得出现在浏览器地址栏，交换请求也不带任何浏览器 Cookie。DSH 的启动 token 绑定进程内 owner、随 Connection 重载静默轮换并重印 `dsh web:` 横幅（签名密钥持久化在 DSH_HOME，会话 Cookie 可跨进程重启存活），因此交换失败必须经 `refresh_workspace_auth` 重扫日志取最新横幅重试一次；仍失败则不带 token 直接代理原请求（既有会话有效则 200，否则如实 401），禁止把带 token 查询的 303 回放给浏览器——DSH 对“已认证 + token 查询”只回去掉查询串的 303 且不下发 Set-Cookie，回放即无限重定向。能力平面注入经 `dsh/workspace.py` 的 capability（个人按用户唯一、24h TTL；共享为 runtime 级稳定 capability，绑定 Linux 用户 + active profile、不设独立过期，随 runtime 停止/回收/重启撤销重签，recover 必须停止跨进程遗留的共享实例）与 DSH loader patch 覆盖文件（`<DSH_HOME>/agent-bridge-mcp.patch.yml`，0600，经 `{patch}` → `--patch` 生效）；`/mcp` 校验后以业务用户身份沿用 Profile 权限体系；覆盖文件只写 DSH 配置目录，不进 `AGENT_BRIDGE_ROOT/data`。
- `workflow_runs` 的任务维度索引 `idx_workflow_runs_task` 与 `tool_call_logs` 的时间窗聚合覆盖索引 `idx_tool_call_logs_stats` 是任务队列和概览聚合的查询护栏：两表行内均内嵌大 JSON 字段，缺索引的任务维度关联或时间窗聚合会退化为逐行回表并随数据量线性放大。修改这些查询必须同步评估索引，不得随意删除；护栏测试见 `tests/test_storage_query_indexes.py`。
- 历史数据清理统一走 `system_config/data_retention.py` 的每日生命周期任务（`retention_detail_days`/`retention_history_days`/`retention_cleanup_time` 存于 `knowledge_sync_config`，默认 20/60/22:00）：不得恢复写入路径上的 runtime log prune，表写入处不得附带清理触发；清理必须分批 DELETE + `wal_checkpoint`，VACUUM 只允许出现在 `2026_09_data_retention_v1` marker 守卫的首启迁移（该迁移在应用 ready 前阻塞完成、只在真实清理成功后落 marker）；主库 `data_retention_meta` 表是该迁移的幂等凭据，只能由迁移逻辑维护。`running`/`pending` 活动任务不做 slim/delete，历史产物删除必须保留仍被 `workflow_run_artifacts` 引用的行（引用保护走 `idx_workflow_run_artifacts_artifact`）。业务台账、知识库/文档、权限、Script/Skill/Workflow 定义、当前工作流产物（`is_current=1`）与 `workflow_tasks` 永不按时间删除；清理历史工作流产物依赖 FTS 触发器与外键级联保持一致，护栏测试见 `tests/test_data_retention.py`。`run/scripts` 下的 `script_run_*` 目录按详情窗口与目录 mtime 清理（脚本运行结束后才写 `script_runs` 行，不存在 `running` 状态行；只处理前缀匹配的真实目录，拒绝软链/越界路径，日志只聚合计数与抽样）。

- 远程浏览器（**Docker**）由 `agent_workspace/browser_service.py` 的 `BrowserContainerService` 管理每业务用户一个 LinuxServer Chromium 容器：按需启动、每用户锁、状态/密钥文件在 `run/browser-runtimes/`（文件名用安全前缀 + 哈希防撞，0600）、空闲回收（默认 30 分钟）、启动 `recover()` 清理受管容器、退出 `stop_all()` 接入 ShutdownStep 并并行删除容器。镜像默认固定在 `lscr.io/linuxserver/chromium:version-4e17f678`；容器必须 `--shm-size=1gb`、资源上限、`no-new-privileges`、标签 `com.agent-bridge.browser=true`，禁止 `--privileged`、`--network host`、挂载 docker.sock；Selkies 端口只绑定 `127.0.0.1:48900-48949`，加入按数据根隔离、`enable_icc=false` 的独立 bridge 网络，使用 `HARDEN_DESKTOP=true`、`START_DOCKER=false`、`SELKIES_MODE=websockets`、`SELKIES_ENABLE_BASIC_AUTH=true`、随机每次启动 Basic Auth 密钥（0600 状态/密钥文件只读挂入 `/run/agent-bridge-selkies-password`，`CUSTOM_USER=agent-bridge`、`SELKIES_ALLOWED_ORIGINS=http://127.0.0.1:<port>`）、`SUBFOLDER=/agent-browser`，以组映射 Linux 用户 `PUID`/`PGID` 挂载其 home（同路径读写）和 `data/browser-profiles/<user-key>` 到 `/config`。`recover()` 仅在存在状态/托管标记时访问 Docker（否则启动期不执行 Docker 命令）。配置项（开关、镜像、空闲阈值、最大容器数 1–50 与端口池一致、内存、CPU、`browser_internal_base_url`）在 `dsh_runtime_config`，验证与快照必须同步；Docker/镜像/开关不可用时入口降级并给出原因。容器复用必须匹配 target/group_key/linux_user 和镜像/内存/CPU/内部地址指纹，这些变化或组变化时下次进入重建，关闭开关时停止已有容器并拒绝新会话；全局锁只做端口/槽位/状态预留，Docker 与 HTTP 探测/删除不持全局锁（慢容器不得阻塞其他用户，代理目标缓存 5 秒）。容器浏览器自动登录只能经一次性、5 分钟、内存态票据换 SSO Cookie（`/agent-browser/bootstrap` 必须先校验 `[identity] sso_secret` 再消费，票据只允许工作台前缀并一次消费；票据仍会进入容器 `CHROME_CLI`/Chromium 持久 History，文档不得声称完全不落盘；引导与错误页 `Referrer-Policy: no-referrer`，日志 `ticket` 查询值脱敏），不得把长期凭据写入容器命令行或配置；`/agent-browser/**` HTTP/WS 代理必须复用现有登录解析与同源 Origin 校验、注入该容器随机 Basic Auth，只代理已登记容器端口，剥离平台 Cookie，`/agent-browser` 必须加入 `RESERVED_PATH_PREFIXES`。HTTPS 反向代理部署必须保留 Host、传递 `X-Forwarded-Proto: https`，并让 uvicorn 信任代理来源（默认仅信任回环；其他地址设 `FORWARDED_ALLOW_IPS`），否则同源校验会误拒 HTTPS 页面/WS。前端「远程浏览器」是 Web/网页终端之外的第三个模式，新标签页打开 `/workspace/live?mode=browser` 后启动会话并跳转 `/agent-browser/`。
- 网页终端首版只支持个人范围：通过 `TERMINAL_ADAPTERS` 注册，复用 `WorkspaceRuntimeService`，不得为 Pi/DSH 写中心分支。Web/终端的配置、capability 与进程标记必须隔离。xterm 6.x 必须在 modern 和 legacy 构建中面向 Chrome 90 转译；不可把原包可下载误判为旧浏览器可运行。终端 WS 校验同源 Origin、登录与当前归属，只代理已登记的目标，不接受用户指定命令或端口。单会话单连接、重放有界、断线保留 120 秒、服务重启回收。会话结束必须显式收尾：Agent 退出时 bridge 先发结束帧再以 4000 关闭，代理在终端已回收/归属或能力平面失效时回 4001，禁止让 uvicorn 用 1000/1006 收尾（前端会误判成链路抖动）。前端对 4000/4001/4009/1008/1013 一律视为终态并提示关闭页面，只对链路异常做有限退避重试，且连接稳定存活 10 秒后才重置重试计数、重试前先探测 runtime 是否仍存活；不得恢复无上限自动重连。终端自动退出必须复用 `RuntimeProcessController` 完整回收后代树及 Linux 下按 `AGENT_BRIDGE_TERMINAL_SESSION` 随机会话标记匹配的孤儿，主 Agent 已退出也不得跳过；不得仅发进程组信号。DSH TUI 插件精确版本单独维护在 `dsh-tui-plugins.txt`，安装失败拒绝启动，不混装 Web 插件。终端必须先选择启动目录再显式启动，默认映射 Linux 用户 home；目录选择不得启动进程。文件侧栏通过目标 Linux 身份 helper 执行读写，以选定目录 fd 和设备/inode 快照限定根目录，拒绝软链和上级路径逃逸；上传原子发布且不覆盖同名文件，上传/下载单文件上限 32 MiB，禁止 root 直接读写用户文件。

- 显式工作台上下文的总压缩预留统一为 `max(ceil(context_window * 15%), 35000)`，
  0 沿用上游；保存不再拒绝 ≤35000 的窗口。DSH `compaction-basic` 要求
  `thresholdRatio > 默认 retainRatio(0.16)` 且压力预算为正，窗口 ≤35000 无法满足；
  因此注入侧把显式窗口抬升至最小兼容值 `MIN_MANAGED_CONTEXT_WINDOW=41667`
  （35000 / (1 - 0.16) 向上取整），Pi 与 DSH 共用该抬升值与 35000 预留，0 仍不声明。
  DSH 的输出预留必须计入总预算，额外余量不能再固定叠加 65536；输出上限大于预算时
  保留提前压缩保护并警告。覆盖实际 preset 内的压缩器时必须保留整份插件清单、
  用户策略和 YAML 标签；读取失败或找不到实例必须明确失败。TUI 运行期注册的内置
  preset 使用上游公开的 `preset-patch`，合并已有压缩器配置。同名的用户声明 preset
  走常规合并路径。Pi Web/终端通过托管模型的 `compaction.modelOverrides` 接入，
  不覆盖其他供应商策略。相关边界与合并测试见 `tests/test_workspace_compaction.py`。

## 时间处理规范

- 禁止新增 `datetime.utcnow()`、naive UTC 或散落的 `datetime.now(...).isoformat()`。
- 统一使用 `agent_bridge.core.timeutil`：获取当前时间用 `utc_now()`，持久化用 `utc_iso()`，解析历史时间用 `parse_utc()`。
- 内部时间对象必须带 UTC 时区；对外序列化格式由公共 helper 固定，不在调用点手写 `replace("+00:00", "Z")`。
- 涉及过期、租约、缓存和耗时的逻辑必须有边界测试；持续时间使用 monotonic 时钟。

## 日志、文档与语言

- 使用 `logging.getLogger(__name__)` 和 `%s` 惰性参数；不要直接引入 loguru。
- 生命周期、降级、拒绝、失败等核心日志必须使用清晰中文，并包含可定位的实体 key、阶段、状态和耗时。
- 不得静默吞掉核心异常。允许容错的边界也要记录 warning 或持久化错误状态。
- 注释、docstring、README、CLAUDE、AGENTS 和用户可见错误优先中文；协议字段、标识符和外部产品名保留英文。
- 代码行为、CLI、配置或目录变化时，同一提交同步更新 README/CLAUDE/AGENTS 和示例。
- Agent 运行的工具输入/输出、模型推理详情与阶段耗时统一进入规范化事件流；短 payload 可内联，长 payload 只能通过运行目录的安全相对引用按需读取。时间轴可以把同一工具调用的开始/结果和同一文本流的增量合并展示，但不得丢失原始事件；payload 通过“查看”弹窗查看，Markdown 渲染，JSON 先格式化，JSON/HTML/Python/JavaScript 使用语法高亮。

## 前端约定

- 页面复用的判断、格式化、状态加载进入 `src/lib` 或 `src/composables`；页面不得再定义同名但语义相反的私有实现。
- 响应式对象不能直接 `structuredClone`（Proxy 抛 `DataCloneError`）。`toRaw` 只解包当前层；工作流经增删、改名或面板编辑后，普通数组/对象内也可能混入 Proxy，整体拷贝必须递归解包并拷贝 JSON 数据，不能只对顶层调用 `toRaw`。
- 删除工作流节点必须清理下游 `{{ nodes.<id>.* }}` 悬空引用（prompt/path/title/脚本参数，包括嵌套对象和数组）与条件指向该节点的边，且在删除前向用户列出受影响节点与完整字段路径；重命名节点 ID 必须级联改写边端点与引用。两者共用 `src/lib/workflowNodeIds.ts` 的字段遍历，引用只匹配 `nodes.` 后第一个路径段，不得误改输出数据中的同名字段，不得在页面另写一份。
- 大视图按功能区域提取组件，不在单个 `.vue` 中继续累积列表、编辑、运行、详情等多种职责。
- 设计稿和原型不得放入 Vite `public/` 生产目录。测试应验证真实组件或行为。
- 保持 Chrome 90 兼容约束和现有语义颜色令牌体系。
- 列表以名称为主，标识为辅。页头承载页面操作，列表底部显示分页数量。状态和禁用原因使用明确文案，选择状态同时提供给辅助技术。
- 工作台入口和 Web 直达页共用 `workspaceBrowser.ts` 的 Chrome 111 基线和特性检测。入口在模式按钮右侧显示 Web 不可用的原因；`supports_terminal=false` 的 Agent（DSH Bots）禁用网页终端并说明原因，`/workspace/live?mode=terminal` 直达也必须明确拒绝。侧栏「Agent 工作台」右侧的快捷按钮复用 `dshWorkspacePreference.ts` 的浏览器记忆与 `workspaceQuickEntry.ts` 的参数拼接，直接在新标签页进入上次的 Coding Agent；没有历史选择时必须禁用并提示原因，不得另拼 `/workspace/live` 查询串或跳选择页。

## 验证与提交

常规修改至少运行相关领域测试。跨领域或发布相关修改运行：

```bash
./scripts/test.sh full -q
```

前端修改至少运行：

```bash
cd frontend/capabilities
npm run check
```

发布构建必须从干净依赖开始构建前端，再构建并安装 wheel 做 smoke test。提交只包含当前任务文件，不覆盖或清理其他人的未提交修改。

- 工作流 AI 只设计单个 `agent` 节点，禁止恢复完整 DAG 生成。模型只填写名称、prompt、
  result_mode 和输出 Schema；ID/位置/执行配置沿用编辑器。可能被条件跳过的祖先不能
  在生成提示词里被硬引用，必须保留生成后校验及应用前上下文变化检查。

- 个人 API Key 只授权知识库文档列表、上传和按库移除；不得接入全局 actor 解析而放开
  系统管理 API。Key 只存摘要，完整值仅生成时返回，禁止日志/持久化到前端；重置撤销旧
  Key。文档 API 继续执行主体当前权限检查，删除不得跨知识库清除其他关联。
- 个人 Key 管理必须解析基础登录主体，禁止使用维护管理员提权后的共享 actor；匿名
  维护 Cookie 不得代替个人登录。维护模式不能将临时管理员权限固化为长期 Key。
