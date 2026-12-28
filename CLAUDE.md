# CLAUDE.md

本文件记录 Agent Bridge 当前架构与修改不变量。使用方式见 `README.md`，跨 Agent 通用开发规则见 `AGENTS.md`。三份文档必须随代码同步更新，不引用易漂移的源码行号。

## 常用命令

```bash
uv sync
./scripts/test.sh fast -q
./scripts/test.sh full -q

cd frontend/capabilities
npm ci
npm run dev
npm run check
```

服务管理：

```bash
uv run agent-bridge server start
uv run agent-bridge server init
uv run agent-bridge server status
uv run agent-bridge server stop
```

CLI 根命令只有 `server`、`profile`、`memory`。不要在文档中添加未经 `agent-bridge --help` 验证的命令。

## 部署与信任模型

- 默认数据根目录为 `/root/agent-bridge`，环境变量 `AGENT_BRIDGE_ROOT` 可覆盖。
- 当前按内部可信 VM 设计。Web 身份来自总账户系统 JWT 换取的 HttpOnly Cookie；CLI、MCP 与 Agent 运行身份来自当前 Linux 用户名对应的 `X-Agent-Bridge-User`。两条入口统一解析为稳定用户 ID，`server.toml` 的 `admins` 仅作为维护旁路。
- 浏览器允许通过全局管理员密码临时切换为 `server.toml admins` 中的维护身份，裸访问与已有 SSO 会话均可进入。首次提交原子初始化密码；只持久化 PBKDF2-SHA256 哈希与随机会话密钥，管理员 Cookie 为 HttpOnly、有效期 12 小时。改密必须验证当前密码并轮换会话密钥，使全部旧会话立即失效。该入口沿用内网信任边界，不扩展验证码、外部 IdP、功能 RBAC 或前端路由权限。
- 本阶段不增加互联网级认证；部署方负责监听地址、内网访问和反向代理边界。
- 监听模式由 `server.toml` 顶层 `mode = "http" | "https"` 切换（默认 http，旧配置兼容），两种模式互斥、一次只监听一个 uvicorn 端口，不做 HTTP+HTTPS 双端口或跳转；`https` 必须配置 `ssl_certfile` / `ssl_keyfile`（PEM 证书链与私钥，相对路径按 `server.toml` 目录解析），`load_server_config` 启动前校验缺失、不存在/不可读、格式非法或不匹配并明确报错，禁止回退 http；`build_uvicorn_command` 仅在 https 追加 `--ssl-certfile` / `--ssl-keyfile`。所有本机自访问地址（`server start`/`status` 健康探测、CLI 与 Hook、脚本 `AGENT_BRIDGE_API_BASE`、Agent MCP 与工作台 MCP URL、`browser_internal_base_url` 推导）统一使用 `core/config.py` 的 `scheme` / `local_server_base_url` / `local_mcp_url` 或 `local_server_target`，不得写死 `http://127.0.0.1:<port>`。HTTPS 下健康探测仅对本机 `/health` 使用 `verify=False`，CLI 本机自访问用 `local_server_ssl_context` 信任配置的证书；外部请求与显式 URL 保持默认 TLS 校验。`load_optional_server_config` 把路径探测的 `OSError`（如非 root 用户访问 `/root/agent-bridge` 的 `PermissionError`）视为未配置并回落默认本机地址，但已存在配置的解析/校验错误必须照常抛出。反向代理部署继续用 http 模式，https 模式用于直连；用户浏览器必须信任证书（内部 CA 需装入系统信任库；自签不受信任时 Selkies/WebSocket/剪贴板失败；远程浏览器容器内 Chromium 在 https 模式下自动按服务器叶子证书 SPKI 放行本服务器证书，见「远程浏览器」），HTTPS 部署建议 `[identity] cookie_secure = true`。`https` 模式下所有受管子进程（DSH/Pi/DSH Bots 的 Web/TUI、Orca Web、DSH ACP、脚本运行与 Coding Agent 运行）经 `core/config.py:managed_subprocess_trust_env` 在调用方未显式设置时默认注入 `NODE_EXTRA_CA_CERTS`、`SSL_CERT_FILE`、`REQUESTS_CA_BUNDLE`：统一指向 Agent Bridge 生成的受管合并 CA 包（系统/公共根 CA：CA 文件、capath/`SSL_CERT_DIR`（受限枚举：最多 512 项、单文件 1 MiB、总量 4 MiB，截断/无有效 PEM 时 warning）+ certifi，只提取 `CERTIFICATE` 块并与 `ssl_certfile` 去重；写到目标配置目录或 `run/` 下 `.agent-bridge-ca-bundle.pem`，0600、内容未变跳过重写、归属目标用户），`NODE_EXTRA_CA_CERTS` 为追加语义，`SSL_CERT_FILE`/`REQUESTS_CA_BUNDLE` 对 Python/OpenSSL/Bun/requests 为替代语义（Codex 等按平台/版本可能追加或替代），合并包保证常规外部 HTTPS 仍受系统根信任；禁止注入 `NODE_TLS_REJECT_UNAUTHORIZED=0` 等放开校验开关。`ssl_certfile` 必须包含信任锚（自签叶子本身或根 CA），仅叶子+中间证书无根且根不在系统库时会校验失败；系统/公共根完全不可读时不注入替代语义变量、仅按需注入 `NODE_EXTRA_CA_CERTS` 并 warning；`http` 模式或无 `server.toml` 不注入，`https` 缺少/非法证书在 `load_server_config` 明确报错、不得静默跳过；调用方显式非空值保留（需自行包含系统根+服务器信任锚）；受管包读写失败/异常或对目标 uid/gid 不可读时记录明确 warning 并跳过注入，不得阻断工作台启动、Agent 运行或清空脚本 API base。
- 浏览器前端不得读取、缓存或拼接身份 Header；未识别调用者的后端请求必须明确返回 401。
- `server_runtime/` 只负责 uvicorn 服务进程；`agent_runtime/` 负责 Coding Agent 执行，不要混用。
- `server_runtime/server_process.py` 以 PID 存活（并校验 cmdline 防 PID 复用）判断服务运行，`/health` 只作为 `healthy` 附加信息；不得再用健康检查结果决定是否重复启动。`stop_server` 必须确认进程退出（超时升级 SIGKILL）后才删除 PID 文件。
- uvicorn 必须带 `--timeout-graceful-shutdown`（`GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS`）：SSE 等长连接在 SIGTERM 后不会自行结束，默认无限等待会让 lifespan 收尾永不开始。lifespan 收尾经 `api/shutdown.py` 的 `run_shutdown_steps` 逐步执行（daemon 线程、单步异常隔离、总预算 `LIFESPAN_SHUTDOWN_BUDGET_SECONDS`），新增收尾动作应追加为 `ShutdownStep`，不要直接在 lifespan 中同步阻塞调用。

## 应用与存储

`AgentBridgeService` 是装配根和兼容门面。FastAPI 路由调用应用/领域 service，领域 service 使用 repositories 或 adapter。不要继续把具体知识后端、工作流或脚本业务堆入门面。

数据权限采用单小组归属模型：`access_users` 是可独立存在的用户目录，`access_groups` 是小组目录，`user_group_memberships` 仅将稳定用户 ID 映射到当前小组。用户可未分配小组；换组或取消归属只更新或删除关系，绝不删除用户。受保护资源保存 `owner_group_key` 和 `visibility=group|shared`。读取规则是同组或共享，写入规则始终是同组；`admins` 仅作为维护旁路。删除含成员的小组必须明确拒绝。存量资源优先按创建者映射归组，无法确认归属时保持组内范围并进入维护修复，不得自动共享。资源访问必须进入 `AccessControlService` 与资源 adapter，不在 API 路由或前端复制判断。

知识库、MCP/OpenAPI、代码仓库、业务台账与工作流产物属于共享白名单，并通过 `ScopedResourceAdapter` 注册到资源 registry；Profile、记忆和工作流定义保持组内。列表、详情和执行都必须走同一访问服务；Profile 来源/资源规则只能引用同组资源或显式共享资源。子资源（工具、CodeGraph 文件与符号）继承父资源范围；文档固化单一归属组，禁止跨组知识库混合挂载。

`SQLiteStore` 仍提供兼容门面，具体持久化按 `storage/repositories/` 分域。主业务库为 `agent-bridge.db`，工具调用与 Agent 运行审计位于独立的 `agent-bridge-logs.db`；运行日志 repository 必须使用日志连接，不能重新写回主库。新增存储逻辑优先进入对应 repository；schema 变化使用幂等、可测试的迁移步骤。

大表查询性能由两组载荷索引护航：`workflow_runs` 的 `idx_workflow_runs_task(workflow_key, task_key, task_version, status, finished_at DESC, id DESC)` 支撑任务队列视图与增量基线的按任务关联；`tool_call_logs` 的 `idx_tool_call_logs_stats(created_at, owner_group_key, status, resource_type, source_type, source_key, tool_name, profile_key, duration_ms)` 让概览页与调用统计的时间窗分组聚合免回表。两表行内均内嵌大 JSON 字段（运行定义快照、完整请求/响应），任何缺索引的全量回表都会随数据量线性放大。索引经启动迁移幂等创建；大库首次升级构建耗时较长属一次性成本。

业务台账使用独立的 `agent-bridge-ledgers.db`，定义与记录均以 SQLite 持久化；加载、筛选、排序和模糊匹配只针对 pandas 内存快照执行。所有字段默认精确匹配和可排序，文本字段仅额外配置是否允许字面包含检索，数字、日期与日期时间默认支持完整范围运算；多字段排序按传入顺序生效。每个台账上限为 100 字段、200,000 行；写入必须完整重建并原子替换快照，查询不得回退至 SQLite。

业务台账 Excel 导入模板仅导出当前字段标识表头，绝不复用数据导出接口或泄露已有记录。

业务台账定义可通过 `design_business_ledger` 设计 Agent 生成或修改。该 Agent 的输出必须经过 Draft 07 Schema 约束，只能形成待当前用户采纳的完整定义；不得直接写入台账记录或注册为 Agent MCP 管理能力。设计运行及其日志归当前用户的数据组。

业务台账是 `business_ledger` 内置能力来源，Agent 只获得顶级 `query_business_ledger` 读取工具；管理定义和数据的 API 不得注册到 Agent MCP。没有 Profile 或未显式绑定资源时必须 fail closed；拒绝访问时只能提示当前 Profile 已获授权的台账。

`workflow_artifacts` 的标题、摘要、路径和正文通过 jieba 预分词与 SQLite FTS5 索引检索；中文查询词按 `AND` 组合，长度至少 3 的 ASCII 标识符使用 FTS5 前缀匹配，短 token 和带分隔符的路径/标识符使用字面匹配。Profile、current/history、标签、格式和路径前缀仍由普通表条件过滤。原始产物正文不被改写，分词副本单独维护并随 artifact 生命周期同步。
`artifacts_search` 结果通过公共 `DiskCacheStore` 做磁盘缓存，TTL 默认 8 小时，由系统配置中的 `artifact_search_cache_ttl_hours` 控制；检索请求每次读取当前配置，修改后立即生效。当前版本暂不因新产物或 current 状态变化主动清理检索缓存。

历史数据由 `system_config/data_retention.py` 的统一生命周期任务治理：`knowledge_sync_config` 的 `retention_detail_days`（默认 20）/`retention_history_days`（默认 60）/`retention_cleanup_time`（默认 22:00）驱动每日一次的清理（`DataRetentionScheduler`）。详情窗口外清理大字段、历史窗口外删行（workflow 节点/运行产物关联与评测执行随外键级联、FTS 靠触发器同步、`is_current=1` 产物永不删），`run/agent-runs` 目录按详情窗口回收且保护运行中 run，`run/scripts` 下的 `script_run_*` 脚本运行目录按详情窗口与目录 mtime 回收（脚本运行结束后才写入 `script_runs` 行、没有 `running` 状态行，超时上限远小于窗口；只处理前缀匹配的真实目录，拒绝软链/越界路径，日志只输出聚合计数与抽样），`workflow_runs.temp_dir` 与模型评测 `work_dir` 随行删除。禁止恢复旧的写入路径 runtime log prune；日常只分批 DELETE + `wal_checkpoint`，VACUUM 只发生在 `2026_09_data_retention_v1` marker 守卫的首启迁移中（台账库仅 freelist 偏高时），marker 记录在主库 `data_retention_meta` 表；首启迁移在应用 ready 前阻塞完成（不与其他 SQLite 请求并发），且只有真实完成一轮清理才落 cleanup marker（skipped/异常都不落）。活动任务保护：`running`/`pending` 行不做 slim/delete（谓词与目录回收、级联计数共用 `ACTIVE_STATUS_SQL`）；历史产物删除必须带 `workflow_run_artifacts` 引用保护（`idx_workflow_run_artifacts_artifact` 支撑）。业务台账、知识库/文档、权限与 Script/Skill/Workflow 定义、`workflow_tasks` 不进 TTL。
平台概览由独立 `DashboardOverviewService` 聚合，并使用公共 `DiskCacheStore` 缓存 4 小时；缓存键必须包含用户、所属小组、可见资源范围与日期区间，防止跨用户或跨小组复用。页面手动刷新必须绕过并重建当前缓存。

领域失败抛 `AgentBridgeError` 子类，由 API 全局异常处理器转换为 HTTP 响应。重新分类错误时使用明确类型并 `raise ... from exc`，不要修改任意异常对象。

## 能力中心

能力来源通过 `CapabilitySourceAdapter` 和 `CapabilitySourceRegistry` 分发。当前实现包括 Builtin、MCP、OpenAPI：

- adapter 负责来源匹配、根目录投影、工具检索、执行和工具名枚举；
- `CapabilityService` 只编排统一审计、查询过滤和响应信封；
- 新增来源应新增 adapter 并注册，不在 `CapabilityService` 增加中心 `if/elif`；
- 外部来源执行前由 adapter 完成 Profile 来源级校验；Builtin provider 负责自身资源级校验。

工具不再维护工具类型/层级分类（`mcp_tools`、`openapi_tools` 的 `tool_type` 列保留但不读写）：导入、同步、列表和详情不返回或校验类型，`/tools` 工具目录页面与工具类型修改接口已移除。工具执行只要求服务已启用、工具 `status = active`，并通过资源范围与 Profile 来源授权。

Profile pin 粒度为 `(profile_key, service_key)`：pin 一个 MCP 服务即为该服务全部 active 工具生成 `pin_*` 顶层工具；自动 pin 按服务的 `metamcp_execute` 成功调用量聚合，`ratio_percent` 作用于候选服务数并向上取整。启动迁移把旧 `profile_pin_rules` 按服务去重（保留最早一条）并清空 `profile_pin_settings.auto_cache_json`，迁移对新库与已迁移库幂等跳过。

能力失败使用 `capability_hub/errors.py` 的不可变 `CapabilityFailure` 与类型化领域错误。审计字段包括 status、stage、owner、error_type、resource 和 log_id。禁止恢复 `_tool_call_*` 动态属性或原地改写异常 `message/args`。

MCP 服务的配置响应仅返回 Header 名称和掩码。注册接口接受逐项 `header_updates`，例如 `{"X-API-Key":"new-value","X-Old":null}`，省略的项保留，`null` 删除。旧客户端仍可通过 `headers` 整体替换。工具同步在 HTTP 传输层捕获上游状态，避免 SDK 任务组丢失原因。错误返回安全的 `detail`、`code`、`upstream_status`，上游鉴权失败通过 HTTP 502 返回，避免触发平台登录失效处理。

`log_tool_call` 是统一审计出口。MetaMCP 的 search、execute、pinned tools、工作流辅助工具和脚本调用都必须可关联 log_id。

MetaMCP `/mcp` 每个请求按 profile/workflow 上下文创建 request-scoped 工具集，底层 transport 使用 stateless 模式。不要缓存包含动态工具注册的 server 实例，避免跨请求上下文泄漏。

`capability_hub/execute_arguments.py` 负责通用 `execute` 的无损参数归一化与 Schema 校验。`CapabilityFastMCP.call_tool` 在 SDK 解析前保留平铺字段，`CapabilityService.execute_mcp` 在统一审计范围内校验当前可见工具 Schema；直接工具与内部调用沿用各自参数契约。禁止自动解包疑似错写的包装字段、覆盖冲突值或通过类型强转修复调用；Schema 引用不允许联网解析。


Claude 执行适配和 SDK 已移除；新安装默认 DSH，遗留 Claude 配置只读隔离并返回迁移提示，不能启动新 run，也不静默切换后端。新配置保存严格拒绝 Claude。

`profile use` / `profile sync` 不再写入 Claude 接入配置；保留 `profile unuse` 清理旧 MCP、Hook 与说明块，保留用户配置和历史数据。受管 Agent 的 Profile 正文写入 `AGENTS.md`。

`profile unuse` 交互列出当前项目和用户级已接入的 Profile，选择后只删除对应范围的 Agent Bridge MCP、托管 Hook 和说明块，保留用户自有配置；脚本调用使用 `--scope project|user --yes`。

顶层 MetaMCP 工具（除固定的 `search`、`execute` 外）由 `gateway/top_level_tools.py` 维护单一目录，并可在「系统设置 › 能力网关」中临时关闭。注册 tools/list、能力目录检索和对应内置能力执行必须共用该状态；不得只从 tools/list 隐藏而保留通用 `execute` 绕过路径。Profile pin 属于 Profile 配置，不纳入全局顶层工具开关。

## 文档知识后端

所有文档知识后端实现 `BackendAdapter`。应用层通过 `DocsKnowledgeService` 与 adapter 交互，不感知 Weknora、RagFlow、Mock 等具体类型。

可选能力使用独立、可运行时检查的 Protocol：

- `AgentManagementBackend`：列出/创建后端 Agent 和类型预设；
- `ManagedResourcesBackend`：初始化或修复后端托管资源；
- `DocumentReconciliationBackend`：读取异步解析状态，按实际发送的文件指纹核对上传结果；
- 基础 `BackendCapabilities` 只声明能力，不替代 Protocol 的真实实现检查。

后端专属 HTTP、鉴权、错误解释和自愈逻辑放在对应 adapter。未知或缺失 adapter 必须明确报错；Mock 只在显式 `type="mock"` 时使用，不能兜底配置错误。

PageIndex 后端及其 `pageindex` / `markitdown` 依赖已移除，新增/编辑和 `server.toml` 读取均不再接受 `pageindex`（旧配置读取时跳过并记录 warning，顶层 `default_backend` 指向 PageIndex 或未匹配已配置后端时同样告警，不改写用户文件）。升级到新版本后启动装配会在 registry 构建与服务就绪前执行一次性迁移 `remove_pageindex_v1`：删除当前确为 PageIndex 的 `backends`、关联 `backend_targets`/`backend_folder_mappings`/`sync_jobs`/`sync_states`，清空知识库 `default_backend_slug` 与 Profile `profile_resource_rules.retrieval_backend_slug` 对 PageIndex 的引用，并安全删除 `data/backend/pageindex/` 工作区目录（通过目录 fd + `O_NOFOLLOW` 逐级打开、拒绝跟随软链/越界/非普通条目、逐项统计）。对当前已属于非 PageIndex 后端的 slug（类型变更或删除后复用），只修复陈旧的 `pageindex` target 类型，不删除其同步数据或引用；没有 `backends`/`backend_targets` 行可佐证的孤儿引用不猜测清理，由管理员手工修正。迁移以 `data_retention_meta` 中 `remove_pageindex_v1` marker 守卫，重复启动幂等；磁盘清理被拒绝（软链/非普通条目）或出错时不写 marker，下次启动重试。不得删除知识库、文档、原始归档、非 PageIndex 后端或其他未知类型数据。

## 代码知识与记忆

`CodeGraphService` 管理仓库镜像、代码图查询和 Understand-Anything。正式索引后端统一为 `CodeGraphBackend`：CLI 负责 init/index/query/callers/callees/impact，MCP stdio 负责 Explore；两者使用同一个 CodeGraph 引擎。CLI 缺失、索引未就绪或调用失败时抛 `BackendUnavailable`，不得返回空数组冒充“无结果”。

旧 `codegraph_index_items` SQLite 文本索引已移除。启动迁移会删除这类可重建派生数据，并要求受影响仓库重新同步。仓库文件列表和文件内容直接读取 Git 镜像，不依赖 CodeGraph。

Memory 与文档/代码知识平级。旧 Claude Code Hook 接收接口保留兼容，不再安装新 Hook；claude-mem 替换由 #38 单独处理。claude-mem worker 是按需进程池；插件更新由独立多 job 的 `PluginUpdateScheduler` 管理。它与单 cron 的 `BaseCronScheduler` 语义不同，不要为了继承而继承。

记忆后端通过 `memory/backends.py` 的 Protocol 与 registry 接入，默认 claude-mem；
`memory/backend_config.py` 管理系统选择及脱敏凭据，禁止未知配置静默回退。
Hindsight 独立部署，每个区块绑定数据库持久化随机 bank。`memory/native.py` 在
Pi Web/TUI 与 DSH Web/TUI 启动时注入官方固定 0.8.7 原生插件，不额外注入 MCP；
DSH 的 web/tui 静态插件清单始终包含该包，安装不依赖记忆开关；关闭时由托管
`disabled` 配置阻止采集与原生工具注册。Pi 与 DSH 使用同一 npm 包的不同 entry。
DSH Bots 工作台按 #55 约定不安装 Hindsight 原生插件，不接入 `memory/native.py`；
其平台记忆仍可经 Profile MCP 能力平面使用。
通过独立配置关闭自动更新、seed、代码扫描和 Git 导入。插件会自动把 companion skill
同步到目标 Linux HOME（Pi 的 `.pi/agent/skills`、DSH 的 `.agents/skills`）。
`api/routes/memory_backend.py` 只放行 capability 绑定 bank 的必要 API；bank config
响应仅投影插件需要的字段，不透传模型凭据。实例启动时冻结上游配置，系统切换只影响
下次启动；运行时每次读写仍重新校验绑定与归属。原生记忆启用的工作台 MCP 请求隐藏
并拒绝重复的内置 memory 工具。旧 Claude Code Hook 不在 Hindsight 下写入 claude-mem。

`RetrievalProbeService` 为弱模型提供 Profile 范围的轻量路由探测。来源通过
`RetrievalProbeAdapter` 注册，领域服务只负责模型短句、并发 deadline、状态聚合和审计，
不按来源类型建立中心分发链。当前 full-probe 只装配 Artifact 来源，探测只返回资源级
命中计数和建议工具，不返回正文。供外部调用的 `POST /retrieval/probe` 与 Claude Code Hook 的
`POST /retrieval/hooks/claude-code/full-probe` 路由分离：CLI 只转发原始 Hook payload，
服务端使用系统配置的 OpenAI Chat 小模型提取 0–8 个短句，并按 Profile/session 结合最近 3 轮
历史去重（最多缓存 12 轮、30 天滑动 TTL），仅检索 current 工作流产出物；
抽取失败不得回退 Jieba 短词检索。服务端负责生成标准 `additionalContext` 输出并写入通用
Hook 审计（审计保留原始 prompt）。不再通过 `profile use` 安装 Hook；已有兼容 Hook 保留接收能力。
全量探测的 `UserPromptSubmit` Hook 必须保持同步（`async: false`），以便将
`additionalContext` 注入当前轮，不能改为后台异步执行。
旧 `CLAUDE.md` 托管块只由 `profile unuse` 清理，不再写入。

## Coding Agent

`CodingAgent` / `CodingAgentRun` 是统一契约，Codex、OpenCode、Pi、DSH 在 `agent_runtime/adapters/` 实现。`AgentService` 负责工作目录、Profile/MCP 配置、运行记录和事件持久化。

思考力度按后端配置（`server.toml` `[agents.<slug>]` 的 `effort`，管理后台 Coding Agent 配置区可编辑），各实现声明 `supported_efforts` 并由 registry 落盘前统一校验：Codex 走 `-c model_reasoning_effort`（minimal~xhigh）、Pi 走 `--thinking`（off~xhigh）、OpenCode 走 message payload 的 `variant`（取值由 provider 决定，不做枚举校验）、DSH 声明空集合（托管供应商路由不暴露 reasoning effort，配置即拒绝）。留空时完全不传参，保持各 CLI 默认行为。

Agent 运行观测也走统一规范化事件流：工具事件包含 `input`/`output`（短内容内联，超过阈值落到运行目录 `payloads/` 并返回安全相对引用），工具结果包含 `started_at`、`finished_at` 和 `duration_ms`；运行准备、后端执行、收尾和总耗时以 `stage` 事件记录。SQLite 保存可查询的摘要和完整事件列表，JSONL 负责运行中的实时追加和原始消息留档。

前端时间轴对长 payload 只展示预览，点击“查看”后在弹窗中按 Markdown 渲染，JSON 先格式化再展示，或使用只读 CodeMirror 对 JSON、HTML、Python、JavaScript 做语法高亮；工具输入、输出和模型详情即使是短内容也提供查看入口，完整内容加载后仍不直接塞回时间轴，避免大文本撑开页面。

Codex/Pi 的 JSONL 子进程生命周期统一由 `adapters/jsonl_cli.py` 管理，包括：

- 启动与 stdout JSONL 解码；
- stderr 收集和摘要；
- native message 可选转发；
- abort 的 terminate、等待、kill 升级。

各 adapter 只保留命令参数、协议事件映射和终态语义，不复制公共进程骨架。

OpenCode 使用 `opencode serve --port 0 --hostname 127.0.0.1` 的 server HTTP 模式。每次
Agent run 由 `adapters/opencode_server.py` 启动一个独立 server，等待监听地址和 HTTP 就绪后，
通过 `POST /session?directory=...` 创建会话，订阅
`GET /event?directory=...` 的 SSE，再调用
`POST /session/{id}/prompt_async?directory=...`。server 在 run 完成、失败、停止或超时后统一
回收；SSE framing 与 V1 事件映射分开，文本、工具、阶段、token 和 provider 耗时逐事件进入
统一事件流；reasoning part 的 provider 文本进入阶段事件 `detail`，由运行目录 payload 规则
负责长内容外置。结构化输出使用 OpenCode 的 `format.type=json_schema`，从
`StructuredOutput` tool part 的 `state.input` 提取。

DSH（DeepSeek Harness）通过标准 Agent Client Protocol 接入：每次 run 由
`adapters/dsh.py` 以目标 Linux 用户身份启动独立、短生命周期的
`dsh --profile acp --patch <模型路由>` 进程，JSON-RPC over stdio 完成
initialize → session/new → session/prompt（流式 `session/update`）→ session/close，
stdin EOF 即进程优雅退出。模型路由经 run 目录中的 `--patch` 覆盖 `dsh-acp` 行
（acp profile 的 shipped 行钉死 deepseek-official，必须以后到 patch 显式指定托管供应商）；
组级模型接入与 Linux 身份由 `dsh/agent_runtime.py` 的 resolver 从 DSH group 配置解析，
生成的模型接入条目（见下文 DSH Web Runtime 的模型接入）与 acp 路由行写入同一份 run
patch（后台 run 不依赖 Web Runtime 是否启动）。
`.mcp.json` 转换为 `session/new` 的 stdio/HTTP MCP 声明，Profile 能力平面照常经
MetaMCP 网关生效；权限请求按无人值守语义自动放行（沙箱仍由 DSH 执行）。协议差异：
无原生 JSON Schema（经 system prompt 回落）、无 USD 成本与 turn 计数、无子代理生命周期
事件、reasoning 经 `agent_thought_chunk` 映射为 thinking 状态事件；原始 ACP update 全量
进 `messages.jsonl`。DSH 侧 LLM provider 注册可能晚于 ACP 应答开始（启动竞态），adapter
对 `no adapter registered` 做退避重试，resolver 预创建标准 HOME 子目录以规避全新目录
下 provider 注册失败。
`updates()` 的 finally 收尾每步独立容错，`client.shutdown()`（stdin EOF → SIGTERM → SIGKILL）
必须无条件执行：prompt 结算失败时再次 await `settle_task` 会把异常从 finally 抛出并跳过
shutdown，导致失败 run 的 DSH 子进程泄漏。ACP 管道 `limit` 为 64 MiB（默认 64 KiB 会被大段
工具输出击穿），读取 stdout/stderr 遇超限行只丢弃该行并告警，不判死读取通道。

Agent run 的 `events.jsonl` 是可重放事实来源。`AgentService` 必须先将带单 run 递增
`event_id` 的事件 flush 到该文件，再交给进程内发布器分发给
`GET /agent-runs/{run_key}/events/stream`；不得让 SSE 路由轮询或自行写文件。连接以
`Last-Event-ID` 重放，慢订阅者发送 `resync_required` 交由客户端调用 REST 快照恢复。当前
server runtime 为单 uvicorn worker，进程内 hub 只适用于此模型；多 worker/多实例部署必须
在启用前更换为跨进程 broker 或共享日志实现。前端用 fetch 流携带
`X-Agent-Bridge-User`，不用无法附加该 Header 的原生 `EventSource`。

所有 Coding Agent 的结构化输出 Schema 统一按 JSON Schema Draft 07 传递和校验。历史
2020-12 Schema 中可无损转换的 `$defs` 和本地 `$ref` 会在 agent runtime 边界改写为
`definitions`；`unevaluatedProperties`、`prefixItems` 等无法无损转换的关键字必须明确拒绝，
不得静默降级为弱校验。

运行时间轴保留原始事件流的可追踪性，但展示层会将同一 `tool_use_id` 的工具调用与结果合并为
一个工具卡片，并将同一 `stream_id` 的文本增量拼接后展示，避免 SSE token 粒度造成大量碎片节点。

Agent runtime 配置暂时强制 `slug == type`。现阶段同 type 多 slug 没有实例级差异配置，不能提供真实价值；未来引入实例化配置后再扩展一对多模型。

## Agent 工作台（Workspace Runtime）

工作台入口使用原生单选控件选择 Agent、范围和能力平面。共享实例锁定能力平面时，
选择组同时禁用鼠标与键盘修改。

侧栏「Agent 工作台」主按钮进入 `/workspace` 选择页；同一行右侧的方形快捷按钮读取
浏览器记忆（`dshWorkspacePreference`）直接在新标签页进入上次的 Coding Agent，无历史
选择时禁用并提示「暂无历史选择」。快捷按钮与选择页共用 `lib/workspaceQuickEntry.ts`
的 `/workspace/live` 参数拼接，不得各自维护 query；快捷入口未显式指定 `mode` 时
不写死模式，由 `/workspace/live` 读取 `/agents` 可用性后决定默认/回退界面；快捷入口
不改变「选择页打开时不自动启动 Runtime」的约定。

「Agent 工作台」托管多个 Coding Agent 的交互式 Web 实例，当前支持
**DeepSeek Harness（DSH）**、**Pi Agent**、**DSH Bots**（`@kadaliao/dsh-bots`）
与 **Orca**（桌面 AppImage 的 `serve` / Web 模式）。

**Web 工作台统一 UA 守门**：`agent_workspace/web_mode.py` 定义
`ISOLATED_CLIENT_UA_PREFIX="AgentBridgeClient/"`、`ISOLATED_CLIENT_UA_TOKEN="AgentBridgeClient/1.0"`
与 `is_isolated_client_user_agent()`（大小写敏感、前后需边界/分隔符）。`WEB_WORKSPACE_ENABLED=True`
保留为总开关（显式 `False` 仍可一键全局关闭）。公开路由
`POST /api/v1/agent-workspace/workspace/authorize` 与 `/runtime/ensure`（含 `/api/v1/dsh/*`
别名）在 `mode=web` 时校验请求的 `User-Agent`，不满足抛 `ValidationError` 且不触碰 runtime；
`mode=terminal` 不受影响。`api/workspace_proxy.py` 对所有工作台前缀与逃逸请求（HTTP/WebSocket，
全部 Agent 个人/共享）统一校验同一 UA：HTTP 返回 403 中文提示页（`Cache-Control: no-store`），
WebSocket 以 1008 关闭。选择页模式按钮仍按 `WORKSPACE_MODE_ORDER` 排列为「远程浏览器」「网页终端」
「Web 工作台」；普通浏览器默认远程浏览器（不可用回退网页终端），Web 卡片可选中但主按钮变为
「复制隔离客户端链接」；隔离客户端内默认 Web（保留 Chrome 111+ 内核能力检查）并直接进入。
`POST /api/v1/agent-workspace/client/handoff`（登录 + 同源，普通浏览器可调）校验
`agent`/`scope`（含 `supports_shared`）、`sso_secret` 与能力平面可读性但不启动 runtime，
签发 5 分钟、一次性、只存 SHA-256 摘要的进程内票据（`agent_workspace/client_handoff.py`
`ClientHandoffTicketRegistry`，同一用户仅保留最新票据），`next_path` 白名单仅允许
`/agent-bridge/workspace/live?...&mode=web`（禁止开放重定向）；返回 `handoff_path`、
`handoff_url` 与 `expires_in_seconds`。`GET /agent-client/bootstrap?ticket=...` 先强校验隔离
客户端 UA（不满足返回 403 且不消费票据，防止误粘贴浪费/绕过），再校验 `sso_secret`（缺失
503 且不消费），消费票据后签发 12 小时 HttpOnly SSO Cookie（`secure=identity.config.cookie_secure`、
`SameSite=lax`、`Path=/`）并 303 跳转 `next_path`，响应带 `Cache-Control: no-store`、
`Referrer-Policy: no-referrer`；日志继续把 `ticket=` 脱敏为 `ticket=***`。`/agent-client`
必须加入 `RESERVED_PATH_PREFIXES`。`WorkspaceLiveView` 显式 `mode=web` 在普通浏览器内于授权前
拒绝并提示使用隔离客户端；缺省模式解析把普通浏览器的 Web 视为不可直接进入，保持
远程浏览器 → 网页终端回落，隔离客户端内 Web 优先。快捷入口未显式指定 `mode` 时由
`/workspace/live` 读取 `/agents` 的 `supports_browser`/`browser_available`/`supports_terminal`
决定默认/回退；默认远程浏览器启动失败且终端可用时提供「改用网页终端」；回退网页终端或改用
终端时将有效 scope 收敛为 `personal` 并同步路由 query（网页终端仅支持个人范围）；全部模式
不可用时展示错误与「返回工作台入口」。状态查询、停止与远程浏览器会话路由保持不变。

**专用隔离客户端（`desktop-client/`）**：独立 Electron 工程，不参与根 Python 与前端构建。
`config.js` 只读固定路径（打包态优先读取用户数据目录的 `config.json`、缺失时读取包内默认配置，开发态读取 `desktop-client/config.json`，忽略环境变量覆盖），
校验单个 `http://<规范 IPv4/IPv6>:<端口>`：按 CIDR 拒绝域名/`localhost`/https/凭据/路径/查询、十进制/十六进制/八进制/简写 IPv4、
非规范 IPv6 表示、未指定/广播/组播/保留/文档/丢弃专用地址（含 `100::/64`、`3fff::/20`、`2001:db8::/32`、`0.0.0.0/8`、
`100.64.0.0/10`、`198.18.0.0/15`），保留 RFC1918 私有地址、回环与正常全局单播；配置缺失/占位符/无效时显示中文配置指引页并全拒网。
网络与执行死锁：L1 `switches.js` 仅保留已在 Electron 45.8.2 Windows 发行 exe 核实的 `host-resolver-rules`
（`MAP * ~NOTFOUND, EXCLUDE <目标IP>`，零 DNS）、`disable-quic` 与 `unsafely-treat-insecure-origin-as-secure`，并在启动时校验
开关生效及 `localhost` 解析自检必须返回 `ERR_NAME_NOT_RESOLVED`（否则 fail-closed）；L2 `networkLock.js` **不启动任何本地监听端口**，
使用固定死胡同代理 `http://0.0.0.0:0`（端口 0 不可连接，不依赖假定无监听）与仅含 `<-loopback>;<目标IP>:<端口>` 的精确旁路规则，
经 `resolveProxy` 自检确认精确目标 `DIRECT`、同 IP 其它端口/域名均为 `PROXY 0.0.0.0:0` 且无 `DIRECT` 回退，叠加
`webRequest.onBeforeRequest` 白名单（仅同源 `http:`/`ws:`、同源 `blob:` 与 `data:`/`about:blank`）、UA `AgentBridgeClient/1.0`
（移除 `Electron/`）、无扩展与关闭拼写检查；L3 `tabManager.js`/`clientApp.js` 拦截主帧/子帧/重定向/外部弹窗（同源 `window.open`
转顶栏新标签，全项目禁止 `shell.openExternal` 并移除默认外链菜单）、下载完整 `getURLChain()` fail-closed、剪贴板权限白名单，
并通过 `webContents.setWebRTCIPHandlingPolicy` 与 CDP `Page.addScriptToEvaluateOnNewDocument` +
`Target.setAutoAttach(waitForDebuggerOnStart)` 在主帧/子帧/OOPIF/worker 等全部 target 脚本执行前移除 WebRTC 入口，
注入失败、脚本校验失败或 debugger detach 立即关闭标签；壳层运行在独立无网 `agent-bridge-shell` 分区，通过 `ResizeObserver`
同步顶栏/提示条/弹层高度；生产入口 `src/main.js` 不包含/不读取任何 E2E 测试环境变量与测试脚本，测试入口独立在
`test/e2e-main.js`（不进入生产包）；`clipboardWatch.js` 识别 `/agent-client/bootstrap?ticket=...`（SHA-256 摘要去重，命中后清空原剪贴板），
顶栏保留手动粘贴兜底；`scripts/package-win.mjs` 通过官方 Electron 运行时与 electron-builder 的 NSIS portable 目标无 Wine 交叉构建 Windows x64 单文件 EXE，
支持 `--output-dir` 输出到独立目录（避免覆盖旧包）。`scripts/package-verify.mjs` 校验源码一致、无测试入口与关键开关字符串后，打包器输出 `AgentBridgeClient-win32-x64.exe`，部署到 `<AGENT_BRIDGE_ROOT>/downloads/` 供登录用户下载。

架构分两层：

- `agent_workspace/` 是**通用 runtime**：进程生命周期、状态文件、端口分配、就绪探测、
  uid/gid 切换、进程树+环境标记回收、空闲回收、`recover`/`stop_all`、capability
  记账与 personal/shared 的 runtime key 解析。
- 每种 Agent 实现 `WorkspaceAgentAdapter`（`agent_workspace/adapters/`）并注册到
  `ADAPTERS`：DSH 保留插件首装、`--patch` 模型/能力平面覆盖层、首访 token 捕获；
  Pi 负责目录隔离、`models.json`/`settings.json`/`mcp.json` 合并、启动契约与鉴权；
  DSH Bots 继承 DSH adapter，只替换独立 DSH_HOME、插件集、端口段、进程标记与
  代理前缀；Orca 负责 `ORCA_USER_DATA_PATH`/`ORCA_USER_DATA` 隔离、`serve`
  命令与就绪配对入口捕获、浏览器端配对 endpoint 改写引导页。服务、路由与代理按
  `agent` 参数分发，**不写中心 `if/elif`**。

配置分层（四种 Agent 共享，`dsh/config.py`）：`DshConfigService` 负责全局运行配置
（DSH/Pi/Orca 各自的启动命令模板、空闲阈值、公共 Base URL、自动获取的可选模型目录与单次输出上限）与组级配置
（`linux_user` / `default_model` / `api_key`）的校验、脱敏与 edit_token 并发保护。
组级 Linux 用户映射在四种 Agent 间共享，不重复配置。

`dsh/` 是 DSH 专属包：`DshRuntimeService` 现在是通用 runtime + DSH adapter 的薄壳
（并保留 DSH 首访 token 入口维护）；`injection.py` 负责把模型接入写进 DSH 原生配置；
`DshBotRuntimeService` 通过类属性替换 adapter 与状态目录复用同一生命周期。
`/api/v1/agent-workspace/agents` 返回每个 Agent 的 `supports_shared` 与
`supports_terminal`；dshbot 与 orca 仅 web（`supports_terminal=false`），前端据此禁用终端模式。

### DSH Bots 工作台

DSH Bots 入口与 DSH、Pi 并列，使用 `@kadaliao/dsh-bots@0.26.1` 作为 DSH Web 的
Bot 功能层。它完整复用 DSH 的启动命令模板、模型与能力平面 `--patch`、首访
token→Cookie 换取的代理流程以及进程/空闲回收，但必须隔离：

- **独立 DSH_HOME**：`<linux home>/.config/dshbot/<runtime-owner>/`（个人 = 业务
  用户，共享 = Linux 用户）。Bots 团队/会话/看板数据取自 DSH_HOME，因此与普通
  DSH 工作台完全隔离；不得与 `dsh-plugins.txt` 的 DSH_HOME 混用。
- **独立 profile 插件集**：Bots 是 DSH web profile 插件（依赖 web profile 的
  `sessionController`），因此 dshbot 在自己的 DSH_HOME 里仍使用 shipped `web`
  profile，但插件集由 `plugins.read_bot_workspace_plugin_list()` 生成：通用 Web
  插件名单排除 `@vectorize-io/hindsight-coding-agents` + `dshbot-plugins.txt`
  （目前只钉 `@kadaliao/dsh-bots@0.26.1`）。普通 `dsh-plugins.txt` 的 Hindsight
  条目保持原样；dshbot 不安装 Hindsight 原生插件，不接入 `memory.native`。
- **独立 runtime 维度**：状态/日志目录 `dshbot-runtimes`、端口 `48800-48849`、
  进程标记 `AGENT_BRIDGE_DSHBOT_RUNTIME`、代理前缀个人
  `/agent-workspace-dshbot/` 与共享 `/agent-workspace-dshbot-shared/`。前缀同样
  进入 `RESERVED_PATH_PREFIXES` 与 `PROXY_PREFIX_ROUTES`；根导航 token 换取与
  刷新按 agent 解析对应 runtime，不得固定读 `service.dsh`。
- **仅 Web**：DSH Bots 不注册 `TERMINAL_ADAPTERS`，终端路由返回明确校验错误；
  `workspace_runtime("dshbot", mode="terminal")` 不得返回其他 Agent 的终端。

### Orca 工作台

Orca 是桌面 IDE，但 AppImage / 安装包内置静态 Web 客户端（`web-index.html` +
`assets/`），`orca-ide serve`（或 `<AppImage> serve`）在同一回环端口提供静态
页面与 WebSocket RPC。工作台复用通用 runtime，并补充：

- **启动命令**：全局运行配置新增 `orca_command`（默认
  `orca-ide serve --port {port} --bind 127.0.0.1 --json`；只支持 `{port}` 占位符）。
  写路径严格校验模板（必须包含 `{port}`、无未知/带格式占位符、换行、未闭合花括号或
  引号，并验证 `format(port=...)` 与 `shlex.split`）；读取已存配置保持宽松（异常值
  不阻断全局配置读取、DSH/Pi 启动或空闲回收，启动 Orca 时再明确报错）。
  `--json` 输出 `orca_server_ready` 行，其中 `pairing.url` / `webClientUrl` 是配对
  入口；管理员改用 AppImage 路径时 AppRun 会把 `serve` 路由到内置 CLI。不要附加
  `--no-pairing` 或 `--supervise`（后者会隐藏配对 URL）。缺少静态
  Web 客户端（如仅 server 的 tarball）时启动明确失败并回收进程。部署机需预装含静态
  Web 客户端的 Orca 桌面发行包（AppImage/.deb/.rpm）；Linux AppImage 需 FUSE
  （`/dev/fuse` + `libfuse2`）或 `--appimage-extract` / `APPIMAGE_EXTRACT_AND_RUN=1`
  解包，并需 GTK/Electron 运行库（Ubuntu/Debian：`libgtk-3-0 libatk1.0-0
  libatk-bridge2.0-0 libatspi2.0-0 libgbm1 libasound2 libcups2 libxcomposite1
  libxdamage1 libxfixes3 libxrandr2 libcairo2 libpango-1.0-0 libnss3 libxkbcommon0
  libxshmfence1 libxss1 libxtst6 libsecret-1-0`；24.04 部分包名带 `t64` 后缀，可用
  `ldd` 检查缺失库），文件对组映射 Linux 用户可执行；`ORCA_USER_DATA_PATH` 需本地盘（不支持
  Unix socket / SQLite 共享内存的 NFS 会启动失败）。未安装 Orca 时入口仍显示，点击
  会明确报错而非阻塞服务启动。
- **隔离**：`ORCA_USER_DATA_PATH` 与 `ORCA_USER_DATA` 指向
  `<linux home>/.config/agent-bridge/orca/<runtime-owner>/`（个人 = 业务用户，共享 =
  Linux 用户；0700），Orca 的项目、worktree、终端、标签页、设备与会话状态都落在
  该目录。状态目录 `orca-runtimes`、端口 `49000-49049`（远程浏览器保持
  `48900-48949`，工作台端口段须互斥并由护栏测试守护）、进程标记
  `AGENT_BRIDGE_ORCA_RUNTIME`、代理前缀个人 `/agent-workspace-orca/` 与共享
  `/agent-workspace-orca-shared/`；进程回收按主进程 + 后代 + 环境标记覆盖 Orca
  脱离父进程的终端 daemon 与终端。运行日志以追加模式写入且创建/重开均收紧到
  0600；启动只扫描启动前日志偏移之后的新输出并校验端点端口与本次分配端口一致，
  新输出 `pairing.available=false` 立即失败（不回溯上次运行已作废的配对入口）。
- **鉴权与代理**：Orca Web 客户端由浏览器持有配对设备 token 完成 WebSocket E2EE
  握手，代理不能注入 Cookie。根导航 `/agent-workspace-orca/` 由 adapter 的
  `browser_bootstrap_html` 返回引导页：服务端解码并剥离内部回环 `endpoint` 后再
  下发（HTML 不含 `127.0.0.1:<port>` 或原始配对 URL），解析失败显示可读错误而不是
  跳转原始回环地址；响应带 `X-Frame-Options: SAMEORIGIN`、
  `Content-Security-Policy: frame-ancestors 'self'`、`Referrer-Policy: no-referrer`
  与 `X-Content-Type-Options: nosniff`。浏览器把配对入口 `endpoint` 改写为
  `ws(s)://<bridge>/<prefix>/ws` 后跳转 `web-index.html#pairing=...`；配对 URL 存于
  0600 runtime 状态文件与浏览器本地存储，不进入用户态 API 响应，失败日志摘要与
  聚合日志对 `orca://pair?code=`、`#pairing=`、`deviceToken` 脱敏。`pairing_entry()`
  在状态缺少配对入口时按启动偏移重扫日志自愈，仍不可得则告警并回落上游页面。
  静态资源 `/assets/**` 与 WebSocket 均经站内代理，浏览器不接触动态端口；所有
  工作台 WebSocket（含前缀路由 `/agent-workspace-orca*/ws`）在入口强制同源 Origin
  校验（缺失或跨域以 1008 关闭）。引导页会在登录态 HTML 中下发配对 offer 的
  `deviceToken`/`publicKeyB64` 字段（剥离回环 endpoint 与裸配对 URL），文档不得声称
  这些字段不进入浏览器响应。Orca 仅提供 Web 工作台（需在专用隔离客户端中打开，或经远程浏览器
  使用），不注册 `TERMINAL_ADAPTERS`；远程浏览器会话 schema 与 `ALLOWED_NEXT_PREFIXES`
  必须覆盖 `orca` 与 `/agent-workspace-orca/`、`/agent-workspace-orca-shared/`，进入时先按
  所选 Profile/范围授权并启动/复用 Orca runtime。
- **托管默认设置**：Orca 启动前无论是否选择 Profile、个人/共享范围，都要把当前
  Profile 的 `settings` 文档托管为 `agentDefaultSurface: "chat"` 与
  `disabledTuiAgents` = Orca v1.4.318 全部 47 个 TuiAgent 除去 `dsh`、`pi`、
  `opencode2` 的 44 个（使新建会话/Agent 默认 Chat 且仅启用这三个 Agent）；
  `defaultTuiAgent` 与其他用户设置不覆盖。状态写入独立
  `<config_dir>/.agent-bridge/orca-defaults-state.json`（0600，记录 `profile_id`/
  `store_kind` 与原值），与能力平面 `capability/state.json` 分开；停止、回收、
  启动失败、Profile 切换时统一调用 `restore_orca_workspace_injections`，只恢复
  仍等于注入值的键，运行期间用户显式修改的值保留。每次启动都会重新注入托管默认，
  恢复不清除用户修改但下次启动仍回到托管默认；文档必须如实说明这一行为。
  Orca Web 客户端 v1.4.318 从浏览器 `localStorage["orca.web.settings.v1"]` 读取
  界面默认交互面与 Agent 启用列表（Host Profile 字段只影响 Host 自启会话），
  因此根导航 `browser_bootstrap_html` 必须在跳转 `web-index.html` 前合并写入
  `agentDefaultSurface: "chat"` 与 `disabledTuiAgents`，并用
  `localStorage["agent-bridge.orca.defaults.v1"]` marker 记录上次托管注入值：
  首次进入及当前值仍等于上次注入值时更新，保留用户在浏览器里显式改过的单个键；
  个人与共享前缀都必须生效，禁止只改 Host Profile 而声称 Web UI 默认已切换。
- **能力平面注入**：Orca 与 DSH/Pi 一样选择/切换 Profile 并签发 capability；
  `agent_workspace/orca_injection.py`（编排与状态恢复）、
  `agent_workspace/orca_profile_store.py`（Orca Profile 存储安全读写）与
  `agent_workspace/orca_harness.py`（Pi/OpenCode/DSH 隔离配置）协作，在 Orca
  **停止且进程确认退出后**合并
  `<ORCA_USER_DATA_PATH>/profiles/<active>/profile-state.db` 的 `settings` 文档
  （按修订号 + SHA-256 文档哈希写入；首次无库时按 v3 schema 创建并写 `.authority`，
  遗留 `orca-data.json` 则改 JSON），只改并记录以下子键，其他 harness 设置与
  `agentCmdOverrides` 原样保留：
  - `agentDefaultEnv.pi.PI_CODING_AGENT_DIR` → 持久镜像目录
    `<config_dir>/.agent-bridge/pi-agent`；软链镜像用户真实 Pi 目录已有条目并写入
    合并 `mcp.json`；切换级别只覆盖托管条目；
  - `agentDefaultEnv.opencode.OPENCODE_CONFIG` 与
    `agentDefaultEnv.opencode.XDG_STATE_HOME` → capability 目录内合并配置与独立
    state 目录（OpenCode 2.x 的 `service.json` 常驻服务按 runtime 隔离，避免同组
    共享 Linux HOME 串话；不改写 Orca 管理的 `OPENCODE_CONFIG_DIR`/
    `ORCA_OPENCODE_CONFIG_DIR`）；用户配置支持 JSONC 注释与尾逗号，解析失败明确
    抛 `ValidationError`，不得静默清空；
  - `agentDefaultEnv.dsh.DSH_HOME` 与 Orca 进程环境 `DSH_HOME` → 持久镜像目录
    `<config_dir>/.agent-bridge/dsh-home`；镜像源 DSH_HOME 条目，读取源
    `cordis.patch.yml` 后追加带标记的 0600 MCP 行（源为非空 flow 序列时告警跳过）。
    DSH TUI 与 Orca DSH Native Chat（ACP，忽略 `agentCmdOverrides`）都加载
    `$DSH_HOME/cordis.patch.yml`，因此不修改 `agentCmdOverrides.dsh`；新 Native Chat
    记录隔离 DSH_HOME，启用能力平面前已创建的旧 Chat 仍保留原 DSH_HOME（不注入）。
  **安全边界**：用户设置或用户目录来源的路径（Pi/DSH 源目录、OpenCode 源配置）
  必须逐段无软链、位于 `identity.home` 内且归属 `identity.uid`（越界/软链/跨用户
  直接跳过或报错），绝不修改或 chmod/chown 用户源目录；所有托管写入位于
  `<config_dir>/.agent-bridge/`（根目录与逐段路径禁止软链）。SQLite 主库与
  `-wal`/`-shm`/`-journal` 打开前后均 `lstat` 拒绝软链并使用 URI `nofollow=1`，
  权限收紧一律经 `O_NOFOLLOW` 文件描述符 `fchmod`/`fchown`。
  capability token 只经 Orca 进程环境 `AGENT_BRIDGE_ORCA_CAPABILITY` 传给子进程
  （Pi `${...}`、OpenCode `{env:...}` 展开，DSH patch 沿用直写 0600 文件），不写入
  Orca 设置库或 Pi/OpenCode 配置。`state.json` 记录 `profile_id` 与 `store_kind`，
  恢复精确回写注入时的 DB/JSON，不随 active profile 切换找错库。停止/回收/清空时
  恢复仍等于注入值的原设置、移除 Pi/DSH 镜像中的注入条目但保留持久镜像空壳（避免
  Orca 固化在 Native Chat 会话记录中的目录失效），并删除 capability 目录；运行期间
  用户自行修改的键保留当前值。通用 `_stop_state` 仅在进程确认退出后调用
  `on_stopped`/删除状态，`_terminate_pid` 在 SIGKILL 后仍有存活进程时返回失败，
  Orca adapter 的 `on_stopped` 也会复核主进程与标记进程存活。`PopenDshLauncher`
  将缺失/不可执行文件转为明确 `ValidationError`。Orca 的模型接入仍沿用 Orca 自身配置。
  Orca 的配对链接在 runtime 存活期间可重复用于多个浏览器（`orca pair --rotate`
  才会替换未使用 offer，已配对客户端保持访问），共享工作台多成员复用同一静态
  链接；多浏览器同时真实配对尚未端到端验证，列入已知未验证项。

DSH 插件版本钉在兼容 `@deepseek-ai/dsh@0.2.2-rc.5`（不升 0.3.0）的最新版本：
`dsh-better-sidebar@0.33.0`、task-board/skill-explorer `0.4.21` 等（0.35.x / 0.4.28
要求 DSH ≥0.3.0，会被 DSH 0.2.2 的兼容性预检拒绝）。

### 网页终端

终端顶部“重新进入”左侧支持“深夜 / 海洋 / 暖纸”配色（默认深夜），即时切换且不重启会话；
选择保存在浏览器 localStorage，Pi 与 DSH 共用，刷新后恢复，不上传服务端。

终端进入后先选择启动目录，默认取所属小组映射 Linux 用户的 home（例如
`/home/zhangsan`）；支持输入路径或逐级浏览，确认后才启动。选择原目录复用
现有会话，切换目录重新启动当前个人终端。左侧文件栏可折叠，支持在所选目录
内浏览、刷新、上传和下载；单文件最多 32 MiB，同名不覆盖，软链不可进入或下载。
文件操作经统一 launcher 以对应 Linux 身份执行，不继承平台密钥环境；用目录 fd
与设备/inode 快照防止软链、`..` 和根目录替换逃逸。文件根不会随 Agent 自行 cd 改变。


`mode=terminal` 当前仅支持 personal。`TERMINAL_ADAPTERS` 注册 DSH/Pi TUI adapter，
`TerminalRuntimeService` 复用公共 runtime 的身份、状态、端口、capability 与回收，
`workspace_runtimes` 汇总 Web/终端生命周期，`workspace_agents` 保持原 Web 目录。
终端的配置目录与环境标记独立于 Web（`AGENT_BRIDGE_DSH_TERMINAL_RUNTIME` /
`AGENT_BRIDGE_PI_TERMINAL_RUNTIME`），MCP capability 槽位也彼此独立。

`terminal_server.py` 在目标用户身份下以 POSIX PTY 托管固定 Agent 命令。控制终端的
setsid/TIOCSCTTY 在独立 Python helper 中完成，禁止 preexec_fn；本机 bridge 用每次
启动随机秘密鉴权，秘密只在环境及 0600 状态文件存在，启动 Agent 前从环境移除。
浏览器 WS 入口必须校验同源 Origin 和登录，组归属/Profile/能力授权变化会拒绝连接；
输入时与每 20 秒复核，ping 不刷新空闲计时。禁止接受任意命令/端口/目标 URL。

断线语义：Agent 退出时 `terminal_server.py` 先发 `{"type":"exit"}` 再以 4000 收尾，
并等待约 1 秒让结束帧发出后再让 uvicorn 退出；终端已回收、归属或能力平面失效由代理
回 4001，登录失效仍是 1008。前端把 4000/4001/4009/1008/1013 视为终态并提示关闭
页面，只对 1000/1011 等链路异常做最多两次退避重试；重试计数只在连接稳定存活 10 秒后
重置，重试前先探测 runtime 状态。PTY 写入遇到 EIO 表示 Agent 已退出，必须标记会话
结束走结束帧，不能抛成未处理异常或无限自旋。

每个会话只有一个可写连接；输出队列与重放缓冲分别有界，慢连接主动断开。断线
保留 120 秒，超时回收，运行退出由 UI 明确显示；服务重启时统一回收终端遗留实例。
公共 `process_cleanup.RuntimeProcessController` 供 Web runtime 与 PTY bridge 共用，
终端自动退出也必须执行后代树 + Linux 环境标记孤儿回收与 SIGKILL 升级。PTY 子进程
额外继承随机 `AGENT_BRIDGE_TERMINAL_SESSION` 标记，只匹配本会话且排除 bridge 本身；
主 Agent 已退出也不得跳过清理。
默认 DOM renderer；xterm 6.0.0 + fit 0.11.0 固定版本，modernTargets/build target
均为 chrome90，不依赖运行时注入 API 垫片。Web 入口和直达页共用 Chrome 111 基线
与必要特性检测。入口在模式按钮旁显示各模式不可用的原因。

DSH TUI 插件锁 `dsh/dsh-tui-plugins.txt` 与 Web 锁分开，profile=tui；适配器复用
公共插件安装/指纹逻辑，但必需 TUI 插件缺失必须失败，并在报错中给出已安装旧版本
与要求版本不匹配（可能触发 `skipping profile bundle`）及旧 profile 清理建议。
社区 TUI 的 HOME/.dsh-tui 偏好不能按 DSH_HOME 隔离，因此使用独立 HOME；
模型与 MCP 仍复用公共覆盖层。
TUI 插件版本同样钉在兼容 `@deepseek-ai/dsh@0.2.2-rc.5` 的
`@deepseek-harness-tui/dsh-tui@0.21.3`，Hindsight 条目保持 0.8.7 不变。

### 远程浏览器

Agent 工作台选择页在 Web / 网页终端之外提供「远程浏览器」模式，在新标签页打开
`/workspace/live?mode=browser` 后启动当前业务用户的 LinuxServer Chromium 容器并跳转
`/agent-browser/`（Selkies WebSocket 流）。容器生命周期集中在
`agent_workspace/browser_service.py` 的 `BrowserContainerService`：每业务用户至多一个
容器、按需启动、每用户加锁防并发重复创建、状态写入 `run/browser-runtimes/<user-key>.json`
（0600，路径键为安全前缀 + 哈希，启动前预写以便崩溃恢复）、空闲回收守护线程（默认 30 分钟，配置驱动）、启动
`recover()` 清理受管容器与状态、退出 `stop_all()` 作为 `ShutdownStep`。为让未使用该
功能的部署与单元测试启动期不执行 Docker 命令，`recover()` 仅在存在遗留状态或
`run/browser-runtimes/.managed` 标记时访问 Docker。受管容器固定标签
`com.agent-bridge.managed=true` / `com.agent-bridge.browser=true` /
`com.agent-bridge.browser.root=<root hash>`；容器运行时不可用、镜像缺失或功能关闭时
`availability()` 返回明确原因，`/agents` 暴露 `supports_browser` / `browser_available` /
`browser_unavailable_reason`，会话启动返回明确领域错误，不影响 Web 与终端工作台。

**远程容器运行时阶段 A（CPU 软件编码 + SSH 仅管理操作 + 直连远端端口）**：默认所有用户运行位置为
`local`，本地行为不变。新增 `agent_workspace/browser_remote.py`（`RemoteBrowserConfig`、
`SSHTransport`、`SSHBrowserRuntime`）：全部远端 `docker`/`podman` 生命周期
（run/inspect/rm/ps/list/logs/exec/network/image）与受管文件写入等**管理操作**经 SSH 完成，
使用 `BatchMode=yes`、`StrictHostKeyChecking=accept-new`、持久
`run/browser-remote/known_hosts`、`IdentitiesOnly=yes`、私钥路径与超时；SSH 私钥只保存
路径（API 仅返回 `browser_remote_ssh_key_path_set`，不得进入日志、前端或实例列表）。
**浏览器流量（Selkies HTTP/WS、就绪探测）不走 SSH 端口转发**：远端容器把 Selkies 端口
发布到远端宿主机 `0.0.0.0:<remote_port>:3000`，Agent Bridge 的 `/agent-browser/**` 代理、
`_probe` 与 WebSocket 握手直接连接 `http://<远端可达主机>:<remote_port>`。
管理员配置在 `dsh_runtime_config`：`browser_remote_ssh_target` / `browser_remote_ssh_port`
（22）/ `browser_remote_ssh_key_path` / `browser_remote_proxy_host`（可选；留空沿用 SSH 目标
主机，IPv6 规范为 `[addr]`）/ `browser_remote_data_root`
（`/var/lib/agent-bridge/browser`）/ `browser_remote_home_root` /
`browser_remote_port_pool`（`58900-58949`）/ `browser_remote_cpus`（4 整数）/
`browser_remote_memory_mb`（8192，界面 GB 小数）/ `browser_remote_internal_base_url`
（远端必填、不回落 `host.docker.internal`）；读取宽松回落旧值、写入严格校验、编辑令牌
快照包含私钥路径原值；派生 `browser_remote_configured`。管理员状态摘要接口
`GET /api/v1/agent-workspace/browser/remote-status`（仅管理员）不含私钥路径。用户运行位置
偏好存 `browser_user_preferences.runtime_location`（默认 `local`），与分辨率共用
`GET/PUT /api/v1/agent-workspace/browser/preferences`；远程未配置时选项禁用/拒绝保存，
已保存规则在配置缺失时回落本地。远端挂载源 `<remote_home_root>/<linux_user>` → 容器内
`identity.home`；远端数据根下按用户键写 `profiles/<key>`（`/config`）、`policies/<key>`（目录
0700/策略 0600）、`secrets/<key>.selkies-password`（0600）与 `wm-rc.xml`（0644），按映射
uid/gid 写入；写入/建目录/删除在单次远端脚本内逐段以 `-L`/`-d` 校验全部祖先（拒绝软链/
越界/非目录），并在 `chown`/`chmod`/`mv`/`rm` 前重检祖先与目标类型，临时文件同目录
`mktemp` 后改名。实现仍基于 shell 路径操作而非内核目录 fd/openat，同 uid 并发替换的
TOCTOU 窗口不能完全消除，远端 root 管理员、同 uid 用户与共享存储属受信边界。远端端口池
在远端宿主机分配并做端口冲突探测（占用则跳过/改选，启动失败清理并报错）；状态记录
`runtime_kind`/`remote_endpoint`/`remote_proxy_host`/`remote_proxy_target`/`port`
（`port` 与 `remote_port` 均为远端发布端口）；旧状态中的 `tunnel_pid` 等本地转发字段在读取
时忽略并清理，不尝试终止任何进程。`SELKIES_ALLOWED_ORIGINS` 必须使用代理实际连接的 target
origin（`http://<proxy_host>:<remote_port>`），随机 Selkies Basic Auth 保持不变；代理 HTTP
与 WS 的 Host/Origin 均与 target 一致。因为远端端口监听在远端 `0.0.0.0`，部署必须用防火墙
只允许 Agent Bridge 管理机访问远端端口池。引导票据记录实际生效内部地址的 scheme，SSO
Cookie `Secure` 按远端用户实际远端内部地址决定（旧票据按用户运行位置推导），覆盖本地/远端
混合 http/https。运行位置、远程配置、分辨率、资源与内部地址纳入 `config_digest`；切换运行
位置停止旧运行时容器并重建，不迁移容器数据；不同运行位置状态互不混用；远端不可达时明确
报错并保留本地状态与其他用户容器，`recover()`/`stop_all()` 不确认远端删除前保留状态。
阶段 A 远端不传 GPU 参数、不探测远端 GPU，本地 GPU 逻辑不变；禁止 `--privileged`、
`--network host`、docker.sock 与放宽 TLS。未在真实远端 SSH 主机/Docker/Podman 端到端实测，
远端 GPU 透传属阶段 B。

容器固定使用 `lscr.io/linuxserver/chromium:version-4e17f678`（默认镜像，升级时同步
更新常量并真实运行验证），参数必须包含 `--shm-size=1gb`、内存/CPU/pids 上限与
`--security-opt no-new-privileges`，**禁止** `--privileged`、`--network host` 或挂载
docker.sock；本地模式 Selkies 端口只发布到 `127.0.0.1:48900-48949` 动态端口（远程模式发布到
远端宿主机 `0.0.0.0:<远端端口池端口>:3000`，由防火墙只放行 Agent Bridge 管理机，见上）。
每次启动生成随机 Selkies Basic Auth 密钥（只存 0600 状态文件、0600 临时密钥文件与内存，列表接口
不得返回密钥），环境固定 `CUSTOM_USER=agent-bridge`、`SELKIES_ENABLE_BASIC_AUTH=true`、
`SELKIES_BASIC_AUTH_PASSWORD_FILE=/run/agent-bridge-selkies-password`（密钥文件只读挂载）
与 `SELKIES_ALLOWED_ORIGINS`（本地为 `http://127.0.0.1:<port>`，远端为代理直连的
`http://<proxy_host>:<remote_port>`）；代理 HTTP 转发和 WebSocket 握手
必须注入该 Basic Auth（与平台身份/Cookie 隔离，禁止透传平台 Cookie 或身份头）。容器
必须加入按数据根隔离的独立 bridge 网络：Docker 路径强制
`com.docker.network.bridge.enable_icc=false` 禁止容器间通信，已存在同名网络但未关闭
ICC 时明确失败；Podman 路径（`AGENT_BRIDGE_DOCKER_BIN=podman` 或 podman-docker 的
`docker` 兼容命令，按可执行文件名/软链/版本输出检测并缓存）不支持 `enable_icc`，
改为 `network create --driver bridge` 加 `network inspect` 存在性检查（不传
`enable_icc`，并发复查语义与 Docker 一致），明确降级为不在网络层阻断同网络容器互访，
仍以每容器随机 Selkies Basic Auth 为主要认证边界（Podman `--opt isolate` 只隔离不同
bridge 网络，不等价于 ICC=false，且旧版本不支持，不传该参数）；首次记录降级告警，可用性 `docker`
字段返回 `runtime` 与 `network_isolation`（`icc_disabled`/`basic_auth_only`），实例状态
记录 `container_runtime`。Podman 版本探测依次尝试 `version --format
'{{.Client.Version}}'`、`.Server.Version` 与 `--version`（本地 Podman 可能没有 Server
段）；停止容器时 Podman 先 `stop -t 2` 再 `rm -f`（避免 4.9.3 下 `rm -f` 停止
Chromium 超过 10 秒停留在 Stopping），Docker 保持 `rm -f` 原行为，已不存在容器
（`no such container`/`no container with name or ID` 等）视为已清理；`stop_user_session`
在执行期间标记用户为 stopping 且清理失败时保留短时冷却，工作台代理 `_resolve_target`
在目标未运行时检测该标记并跳过按需启动，避免残留容器把刚停止的 runtime 拉起。环境另固定 `PUID`/`PGID`（组
映射 Linux 用户）、默认中文语言环境 `LANG=zh_CN.UTF-8` / `LC_ALL=zh_CN.UTF-8` /
`LANGUAGE=zh_CN:zh`（定义于 `browser_service.py` 的 `BROWSER_LOCALE`/`BROWSER_LANGUAGE`；
LinuxServer 入口在设置 `LC_ALL` 时派生 `LANGUAGE`/`LANG` 并对缺失 locale 执行 `localedef`，
固定镜像已含 Noto Sans CJK 中文字体，仅作用于远程浏览器容器）、默认低画质仅视频流参数（`SELKIES_VIDEO_CRF=40,5-50`、`SELKIES_FRAMERATE=20,8-240`，Selkies 2.3.1 `<初始值>,<最小>-<最大>` 语法：默认初始 CRF 40、帧率 20，侧栏视频设置可调整并立即生效、按浏览器 localStorage 持久化；`SELKIES_MANUAL_WIDTH`/`SELKIES_MANUAL_HEIGHT`/`SELKIES_MANUAL_RESOLUTION` 由 `browser_resolution_env` 按当前业务用户的远程浏览器分辨率偏好生成（保存在服务端 `browser_user_preferences` 表，通过 `GET/PUT /api/v1/agent-workspace/browser/preferences` 读写，按用户隔离；支持 `auto`、`1280x720`、`1600x900`（默认）、`1920x1080`）：固定分辨率写对应宽高并设 `SELKIES_MANUAL_RESOLUTION=true`（Selkies 2.3.1 手动分辨率会令 `manual_resolution.locked=true` 并禁用/忽略侧栏分辨率调整，无法同时固定默认分辨率且开放界面调分辨率）；`auto` 只写 `SELKIES_MANUAL_RESOLUTION=false` 且**不传** `SELKIES_MANUAL_WIDTH`/`SELKIES_MANUAL_HEIGHT`（Selkies 2.3.1 只要看到任一宽高设置即锁定手动模式，即使 `SELKIES_MANUAL_RESOLUTION=false` 也忽略客户端 resize；实测仅写 false 时 1280×720/1024×768 均可动态调整），由 Selkies 跟随客户端窗口动态调整；分辨率偏好纳入 `config_digest`，容器运行期间不热改，偏好变化后下次进入会停止旧容器并重建（home 与 `/config` 保留），`BROWSER_MANAGED_CONFIG_REVISION=9` 使升级前容器下次进入重建一次以应用受管流参数、HTTP 不安全来源放行规则与隔离客户端 UA 启动脚本；容器另把 `run/browser-runtimes/agent-bridge-ua`（一行 `set -- "--user-agent=Mozilla/5.0 ... Chrome/156.0.0.0 Safari/537.36 AgentBridgeClient/1.0" "$@"`，0644；远端写远端数据根同名文件）只读挂载到 `/etc/chromium.d/agent-bridge-ua`，由镜像 `/usr/bin/chromium` 在解析参数前 `source /etc/chromium.d/*` 并以带引号 `"$@"` 启动真实二进制，禁止把含空格 UA 放进未加引号的 `CHROME_CLI`；不设 `SELKIES_ENCODER`；关闭 `SELKIES_AUDIO_ENABLED`/`SELKIES_MICROPHONE_ENABLED`/`SELKIES_WEBCAM_ENABLED`/`SELKIES_GAMEPAD_ENABLED` 并设 `NO_WEBCAM=true`/`NO_GAMEPAD=true`；保留 `SELKIES_ENABLE_SHARING=true|locked` 使同一用户的多个本地页面可同时加入同一 Selkies 会话并作为控制器并行观看/操作，不互相顶下线，同时以 `SELKIES_ENABLE_SHARED=false|locked`、`SELKIES_ENABLE_PLAYER2/3/4=false|locked`、`SELKIES_ENABLE_COLLAB=false|locked` 关闭全部分享链接/只读多人角色，隐藏音频/分享/摄像头/游戏侧栏 UI，保留已开启的文件传输与剪贴板；`SELKIES_UI_LAYOUT=default` 以枚举单值锁定左侧默认布局并隐藏布局切换（不是 `default|locked`，后者不锁定），避免 Chrome 90 丢弃 Tailwind v4 `@layer utilities` 后切到顶部/右上角布局侧栏消失，已存 `ui_layout=wish/edge` 因 allowed 仅含 default 自动回退；集中定义在 `browser_service.py` 的 `BROWSER_STREAM_ENV`，无管理界面配置项）、`HARDEN_DESKTOP=true`（禁用终端/sudo/命令通道）、`START_DOCKER=false`、
`SELKIES_MODE=websockets`、`SUBFOLDER=/agent-browser`、`NO_DECOR=true`（LinuxServer 入口转为 `SELKIES_WM_DECORATIONS=false`，去掉窗口标题栏与边框）、`SELKIES_DESKTOP=true` + `SELKIES_WM=true` + `SELKIES_SESSION_SWITCH=false|locked` + `SELKIES_WM_BUTTONS=none` + `SELKIES_WM_MENUS=false` + `SELKIES_WM_KEYBINDS=true`（Selkies 2.3.1 内建窗口管理器桌面壳提供顶部 26px 任务栏，仅保留已打开目标窗口标题按钮且左键切换，无最小化/关闭按钮；`BROWSER_DESKTOP_ENV` 隐藏时钟/音量/显示桌面按钮/托盘/分页器并固定顶部不自动隐藏，位置为 `SELKIES_DESKTOP_PANEL_POSITION=top`（Selkies 2.3.1 仅支持 bottom/top，不支持 left/right），窗口最大化后自动让出顶部 26px 工作区（1600×874），不遮挡页面；`BROWSER_DESKTOP_ENV` 与 `wm_rc_xml` 一并纳入 `config_digest`；服务将受管 `run/browser-runtimes/wm-rc.xml`（0644，目录 0700，内容纳入 `config_digest`）只读挂载到 `/etc/xdg/labwc/rc.xml` 与 `/etc/xdg/openbox/rc.xml`（Selkies WM 只读取系统 XDG 配置，不读取 `/config` 下的用户 rc.xml）：所有窗口 `<maximized>yes</maximized>`，保留 `Alt+Tab`/`Alt+Shift+Tab` 切换（`NextWindow`/`PreviousWindow`），并把 `C-w`、`C-S-w`、`C-F4`、`A-F4`、`C-S-q`、`C-t`、`C-S-t`、`C-S-n` 绑定到 `Execute /usr/bin/true` 由 WM 吞掉，禁止误关窗口/新增标签；已知限制：右键任务栏按钮仍有桌面壳窗口菜单（含关闭）与左端开始菜单（文件/设置），`SELKIES_MODE=websockets` 下不修改该内置行为；服务端 `stop_user_session` 仍通过容器 CLI 清理。桌面壳任务栏兼容 1600×900 手动分辨率，无需恢复地址栏/标题栏）、`CHROME_CLI=<启动参数> --app=<引导 URL>`
（chromeless 应用窗口：无地址栏/标签栏/标题栏，页面占满 Selkies 画面（默认固定 1600×900，自适应随客户端窗口）；固定含 `--disable-session-crashed-bubble --hide-crash-restore-bubble --no-first-run --lang=zh-CN --accept-lang=zh-CN,zh`，https
模式下追加 `--ignore-certificate-errors-spki-list=<叶子证书公钥 SPKI SHA-256 Base64>`，http 模式下自身访问地址为非回环 HTTP 时追加 `--unsafely-treat-insecure-origin-as-secure=<纯 origin>`（hostname 为 `localhost`/`127.0.0.1`/`::1` 或 HTTPS 不追加；origin 拒绝空白/凭据以防参数拆分，使容器内 Chromium 打开工作台页面仍保持 `window.isSecureContext === true`）：镜像 `autostart` 以未加引号的 `${CHROME_CLI}` 展开多个参数，wrapper 自带
`--user-data-dir`；仅放行 `server.toml` 的 `ssl_certfile` 这一张服务器证书，禁止使用全局
`--ignore-certificate-errors`，http 模式不追加 SPKI）；并显式设置
`SELKIES_FILE_MANAGER_PATH=/home/<linux-user>/<业务用户ID>/Downloads`、
`SELKIES_FILE_TRANSFERS=upload,download` 与 `SELKIES_UI_SIDEBAR_SHOW_FILES=true` 覆盖
`HARDEN_DESKTOP=true` 的默认关闭，恢复文件侧栏与上传/下载（不要打开
`SELKIES_UI_SIDEBAR_SHOW_APPS`、终端/sudo 或其他 HARDEN 限制）。下载目录、侧栏文件浏览与
上传/下载统一为 `<identity.home>/<业务用户ID>/Downloads`（容器内同路径挂载）：业务用户 ID
按单个路径段严格校验（拒绝 `/`、`\`、空白/控制字符、`.`/`..` 与绝对路径），启动前从 home
目录 fd 逐段 `O_NOFOLLOW` 创建/校验 `<业务用户ID>/Downloads` 并拒绝软链、非目录与越界，
root 也仅通过已打开 fd 做 `fchown`/`fchmod` 确保归属映射 Linux 用户且属主可读写；
Chromium `DownloadDirectory` managed policy 按用户生成在
`run/browser-runtimes/policies/<safe-user-key>/agent-bridge-downloads.json`（0600，目录 0700，
属主为映射用户）并只读挂载到 `/etc/chromium/policies/managed`。下载目录、策略内容与受管
浏览器规则版本纳入 `config_digest`：目标切换复用不变，下载目录或归属/配置变化时重建；
停止/回收/启动失败清理策略目录但保留用户下载文件。Selkies 2.3.1 自身拒绝 `..` 越界与软链
上传/下载（实测 403/400）；本地浏览器与容器之间因此多了一条文件传输通道，仍须平台登录 +
每容器随机 Selkies Basic Auth，不直接暴露容器端口。
挂载 `<linux home>` 同路径读写（按 Owner 需求）和
`$AGENT_BRIDGE_ROOT/data/browser-profiles/<user-key>/` 到 `/config`；root 运行时创建
目录后 chown 到目标 Linux uid/gid。容器配置项（开关、镜像、空闲阈值、最大容器数 1–50
（与端口池一致）、内存上限 `browser_memory_mb`（管理界面按 GB 输入/展示并允许小数如 1.5/4.5，后端仍以整数 MB 保存，范围 256–65536 MB，旧 MB 配置兼容）、CPU 上限 `browser_cpus`（只允许 1–64 的整数，输入/API/校验/展示均拒绝小数，旧版非整数存量值读取时回退默认 2 并告警）、`browser_internal_base_url`、`browser_gpu_mode`/
`browser_gpu_device`/`browser_gpu_method`）持久化在
`dsh_runtime_config` 并与现有运行配置共用 edit_token 快照；`browser_internal_base_url`
留空时按服务监听地址与监听模式推导为 `<scheme>://host.docker.internal:<svc port>`（http
模式 `http`、https 模式 `https`；回环/通配监听替换主机名）。容器兼容性（`group_key` / `linux_user` / `config_digest`（镜像/内存/CPU/内部地址/证书
SPKI/HTTP 不安全来源放行参数/受管流参数/下载目录/用户分辨率偏好/受管浏览器规则版本）与容器存活、Selkies 健康、未处于 stopping）与工作台目标分开判断：同一业务用户在
容器兼容且目标（agent / scope / profile_key / runtime_started_at / target_path）变化时，
必须复用现有容器与容器内 Chromium 进程，不停止/重建容器——服务签发新的一次性票据
（`track_consumption=True`），经 `docker/podman exec -d` 以映射 Linux 用户 uid/gid 调用
镜像自带 `/usr/bin/with-contenv /usr/bin/wrapped-chromium`（带启动抑制参数，https 模式带
同一证书 SPKI 或 HTTP 不安全来源放行参数）：`with-contenv` 从 s6 容器环境读取实际 `DISPLAY`/
`WAYLAND_DISPLAY`/`XDG_RUNTIME_DIR`/`XAUTHORITY`/`PIXELFLUX_WAYLAND`/`PATH` 等变量，与
镜像初始化脚本一致并兼容 Wayland/X11 切换；该路径依赖固定镜像中的 `with-contenv` 与
`wrapped-chromium`，升级镜像时必须重新验证。Chromium 单实例机制在现有进程内以 `--app=<新引导 URL>` 打开新的无边框应用窗口
（不产生第二个主进程；旧 Chromium 已退出时 wrapper 清理 Singleton 锁并直接启动到新目标；`--app` 模式无标签栏，切换目标新开应用窗口而非在原窗口新增标签，旧窗口保留并在顶部任务栏出现可点击切换按钮），
不暴露调试端口、不改安全边界。`exec -d` 的 CLI 返回 0 不代表容器内导航成功，因此必须
有界等待（`BROWSER_TARGET_NAVIGATION_TIMEOUT_SECONDS`，默认 10 秒）新票据被
`/agent-browser/bootstrap` 消费作为成功确认：只有消费确认后才更新状态文件中的目标字段
（agent/scope/profile_key/runtime_started_at/target_path/target_key）与 `last_access_at`，
Selkies 端口/密码/容器不变；exec 启动失败/异常或票据未在超时内消费（Chromium 崩溃/卡死、
锁残留、显示异常等）时必须撤销未消费票据、不更新目标状态并回落回收重建容器。旧应用窗口
保留，旧工作台页面的后台请求可能继续刷新或按需拉起旧 runtime，文档必须如实说明，需要
时由用户关闭旧应用窗口或停止旧 runtime；`browser/stop` 仍真停容器且 stopping 冷却保护不变。
容器不可用/不健康、正在停止（`ensure_session` 等待进行中的 `stop_user_session` 完成，
不复用停止窗口内的容器）、组归属/映射 Linux 用户/配置指纹变化、开关关闭时仍走原停止重建
或拒绝逻辑。仅空闲阈值变化不重建
（`ssl_certfile` 叶子证书公钥指纹按解析路径 + mtime/size 缓存，证书轮换后重新计算并使容器
重建；指纹解析失败只记录 warning 并保持不追加参数的原有行为，不得阻断容器启动）；关闭
开关后已有容器由代理访问或回收扫描停止、新会话明确拒绝。全局服务锁只做短暂内存/状态
预留（端口选择、并发槽位、状态预写），Docker/HTTP 探测与删除在锁外执行；`stop_all`/
`recover` 并行回收。PR/README 必须保留部署前提：Linux 宿主需让容器可达服务端口、防火墙
限制来源、https 模式直连时容器内 Chromium 自动按 SPKI 放行服务器证书（不装 CA），但显式
`browser_internal_base_url` 指向其他 HTTPS 反代时仍需在容器内信任该反代 CA；**远程浏览器同时支持纯 HTTP（`http://` + `ws://`）与 HTTPS**：
HTTP 模式下 `api/workspace_browser_proxy.py` 对 `GET /agent-browser/selkies-core.js`
（外部 `scope["scheme"] != "https"`）拉取容器上游脚本并去掉条件/压缩请求头，用稳定字面量
锚定镜像预检三元表达式（`window.isSecureContext`、`VideoDecoder API unavailable`、
`FATAL: Not in a secure context`）捕获回落函数名，仅把不安全上下文 false 分支改为
`console.warn` + 调用该回落函数（固定 `jpeg`）+ 返回 `!0`；安全上下文分支原样保留，
HTTPS/反代后 HTTPS 原样流式透传，正则未命中（恰好命中 1 次才改写）记录 warning 并原样
返回响应体；无论是否改写，响应头都去掉 `content-encoding`/`content-length`/`etag`/
`cache-control` 等缓存与编码头、按返回字节重算 `content-length` 并加
`Cache-Control: no-cache`。这样用户浏览器在 `window.isSecureContext === false` 下也自动
协商 jpeg 编码出帧；HTTP 非安全上下文下浏览器自动剪贴板同步受 W3C 规范限制仍会降级为
Selkies 侧栏剪贴板框（文件上传/下载不受影响），容器内 Chromium 因显式放行内部 origin
仍保持安全上下文。会话接口、前端 `WorkspaceView`/`WorkspaceLiveView` 与
`remoteBrowserSecurityReason` 不再拒绝非安全上下文。HTTPS 反向代理（浏览器看到 HTTPS）
继续使用默认 http 监听模式并需保留 `Host` 并传递 `X-Forwarded-Proto: https` 且 uvicorn
信任该代理来源（默认仅信任回环；其他代理地址通过 `FORWARDED_ALLOW_IPS` 指定，且禁止
不可信客户端直达服务端口），否则明文
Origin 校验会误拒 HTTPS 页面/WS。

GPU 硬件编码配置 `browser_gpu_mode`（默认 `auto`：仅在检测到 NVIDIA 设备与
`nvidia-container-toolkit` 运行时或 CDI 规格时启用 NVENC；`off` 强制 CPU 且不接受设备值；
`nvidia` / `vaapi` 显式选择）、`browser_gpu_device` 与 `browser_gpu_method`（`auto` /
`gpus` / `cdi`，auto 在 Docker 优先 `--gpus`、Podman 用 CDI `--device nvidia.com/gpu=...`）
持久化在 `dsh_runtime_config`，进入编辑令牌快照与 `config_digest`；设备字段按模式统一
归属：`auto`/`nvidia` 只接受 NVIDIA 选择器，`vaapi` 只接受 `/dev/dri` 或
`/dev/dri/renderD<n>`，`off` 需留空；仅切换模式且未显式提交设备时服务端自动清空不兼容
旧设备，显式提交不兼容设备返回明确字段归属错误，前端切换模式同步清空不兼容设备。
探测与参数规划集中在 `agent_workspace/browser_gpu.py`（按模式懒探测并缓存 15 秒，`off`
或浏览器关闭不探测；CDI 规格按结构化 `kind`/`devices` 解析并覆盖 `*.yaml`/`*.yml`/`*.json`；
`DockerCliBrowserRuntime.gpu_capabilities()` 提供宿主探测）。只允许 `--gpus`、
`--device nvidia.com/gpu=...`、`--device /dev/dri...` 与 `NVIDIA_VISIBLE_DEVICES` /
`NVIDIA_DRIVER_CAPABILITIES=compute,video,utility`（保留 `compute` 以提供 NVENC 所需的
CUDA 驱动 `libcuda.so`，不申请 `display`/`graphics`/`ngx`），禁止 `--privileged`、挂载运行时 socket 或额外
驱动库 bind mount；`--gpus`/CDI 由 NVIDIA 容器运行时注入所需驱动库与 `/dev/nvidia*` 节点
（固有行为）。`auto` 不自动启用 VAAPI（Mesa 25.0.7 Radeon VPE 缺陷）。不设置
`SELKIES_ENCODER`，保留现有 CRF/帧率/分辨率/编码器菜单与 CPU 路径环境不变；设备/运行时
不可用时按现有 CPU 参数启动；GPU 参数下「启动容器 + 等待就绪」为同一重试单元：`run` 抛错、
容器启动后退出或就绪超时均清理容器、撤销本次未消费的引导票据后以 `SELKIES_USE_CPU=true` 的纯 CPU 参数重试一次，
状态记录 `gpu_effective`/`gpu_effective_method`/`gpu_effective_device`/`gpu_fallback`/
`gpu_reason`；回退后的容器按同一请求配置复用，`_gpu_state_compatible` 在 GPU 出现/消失时
触发重建但不重复失败重试。`availability().gpu` 区分 `plan`（下次启动计划）与 `runtime`
（指定用户最新持久化运行态：实际生效、回退标记与原因；路由按当前登录身份读取，不跨用户），
`/api/v1/agent-workspace/browser/status` 与设置页展示二者（设置页明确标注为当前账号最新实例，
全量实例仍走 `/api/v1/agent-workspace/browser/runtimes`）；GPU 不可用不影响入口可用性；`BROWSER_MANAGED_CONFIG_REVISION` 递增使
存量容器重建一次。远程容器运行时（另一台机器运行容器）目前仅有设计文档
`docs/design/remote-browser-remote-runtime-and-gpu.html`，尚未实现，需 owner 决策连接方式、
home 同步与端口拓扑。

容器内自动登录使用进程内 `BrowserBootstrapTicketRegistry` 签发的一次性引导票据（5 分钟
TTL、绑定业务用户与允许的工作台前缀，禁止开放重定向）；`GET /agent-browser/bootstrap`
必须先校验 `identity.sso_secret` 存在再消费票据（缺失返回 503 且不消耗票据），随后签发
12 小时 HttpOnly SSO Cookie（Secure 取决于 `browser_internal_base_url` scheme）并 303
跳转目标工作台。票据注册表不写入 Agent Bridge 持久文件、只存在于当前单 uvicorn worker
进程内存，但票据会出现在容器 `CHROME_CLI` 命令行参数、切换目标时宿主
`docker/podman exec` 进程命令行（本机其他用户可短暂读取）与容器内 `wrapped-chromium`/
Chromium 进程命令行、以及 Chromium 持久 History/会话恢复数据中，文档必须如实描述为
“一次性 5 分钟短时票据”，不得声称完全不落盘；引导端点与
错误页返回 `Referrer-Policy: no-referrer`、`Cache-Control: no-store`，日志拦截器将
`ticket=` 查询值脱敏为 `ticket=***`。代理实现：`api/workspace_browser_proxy.py`
处理 `/agent-browser/**` HTTP（复用 `dashboard_proxy._proxy_stream_response`，保持前缀
转发给 Selkies `SUBFOLDER`，剥离平台 Cookie、注入该容器随机 Basic Auth、改写
Origin/Referer、重写 Location）；`api/routes/workspace_browser.py` 提供会话/状态/停止/
管理接口、bootstrap 与 WebSocket 代理（严格同源 Origin + 登录校验、注入 Basic Auth、
二进制/大帧 64 MiB、长连接期间每 30 秒刷新活跃时间并复核归属，None/失效以 4001 收尾；
HTTPS 反代下 WS 同源校验接受 uvicorn 代理头给出的 wss scheme）。代理目标只能来自当前
用户已登记的容器状态，不接受客户端端口；`require_proxy_target`（兼容入口
`require_target`）会复核当前小组映射并在归属或开关变化时回收容器，缓存 5 秒且慢
Docker/HTTP I/O 不在全局锁内执行。`/agent-browser` 与 `/agent-client` 必须加入 `RESERVED_PATH_PREFIXES`，
避免被工作台逃逸路由认领。容器只作浏览器隔离（不挂宿主敏感目录之外的内容、不隔离
出口），不是强信任边界；宿主 root/Docker 管理员仍可读取密钥，容器内页面可访问挂载的
Linux 用户 home，必须在文档中如实说明。

前端在 `WorkspaceView` 提供三个模式按钮，按「远程浏览器」「网页终端」「Web 工作台」排列并默认选中远程浏览器（容器运行时/镜像不可用时禁用并显示原因）；「远程浏览器」按钮右侧紧贴分段齿轮设置按钮（`WorkspaceBrowserModeControl.vue`），打开分辨率偏好面板（自适应 / 1280×720 / 1600×900 默认 / 1920×1080），选择后立即保存到服务端并提示下次启动生效（会重建当前用户容器），浏览器模式允许个人/小组范围；`WorkspaceLiveView` 在 `mode=browser` 时调用
`startBrowserSession` 后 `location.replace(browser_url)` 进入 `/agent-browser/`；
`normalizeWorkspaceMode` 接受 `browser`，运行状态查询仍按 Web 模式请求（Web 入口停用
不影响该只读状态查询与浏览器会话路由）。管理页 `DshConfigSection` 提供上述远程浏览器
配置表单。

### Pi Agent 工作台

Pi 官方没有 Web 服务模式，界面由社区实现 `@agegr/pi-web` 提供，只依赖其公开启动
契约（CLI 参数 + 环境变量），不 fork、不打补丁；版本钉死在包内
`agent_workspace/pi-versions.txt`（精确版本，随版本发布，成对升级）。部署依赖
Node ≥ 22.19；版本清单为 `@agegr/pi-web@0.22.2`（对应 pi-coding-agent 1.10.0）；
其内置终端依赖 node-pty，0.22.2 自带 linux-x64/arm64 预编译二进制。

- **配置目录**：`<linux home>/.config/agent-bridge/pi/<runtime-owner>/`，经
  `PI_CODING_AGENT_DIR` 整体重定向（个人 = 业务用户，共享 = Linux 用户）。**刻意不放在
  pi 自己的 `~/.pi/agent` 下**：该目录同时存放 pi 的 `sessions/`、`extensions/`、
  `auth.json` 等真实条目，隔离键撞名会指向 pi 自己的会话目录。停止实例不删用户配置。
- **模型与能力平面注入**：`models.json` / `settings.json` / `mcp.json` 只**合并**托管
  条目（`providers.agent-bridge`、`mcpServers.agent-bridge`），保留用户自有条目。
  API Key 与 capability 只经环境变量传递，**token 不落盘**——`mcp.json` 里写的是
  `${AGENT_BRIDGE_PI_CAPABILITY}`，由 pi 的 `${ENV}` 展开。
- **鉴权（关键约束，实测确认）**：pi-web 的 HTTP Basic **只覆盖 `/api/**`，页面请求
  一律 307 到 `/login`**，因此**禁止**靠代理注入 `Authorization` 完成鉴权；且
  pi-web 的失败限流是**单一全局计数器、成功也不重置**，一次错误尝试会把整实例
  （共享时是全组）锁死最长 60 秒。正确做法与 DSH 首访一致：代理用状态文件里的
  `PI_WEB_PASSWORD` 在服务端 `POST /api/web-auth` 换取 `pi_web_session` Cookie
  再转发。换取结果按「实例 target + 密码摘要」在 adapter 内缓存复用（同实例并发只换取
  一次，失败不缓存），不得逐请求换取。密码每次启动随机生成，只存 0600 状态文件。
- **service worker 必须拦截**：pi-web 注册 `scope: "/"` 的 `/sw.js`，其
  `clients.claim()` 会立刻接管整个源站（含本平台 dashboard 与 DSH 工作台）。同源只
  允许一个根作用域 SW，代理层对 `/sw.js` 硬返 404（注册失败在其前端已被 catch）。
- **就绪探测必须带凭据**：`PI_WEB_PASSWORD` 启用后 `/api/home` 需认证，无凭据探测恒
  401，启动会一直等到超时。由 `adapter.probe_auth` 用状态文件里的密码构造 Basic 头
  （用户名固定 `pi`）；该请求不触碰 `/api/web-auth`，因此不计入登录限流。
- **解析后的默认模型必须成对写入** `defaultProvider` + `defaultModel`：pi 解析默认模型
  需要两者配对，只写 `defaultModel` 会回落到用户上一次的 provider 而找不到该模型。
- **无 WebSocket**：聊天流式全部走 SSE；**不支持 basePath**，只能走与 DSH 相同的
  「剥前缀 + 根路径认领」形态。

DSH 专属语义（`dsh/`）：

- 进程语义与 claude-mem worker 一致：状态文件记录 pid/port/访问时间/鉴权入口
  （个人 `run/dsh-runtimes/<user>.json`，共享 `run/dsh-runtimes/shared/<linux-user>.json`），
  SIGTERM→SIGKILL 升级回收；内存保留 Popen 句柄用于 wait 回收，避免僵尸进程被误判升级
  SIGKILL。DSH 的全部子进程（bash 工具、终端、agent 会话）由 dsh-subprocess-local 以
  `detached`（独立进程组/会话）方式启动，主进程组信号覆盖不到，因此停止时按
  「主进程 + 后代进程树（`process_tree.py`，Linux 走 `/proc`、其余平台走 `ps`）+
  环境标记 `AGENT_BRIDGE_DSH_RUNTIME=<scope>:<runtime_key>` 命中的孤儿」完整集合
  发信号；标记会随 DSH 的环境继承传给全部子进程，用于定位父链已断的遗留进程
  （macOS 等无 `/proc` 平台只有进程树兜底）。
- 工作空间范围（scope）：`personal` 每个业务用户至多一个实例，`DSH_HOME` 指向
  `<linux home>/.config/dsh/<business-user>/`；`shared` 同一 Linux 用户对应一个
  共享实例（runtime key = `linux_user`），`DSH_HOME` 为
  `<linux home>/.config/dsh/<linux-user>/`，同组成员复用同一进程/端口/DSH_HOME。
  共享实例运行期间能力平面锁定为启动时的 active profile（后到成员直接进入、
  不重启不并行起第二个进程；无 active profile 权限的成员拒绝进入），停止/空闲
  回收后重选。`_authorize_shared_workspace` 全程持服务锁（RLock 重入），并发
  进入原子化。均不进入 `AGENT_BRIDGE_ROOT/data`；停止实例不删除用户配置。
- **模型接入走 `--patch` 覆盖层**（`dsh/injection.py`）：DSH 0.2 已移除
  `settings.yaml`（只做一次性迁移并改名 `.imported`），不得再依赖它。公共
  `base_url`（留空回落系统「公共模型连接」的 Base URL，原称公共模型配置）与 `available_models`、
  组级 `default_model` 生成 `llm-pi-ai`（`providers.agent-bridge`）与
  `agent-default-model` 两行 patch：Web 写入 `DSH_HOME/agent-bridge-model.patch.yml`
  （0600），`{patch}` 按「模型在前、MCP 在后」展开为多个 `--patch`；ACP 与
  `acp` 路由行写入 run patch。DSH 的 patch **整体替换**行 config，且 `llm-pi-ai`
  只允许单实例（插入第二个实例会因内置供应商重复声明而激活失败），因此注入前
  必须以目标 Linux 用户执行 `dsh --profile <web|tui|acp> --dump-config` 读取该行生效
  配置，只合并 `agent-bridge` 供应商并保留 `!!js` 标签；遗留 `settings.yaml`
  或 `.imported` 中的用户供应商同样合并。读取失败只注入托管供应商并告警（覆盖层
  不改写 profile 文件）。代价：DSH 配置编辑器拒绝修改被命令行覆盖层接管的行，
  注入期间这两行在 DSH 设置界面中只读。API Key 只经 `AGENT_BRIDGE_DSH_API_KEY`
  环境变量传递，不落盘。
- **托管压缩总预算**：显式窗口采用 `max(ceil(context_window × 15%), 35000)`，0 沿用上游。
  保存不再拒绝 ≤35000 的窗口：DSH `compaction-basic` 加载要求 `thresholdRatio > 默认 retainRatio(0.16)`
  且压力预算为正，窗口 ≤35000 时 35000 预留无法成立，因此注入侧统一把显式窗口抬升至
  `MIN_MANAGED_CONTEXT_WINDOW=41667`（`ceil(35000 / 0.84)`），Pi 与 DSH 使用同一抬升窗口与 35000 预留；
  0 仍不声明。公共计算在 `agent_workspace/compaction.py`，
  DSH 按模型扣除输出预留后设置额外余量，并在 `dsh/compaction.py` 合并实际 preset
  内的压缩器；Pi Web/终端写按模型的 `compaction.modelOverrides`。DSH ACP 同样接入。
  TUI 运行期注册的内置 preset 通过 `@deepseek-harness-tui/dsh-tui/preset-patch`
  写入压缩器配置，保留已有覆盖和同名用户声明 preset。
  输出上限超过预算时保留上游提前压缩保护并警告，不改用户输出配置。
  DSH dump 失败或压缩器缺失时，显式窗口拒绝启动，不能声称托管预算已生效。
  配置下次启动生效，原生手动压缩模式与 Pi 项目级覆盖仍遵循上游语义。
- **模型目录按 ID 保存**。`dsh_runtime_config.model_configs_json` 保存模型 ID、上下文长度、
  单次输出上限、图片输入。升级前的旧行按模型展开全局上限和原图片开关，首次保存写入目录。
  旧 API 可读取兼容字段，不能用旧全局上限覆盖已分开的逐模型值。编辑令牌覆盖完整目录和全局默认模型。
  模型列表通过管理接口 `POST /api/v1/agent-workspace/runtime-config/models`（别名 `/api/v1/dsh/runtime-config/models`）
  从 OpenAI 兼容端点自动获取；临时 `api_key` 只用于本次请求，不持久化、不写日志或异常；
  Base URL 拒绝凭据/查询串/片段，日志仅记录 scheme+host+path。
  上下文依次解析 `context_window` / `context_length` / `max_input_tokens` / `max_model_len`，
  缺失时兜底管理接口 `/api/models/details`（保留路径前缀）与单模型 `/models/{id}`（保留斜杠，
  仅接受匹配 ID 或无 ID 响应）；兜底受 30s 总预算与 20 次单模型查询上限约束，均无则 0；
  图片输入只解析输入侧模态（`->` 左侧），拿不到不设置。省略 `base_url` 沿用已保存配置
  （缺省回落公共配置），显式空串直接回落公共配置；响应回显 `base_url` 与 `base_url_source`。
  前端不再手工添加模型或编辑上下文，仅编辑单次输出上限与图片输入。
- **LiteLLM 模型目录自动同步**：`dsh_runtime_config` 新增 `model_sync_enabled`（默认 false）、
  `model_sync_interval_minutes`（默认 10，1–1440）、`model_sync_api_key`（只写不回显，
  响应仅返回 `model_sync_api_key_set`，`clear_model_sync_api_key` 清除，编辑令牌快照包含
  原值）及 `model_sync_last_run_at` / `model_sync_last_success_at` / `model_sync_last_error` /
  `model_sync_last_summary_json`（状态字段不进入编辑令牌、不刷新 `updated_at`）。`ModelSyncScheduler`
  照 `PluginUpdateScheduler` 由 `app/service.py` 装配、启动与停止，状态并入 `get_scheduler_status()`；
  仅开启且能解析出 Base URL 时注册 interval job（`max_instances=1` / `coalesce=True`），
  保存配置后 `refresh()`。同步以系统身份经 `DshConfigService.run_model_sync()` 执行，
  进程内锁防重入；专用 key 同时用于 `/v1/models` 与 `/model/info`，手动 `fetch_models`
  未传 `api_key` 时可回落该 key。拉取复用 `dsh/model_fetch.py`（`include_model_info=True`
  时带 key 调 `/model/info`，404 回退 `{base_url}/model/info`；失败仅告警降级；`model_info`
  提供 `supports_vision`、`max_output_tokens` / `max_tokens` 兜底与上下文；同名 deployment
  按非空字段确定性合并）。合并与默认回落规则在 `dsh/model_sync.py`：主列表失败（网络/超时/
  非 2xx/坏 JSON）不改目录、只记录 `last_error`；空列表按有效结果清空目录并告警；已有模型
  人工配置与相对顺序保持不变，删除列表外模型，新增模型输出上限常量为 65536/16384/0.125
  （给定正值 `min(O,65536)`，否则 `clamp(floor(context_window×0.125),16384,65536)`，
  上下文 0 为 16384），拿不到 `supports_vision` 记 false；目录确实变化才回落默认模型
  （全局非空且失效选上下文最大、并列取靠前、空目录清空；原空保持空；小组失效默认清空），
  无变化不写配置行。同步写库走 `DshConfigRepository.save_model_catalog` /
  `clear_group_default_models` / `update_model_sync_status` 专用入口，禁止复用公开
  `save_runtime_config` 的严格校验或伪造管理员 actor。管理员可经
  `POST /api/v1/agent-workspace/runtime-config/models/sync`（别名 `/api/v1/dsh/...`）立即同步；
  设置页提供开关、间隔、专用 Key、立即同步与状态展示；「立即同步」读取已保存配置，
  表单有未保存修改（含刚输入的专用 Key 或 Base URL）时先自动调用 `saveRuntimeConfig()`
  保存（失败则中止同步），保存与同步共用防重状态并刷新编辑令牌与 `model_sync_api_key_set`。
  同步仅影响下次启动的 runtime，
  不做运行中实例 digest/自动重启。
- DSH 与 Pi 共用 `WorkspaceModel` 和逐模型声明。上限为 0 省略该键，不能改用 DSH
  `defaultContextWindow`，因为同名内置模型会抢先匹配。上限须为整数；
  `model_declaration` 对非零窗口应用最小兼容窗口抬升（见上），0 不声明。
  图片输入只用于工作台，`true` 写文本和图片，`false` 写纯文本，未设置的旧模型省略 `input`。
  新模型默认关闭图片。缺省字段不改该模型的已保存值。
- 工作台下次启动时用小组默认模型，未配置则用全局默认，两者均不设置则由 Agent 决定。
  保存全局与小组配置在同一事务口径下检查模型引用。ACP 继续按显式模型、小组默认、
  列表首项选择，不受工作台全局默认影响。
- `dsh_group_configs`/`dsh_runtime_config` 分层迁移必须先回填再删列：早期版本的
  组级 `base_url`/`available_models_json` 由 `_backfill_dsh_public_llm_config`
  合并进全局行（只填全局为空的字段），否则升级会静默丢失已保存的模型接入。
- 启动命令模板支持 `{port}` 与 `{patch}` 两个占位符（后者展开为模型覆盖与 Workspace
  能力平面 MCP 覆盖两份 `--patch <配置文件>`，无覆盖文件时为空），默认模板带
  `--no-open` 关闭 DSH 自启浏览器；自定义模板必须保留 `{patch}`，否则模型接入失效。
- 启动就绪后从日志横幅 `dsh web: http://…/?token=…` 捕获鉴权入口（`auth_path`/
  `auth_query`）到状态文件：DSH 首次访问必须携带该 token 换取会话 Cookie，代理层
  用它完成首次导航（见 Workspace 代理）。
- 插件首装（`dsh/plugins.py`）：名单内置于包内 `src/agent_bridge/dsh/dsh-plugins.txt`
  （每行一个 spec、必须钉住精确版本，`#` 注释，随版本发布；DSH Bots 另有
  `dshbot-plugins.txt` 并在组合时排除 Hindsight），**在 web 进程启动前**经
  launcher 的 `run_once` 以目标 Linux 用户身份同步执行 `dsh plugin --profile web
  add <spec>` 装完（不携带组级 API Key；运行中的 DSH 不热加载 profile 变更，
  后装会出现首访无插件竞态）；成功条目记入 `<DSH_HOME>/agent-bridge-plugins.txt`
  （0600）；依赖指纹 `<DSH_HOME>/.agent-bridge-plugin-state.json`（受管清单
  规范化 + 格式版本的 SHA-256）在**全部**所需插件成功安装后才写入，命中即跳过
  全部插件命令（状态损坏视为需重新校验；失败不写成功指纹）。指纹按 DSH_HOME
  隔离，个人与共享互不影响。失败/超出总预算
  （`PLUGIN_INSTALL_TOTAL_BUDGET_SECONDS`，安装持有服务锁必须封顶）的条目不
  阻塞启动、下次启动自动重试，从名单移除条目不卸载已装插件。安装前经
  `ensure_build_blocks` 在 profile `pnpm-workspace.yaml` 合并写入托管 pnpm 策略
  （保留用户已有键）：显式声明不构建原生依赖（`allowBuilds` map，`BLOCKED_BUILDS`
  当前为 node-pty；pnpm 10.33 正式键，等价于 `ignoredBuiltDependencies`，并会清理
  历史放行条目），以及 `minimumReleaseAge: 0`（pnpm 11 默认 1440；受管插件钉住
  精确版本，关闭发布龄期校验避免老 profile 旧锁文件在缺 metadata 的内网 npm
  源上全量校验失败）：pnpm 10 默认拦截依赖构建并留待定告警，node-pty 又无 Linux
  预编译、构建需工具链与 Node headers——默认跳过保证整份名单装得上，终端等能力
  由插件自行降级。Web/TUI/DSH Bots 的受管 profile 共用该逻辑但各自隔离目录。
  插件安装遇到当前受管 profile 目录内遗留的 `.plugin-manager/run.json` 锁
  （不触碰 DSH_HOME 根级锁，避免误删同 DSH_HOME 其他 profile 的锁）时，仅清理
  该 profile 的 `node_modules`、`pnpm-lock.yaml` 与锁文件，并按命令行含该
  profile 路径且属目标 Linux 用户的限定终止残留 pnpm 进程；`dsh plugin add`
  报 `ERR_PNPM_EEXIST` 等可恢复冲突时只在受管 profile 内清理并重试一次（重置
  marker 后重装完整名单，不动 `package.json` 等用户配置），其他失败保持
  「下次启动自动重试」。写入成功指纹前必须校验精确版本插件确实存在且版本
  一致；指纹命中路径同样轻量校验 marker 与实际版本，缺失/不一致时不写成功
  状态、重置 marker 并清理受管 profile 后重装（手动清理后下次启动会重装）。
  TUI 启动失败会带出旧插件版本不兼容/EEXIST 的明确提示及手工清理
  `node_modules`、`pnpm-lock.yaml`、`.plugin-manager/run.json` 的步骤；
  Web/DSH Bots 失败仍只记 warning 不阻塞启动。
- `dsh_group_configs`/`dsh_runtime_config` 两张表经 `DshConfigRepository` 持久化；
  `api_key` 沿用“只返回 api_key_set + clear_api_key”的敏感配置模式。
- 空闲回收是服务内守护线程（默认 720 分钟 = 12 小时阈值，随全局配置读取；
  升级只改默认值、不覆盖已显式保存的配置），严格按 `last_access_at`（最后一次
  实际访问/操作）判断，进入/代理/保活都刷新；app lifespan 启动 `dsh.start()`，
  装配期 `recover()` 识别遗留实例：个人存活实例保留，**存活的共享实例直接
  安全停止并清理 state/patch**（共享 capability 只在 Agent Bridge 进程内存，
  patch 里的 token 跨进程必然失效），让首位成员下次进入时按 active profile
  重新启动；停止期 `stop_all()`。
- Pi 前缀走独立的 Cookie 鉴权分支：先用状态文件里的密码换取 `pi_web_session`
  再转发，请求头只保留 `pi_` 前缀 Cookie（平台 Cookie 不透传）。
- 管理接口（组配置、全局配置、实例列表）仅 admins；用户态接口只暴露状态，不
  暴露动态端口与 pid。
- 用户态 API 统一在 `/api/v1/agent-workspace/*` 并带 `agent` 参数（`dsh`/`pi`/`dshbot`/`orca`）；
  `/api/v1/dsh/*` 作为 DSH 别名保留至少一个版本，语义等价于 `agent=dsh`。
- Workspace 反向代理位于 `api/workspace_proxy.py`，路由键是 **(agent, scope)**：
  `/agent-workspace/**`（DSH 个人）、`/agent-workspace-shared/**`（DSH 共享）、
  `/agent-workspace-pi/**`（Pi 个人）、`/agent-workspace-pi-shared/**`（Pi 共享）、
  `/agent-workspace-dshbot/**`（DSH Bots 个人）、
  `/agent-workspace-dshbot-shared/**`（DSH Bots 共享）、
  `/agent-workspace-orca/**`（Orca 个人）、`/agent-workspace-orca-shared/**`（Orca 共享）。
  共享前缀必须先于个人前缀匹配（`/agent-workspace-pi-shared` 否则会被
  `/agent-workspace-pi` 抢先）。所有转发复用 dashboard 代理的
  `_proxy_stream_response` 骨架（`response_header_builder` /
  `query_override` / `request_header_overrides` / `extra_response_headers` hook
  承载 Location 改写、首访 token、Cookie 与 Origin 覆盖），WebSocket 用
  `websockets` client 桥接并剥离下游握手头；单条消息上限两段一致为 64 MiB
  （`server_process.WS_MAX_MESSAGE_BYTES` 同时用于上游 `connect(max_size=)` 与 uvicorn
  `--ws-max-size`；client 默认 1 MiB 会让 DSH 大帧以 1009 断开）。目标只能来自 `require_runtime_target`
  （按当前登录用户 + scope 解析；共享目标由所属小组映射的 Linux 用户推导，
  命中即刷新空闲时间），未运行时线程化兜底 `ensure_running`。
- 纯 ASGI 代理中所有 `await receive()` 循环必须显式处理 `http.disconnect` 并退出：
  uvicorn 断连后每次 `receive()` 都不挂起、立即返回 disconnect（即使请求体早已
  缓冲完毕），对其 `continue` 会让循环永不让出事件循环，整个进程的 HTTP 服务与
  SIGTERM 处理随之冻结。`_read_body` 读到断开即返回 `None`，骨架不再请求上游。
- DSH 前端（0.2.2 渲染 `<base href="./">`；旧版或部分插件仍以根绝对路径请求）
  会请求资源、插件模块与 `/api/**`（`/api/remote.mux` 是 WS 通道），因此
  `workspace_escape_path` 会在前缀之外认领这些请求：HTTP 依据
  `Referer: …/agent-workspace…/…`（各 Agent 与 personal/shared 前缀分别归属对应
  (agent, scope)），WebSocket 依据与请求 Host 同 authority 的 `Origin`
  （Agent Bridge 自身没有 WS 端点，默认 personal）。工作台内的嵌套文档
  （插件 studio 等页面本身也服务在根路径下，如 `/ipollowork-design/studio/`）的
  子资源与接口请求，Referer 已不在工作台前缀下：代理维护“路径 → 最近认领
  (agent, scope)”的短期记忆（TTL 6h）继续归属，同 authority 且指向非保留路径的
  Referer 兜底认领（外部站点因 authority 不同被排除）。
  `RESERVED_PATH_PREFIXES`（`/api/v1`、`/agent-bridge`、`/agent-workspace`、
  `/agent-workspace-shared`、`/agent-workspace-pi`、`/agent-workspace-pi-shared`、
  `/agent-workspace-dshbot`、`/agent-workspace-dshbot-shared`、
  `/agent-workspace-orca`、`/agent-workspace-orca-shared`、`/agent-browser`、`/agent-client`、
  `/static/capabilities`、`/dashboard`、`/memory-dashboard`、`/health`）永不参与
  逃逸路由。记忆键升级为「路径 → 最近认领的 (agent, scope)」，不同 Agent 的同
  名嵌套路径互不串扰。根导航 token 换取与刷新按 `agent` 解析对应 runtime
  （`workspace_auth`/`refresh_workspace_auth`），DSH 与 DSH Bots 共享协议实现但
  不得固定读 `service.dsh`。
- 上游 `Origin` 必须改写为目标 origin（DSH 的 `/api/**` 浏览器信任栅栏要求 Host
  为回环且 Origin 与之匹配）；会话 Cookie 原样透传（`Path=/`），不得收窄到
  `/agent-workspace`，否则根绝对路径请求与 WS 握手都拿不到会话。部分 DSH 插件
  （如 task-board）的控制面路由还要求请求携带浏览器信号（`Sec-Fetch-Site:
  same-origin` 或 `Origin` 之一），缺失时请求会被插件栅栏 403；代理作为这些请求
  的已认证入口，在两种信号都缺席时补齐 `Sec-Fetch-Site: same-origin`（浏览器
  已带值的一律原样透传，显式 `cross-site` 绝不改写）。发往 DSH 的
  Cookie（HTTP 转发、follow、WS 握手）一律收敛为 DSH 自己的范围——当前
  authority 的 `dsh-auth-*` 会话与其余 `dsh-` 前缀应用 Cookie；`agent_bridge_admin`、
  PostHog 等平台/统计 Cookie 不透传给上游，收敛后无剩余时删除 Cookie 头。
- DSH 首访鉴权在代理层完成：根导航（`GET`/`HEAD` `/`）且 URL 未带 `token=` 时，
  代理先在服务端用 `?token=` 换取会话 Cookie（DSH 的 303 在服务端吞掉，浏览器
  只看到 200 与新鲜 Cookie），再携带该 Cookie 转发最终页面；换取请求不带任何
  浏览器 Cookie。DSH 的启动 token 绑定进程内 owner，Connection 重载会静默轮换
  并重印 `dsh web:` 横幅，而签名密钥持久化在 DSH_HOME（会话 Cookie 可跨进程
  重启存活、有效期约 30 天）；因此换取失败时必须经 `refresh_workspace_auth`
  重扫运行日志取最新横幅重试一次，仍换取不到则不带 token 直接代理原请求——
  浏览器既有会话有效则 200，否则如实收到 401。**绝不**把带 token 查询的响应
  回放给浏览器：真实 DSH 对“已认证 + token 查询”只回去掉查询串的 303 且不下发
  Set-Cookie，回放会让 `/agent-workspace/` 无限重定向。
- 能力平面接入位于 `dsh/workspace.py`：`DshWorkspaceCapabilityRegistry` 按用户唯一
  签发 24 小时 capability（绑定 user/profile/group）；`WorkspaceSelection` 表达
  “本次进入选定的平面”，`profile_key=None` 表示不注入 MCP（会清除覆盖文件）。
  `/mcp` 的 `X-Agent-Bridge-DSH-Capability` 头经 `require_workspace_capability`
  校验后以业务用户身份 + `bind_actor_group` 进入既有权限体系，不与工作流
  capability 同时使用。MCP 注入是 DSH 的 loader patch 覆盖文件
  （`<DSH_HOME>/agent-bridge-mcp.patch.yml`，0600），经启动命令 `{patch}` →
  `--patch` 生效；个人范围同平面重进复用仍有效的 capability，失效或服务重启后
  重进需回收旧 DSH 进程并携新 patch 启动（运行中仅改文件不会更新 MCP client
  的 token）；切换平面同样回收重启。共享 Runtime 使用 **runtime 级稳定 capability**：启动时按
  ``linux_user + active_profile`` 签发（registry 槽位 ``shared-runtime:<linux-user>``，
  ``capability.user_id`` = Linux 用户，MCP 调用以共享 runtime/Linux 用户身份
  审计），**不设独立过期**（绑定 runtime 生命周期，持续活跃的 runtime 不会
  因固定 TTL 到期而失去 MCP），后续成员进入只校验 active profile 权限、不重
  签发、不重写覆盖文件；capability 随 runtime 停止/回收/重启一并撤销并在重启
  时按原 active profile 重签重建 patch。共享与个人 capability 记账槽位互相
  隔离：成员的个人签发/撤销（含进入/停止另一 scope）不会使共享 capability
  失效，反之亦然。个人 capability 仍是 24 小时 TTL。

### AI Vision 接入（Pi / DSH）

管理员在「Agent 工作台 Runtime」全局配置中可启用 AI Vision 并填写平台 URL、登录邮箱、
登录密码（只写不回显，响应仅 `ai_vision_password_set`，`clear_ai_vision_password` 清除）、
可选空间 ID 覆盖与采集模式（`full`/`privacy`），存储于 `dsh_runtime_config` 的
`ai_vision_*` 列。默认不填写空间 ID：按工作台归属用户自动管理 AI Vision 空间——个人工作台按
业务用户（`runtime_owner`），共享工作台按映射的 Linux 用户，工作流 ACP 按触发业务用户；空间名
为确定性的 `Agent Bridge · <owner>`。首次接入先 `aiv space list` 解析 tabwriter 文本查找同名
空间，没有才 `aiv space create --name ... --description ...`（创建失败或输出异常时复查列表以
复用并发/重试产生的空间），再 `aiv space use <space-id>` 并 `aiv connect`；解析失败的列表输出
按失败处理，不得误判“无空间”而新建。解析到的空间 ID 记入 0600 标记
（`space_mode`/`space_owner`/`space_name`/`space_id`/`resolved_space_id`）并纳入配置指纹。
显式填写 `space_id` 时沿用覆盖行为（不 list/create，直接 `aiv space use`）。同一 Linux HOME
的 `aiv` 账号 profile（`agent-bridge`）的选中空间是共享状态，登录→选空间→connect 按
HOME+profile 串行执行，防止并发串空间。停用（清空 URL 或 `ai_vision_enabled=false`）只移除
本地托管登记与标记，不删除远端空间也不清理账号 profile；重新启用自动模式会按名称复用原空间；
切换账号/邮箱/密码或归属用户会重新解析或在新账号下新建对应空间。
`aiv connect` 的账号模式需要先完成 `aiv auth login`（SpaceKey 只能查询/
铸令牌，不能创建 Agent；网页一次性安装授权也不适合无人值守），因此启用时要求三项齐全；
`aiv` CLI 须已在宿主机 PATH 或目标用户 `~/.local/bin`（可用 `AGENT_BRIDGE_AIVISION_BIN`
指定绝对路径），缺失时告警跳过。
接入逻辑集中在 `agent_workspace/ai_vision.py`：每次 Pi/DSH 启动只做本地指纹与登记核验
（标记文件 `<配置目录>/.agent-bridge-ai-vision-<agent>-<block>.json`，0600，只含密码摘要
不含明文），配置未变且本地登记完整即跳过（自动模式命中指纹时无需再联网 list）；首次、
配置指纹变化（URL、邮箱、密码摘要、空间模式/归属/解析到的空间 ID、采集模式、profiles、
`aiv` 版本）或本地登记缺失时才以目标 Linux 用户身份执行
`aiv auth login --password-stdin`（密码只经 stdin）、自动空间解析或 `aiv space use` 与
`aiv connect <pi|dsh> --config-dir ... [--profiles ...] --collection-mode ...
--profile agent-bridge`。重复接入会重新下载插件并调用宿主包管理器，**禁止每次启动无条件
执行**；失败只记日志不阻塞启动、不写成功标记，下次启动自动重试。Pi/DSH 的账号会话分别
保存在各自 Linux 用户 HOME 的 `~/.aivision/config.json`，接入产物保留在各自隔离配置目录
（DSH_HOME / PI_CODING_AGENT_DIR），不进数据目录。
接入钩子覆盖全部现有启动入口：`PiWorkspaceAdapter.build_launch_plan`（Pi Web 与终端共用，
但终端块键为 `tui`）、`DshWorkspaceAdapter.build_launch_plan`（web profile）、
`DshTerminalAdapter.build_launch_plan`（tui profile）与 `DshAgentRuntimeResolver.resolve_execution`
（ACP profile）。同一 DSH_HOME 的 web/tui/acp 通过不同块键/标记隔离，按需只重接缺失或变化
的 profile。Pi 接入在托管 `settings.json` 写入之前执行，避免 `pi install` 覆盖托管设置；
DSH 接入在模型覆盖解析之后执行，不改变现有模型/MCP/记忆覆盖层语义。新增 Agent 启动入口
必须调用 `ai_vision.ensure_for_configs`，不得在中心服务写 `if/elif`。
停用（清空 URL 或 `ai_vision_enabled=false`）时，下次启动按官方停采指引只移除 AI Vision
托管登记：Pi 过滤掉 `aivision/pi/versions` 下的包条目并删除 `observ-pi.json`；DSH 移除
`cordis.patch.yml` 的 `AIVISION-OBSERV-DSH` 托管块并尽力执行
`dsh plugin --profile <p> remove observ-dsh`，随后仅在其他块标记不存在时删除
`aivision/<agent>`；其他用户插件与配置必须保留。不得把切换 Privacy 当作停采。

## 工作流

工作流是受 Pydantic 校验的结构化 DAG，不再执行 `workflow.js`：

- 节点类型：`get_task`、`agent`、`script`、`output`；
- 边可携带基于祖先节点输出的条件；
- 总结型工作流末尾必须是 Markdown 主报告和 HTML 派生报告；
- `WorkflowDagExecutor` 负责拓扑执行、条件、增量缓存和节点输出；
- `WorkflowScheduler` 负责运行时间窗、并发和任务租约，不继承单 cron 基类。

服务启动时必须回收上一进程遗留的工作流 `running` 记录：运行转为 `failed`，正在执行的节点结束，任务租约按 `lease_origin_status` 精确释放，关联的 `agent_runs` 也必须结束。调度器启动前从持久化的自动运行记录恢复当前窗口的计数，不能依赖进程内存；前端手动或批量运行进入终态后必须刷新工作流概览聚合状态。页面批量队列本身仍是前端内存队列，不提供服务重启后的续跑语义。

工作流执行身份必须区分“触发者”和“业务运行主体”。手工运行先校验触发者对定义的写权限；定时运行不得借维护管理员身份读取业务资源。每次 run 按持久化的 `owner_group_key` 签发进程内短期 capability，Agent MCP 与脚本 runtime 必须同时携带 capability 和 workflow/profile/run lineage；服务端校验后绑定不可获得管理员旁路的临时主体。`workflow_get_task`、`workflow_set_task`、`workflow_run_log` 必须校验 run 写权限，客户端自报的 workflow headers 不是可信凭证。工具审计、Agent run 和节点产物均按父 run 归属组落库。自动调度的单个工作流若在归属或定义预检中失败，必须隔离到当前窗口结束并继续处理同批其他工作流，不能让异常逃出 `tick()` 或在每轮重复失败。

工作流编辑器对归属组用户开放，表单路由的首屏依赖必须全部是登录即可读的接口：脚本、技能、能力平面列表，以及 `GET /api/v1/agent-runtime/backends`（默认后端 + 各后端 slug/展示名/能力/思考力度，由 `_available_agent_backends_payload` 投影，不含命令与模型配置）。管理员专用配置接口（`/agent-runtime/config`、`/sync-config`、`/claude-mem/config` 等）只服务系统设置页面，不得进入业务页面加载链路；工作流写入权限始终由 `owner_group_key` 决定。

节点 ID 是 `{{ nodes.<id>.* }}` 引用与边 `source`/`target` 的锚点，只允许小写字母、数字、下划线和连字符（引用按首个点号切分 ID，因此 ID 不含点号）。编辑器允许重命名，级联改写边端点、模板引用与边条件；总结型工作流的系统输出节点 ID 锁定。删除节点必须先算出悬空引用面并请用户确认，再连带清理下游 `prompt`/`path`/`title`/脚本参数（递归对象与数组）里的 `{{ nodes.<已删节点>.* }}`、条件指向该节点的边与相连的普通边，不得留下悬空引用让整图校验失败。影响预览与实际改写共用字段遍历，列出完整字段路径；只匹配 `nodes.` 后第一个路径段，不能把 `nodes.b.output.nodes.a` 中的数据字段误当成节点 a。校验必须区分“引用节点已不存在”（`missing_reference_node`）与“引用了非祖先节点”（`invalid_reference`）：前者要清理文本，后者要调整拓扑，合并报同一个 code 会把用户引向错误的修复方向。

工作流定义在编辑器里是 Vue 响应式对象，而 `structuredClone` 无法克隆 reactive Proxy（抛 `DataCloneError`）。`toRaw` 只解包当前层；增删、重命名或面板编辑还会把 Proxy 存入普通数组/对象。任何对工作流图做整体拷贝的路径（含 `migrateWorkflowGraph` 这类类型迁移）必须递归解包并拷贝 JSON 数据，既不能在筛选后才套 `toRaw`，也不能只解包图的顶层。

`agent` 与 `output` 节点的 `timeout_seconds` 是 1–86400 秒的运行控制参数，默认 600 秒；它不属于节点产物语义，单独调整超时不得使节点或下游失去复用资格。工作流名称、描述、节点显示名称和 Output 节点配置标题是展示字段，调整它们同样不得改变增量复用或触发重跑。节点 ID 参与 `content_hash`：重命名与改提示词同属执行语义变更，会让受影响任务失去复用资格，编辑器已在 ID 字段就地说明这一点。版本判定走双口径：执行语义口径（`content_hash`，剥离 name/description/timeout/title 等字段）喂重跑与 stale 判定，单独调整这些展示/控制字段时必须稳定不变；版本历史口径（`version_hash`，含这些字段）喂版本号递增与 diff，会随之变更并产生新 `revision_no`——这是版本记录而非增量版本，版本号递增本身不触发重跑。

保存工作流支持 `task_refresh_policy=auto|defer`。`auto` 保持现有行为，将受影响的最新完成任务标记为 `stale`；`defer` 只保存 revision，不改变任务队列。延期后的完成任务通过派生字段 `needs_refresh` 标识，后续由显式任务刷新操作转入 `stale`。不要通过修改 `content_hash` 隐藏执行语义变化；运行中的任务仍受运行快照与版本不一致护栏保护。

工作流编辑使用与版本号分离的 `edit_version` 乐观锁。前端进入编辑路由时必须重新读取详情，保存时传回 `expected_edit_version`；版本不一致返回 `409`，不得以旧标签页内容覆盖当前定义。不要用 `revision_no` 替代该并发令牌：展示字段修改会通过 `version_hash` 递增 `revision_no`，但那是版本记录口径，`edit_version` 才是并发保护令牌，两者职责不同。

除工作流外，可编辑管理资源统一通过 `agent_bridge.core.editing` 生成不透明 `edit_token`。读取接口返回令牌，写接口接受可选的 `expected_edit_token`；新建表单用空字符串表示“读取时资源不存在”，旧客户端未传令牌时保持兼容。令牌快照只包含该编辑域的可写字段，必须包含被脱敏的秘密原值以发现其他页面对秘密的修改，但不得把原值返回客户端。进入独立编辑页或打开列表编辑弹窗时应重新读取服务端详情；冲突统一抛出 `ConflictError`（HTTP `409`），不得静默覆盖。

增量运行只复用无副作用的节点结果；`get_task` 负责把队列任务租约绑定到当前 run，因此每次都必须重新执行，但只有任务业务输入相对基线发生变化时才使下游结果失效。带条件入边的节点及其下游在预览中只能作为“待条件结果”的候选；`WorkflowDagExecutor` 在条件实际命中、节点 ready 时再决定是否复用，未命中的分支不得使汇合后的节点失效。启用受管 Profile MCP 本身不使节点失去复用资格：节点配置与后端资源指纹稳定时复用既有结果；需要刷新外部读取时使用 `force_full`。按任务启动的 run 会先精确租赁已选任务，`get_task` 只返回该租约，不得改领其他队列任务。`workflow_set_task`、`workflow_run_log` 等 Agent 运行期间的辅助调用不因增量复用规则被强制重跑。

`task_key` 是任务的唯一身份，`task_version` 是版本演进线。同 `task_key` 出现新 `task_version` 时，尚未运行或无需继续重试的旧版本（`pending`/`stale`/`failed`/`abandoned`）由导入入口统一标为 `superseded`，调度器永不领取；`running` 的旧版本让它跑完，`completed` 的旧版本保留为历史产物。跨版本禁止增量复用：新版本首次执行因无同 `task_version` 基线而全量运行，`select_baseline` 的 `task_version` 硬等值匹配不得放宽。`workflow_set_task`（MCP 单发/批量）与 Excel 导入确认共用 `_apply_workflow_tasks`，取代行为一致；存量“同 task_key 多 version 排队”的数据由启动迁移 `backfill_workflow_tasks_superseded` 自动回填。

导入/导出格式为 `agent-bridge.workflow`、`format_version=1`。`examples/workflows/*/workflow.json` 必须通过示例契约测试。不要恢复 `manifest.json + workflow.js` 双运行时。

Agent 运行事件以 `agent_runs` 为统一查询基准。前端通过 `RunEventTimeline`、`SubagentDetailPanel` 和 `useSubagentDetails` 复用运行详情；不得在 Workflow 与 AgentRuns 页面分别维护另一套加载状态。

## 时间处理规范

- 禁止使用 `datetime.utcnow()` 和 naive UTC。
- 当前时间使用 `core/timeutil.py:utc_now()`。
- 持久化 ISO 时间使用 `utc_iso()`；解析数据库或历史 `Z/+00:00/naive` 值使用 `parse_utc()`。
- 不在调用点重复定义 `now_iso`，也不手写 `.replace("+00:00", "Z")`。
- 过期、租约、缓存使用 aware UTC；耗时统计使用 monotonic/perf_counter。

## 日志

- 使用标准库 `logging.getLogger(__name__)`，由 `core/logging.py` 统一转发到 loguru。
- 日志消息使用中文和 `%s` 惰性格式化。
- INFO 记录关键生命周期开始/完成；WARNING 记录可恢复失败、拒绝和降级；ERROR 记录最终失败并在活动异常块中使用 `exc_info=True`。
- 核心异常不得静默吞掉。容错继续执行时也必须记录实体 key、阶段、状态、原因和耗时。
- 高频循环使用 DEBUG 或聚合日志，不逐条输出 INFO。

## 管理后台

前端位于 `frontend/capabilities`，使用 Vue 3、TypeScript、Vite、Tailwind v3，并保持 Chrome 90 兼容。

- 语义颜色统一定义在 `src/styles/base.css`，页面不直接使用 Tailwind 调色盘色或 hex。
- 页面共享判断进入 `src/lib`；共享状态进入 `src/composables`；可视区域进入 `src/components`。
- `WorkflowView` 等大视图只负责页面编排，新增功能先提取组件，不继续增加内联业务区块。
- 工作流任务执行规则统一使用 `canRunNormally`、`canForceRun`、`canRunTask`。
- 工作流定义/节点视觉 helper 位于 `src/lib`，不放在 `views/`。
- 设计原型不得放入 `public/`；测试验证真实组件、源码或行为。

修改前端后执行 `npm run check`（含 `tests/component/` 下的 Vitest + happy-dom 组件级渲染测试）。生产构建输出到 `src/agent_bridge/static/capabilities/`，该目录被忽略；发布流程必须先构建前端再构建 wheel。管理后台使用 Vue Router History 路由，`/agent-bridge/` 下的深链接由 FastAPI 回退到前端入口；第一方 HTTP API 统一使用 `/api/v1/`，`/mcp` 与 `/health` 不加版本前缀。

系统设置页面集中在 `/settings`（`views/settings/`）二级导航壳与模块子页（概览、通用与安全、模型与接入、Agent 工作台、知识与检索、记忆、调度与任务、数据保留、能力网关、用户与权限）；旧 `/system-config`、`/access-control` 重定向到对应设置页。术语统一使用「能力平面」「系统设置」「维护管理员」。设置页共享 `components/settings/` 的卡片、字段、分区 Tab 与粘性保存栏，未保存变更通过 `useUnsavedChangesGuard` 离开确认。`knowledge_sync_config` 单行表的字段按语义跨调度/保留/网关/知识页面展示，Phase 1 仍由 `useSyncConfigSection` 合并已加载完整行后整行提交，新增字段页必须复用该合并逻辑以保留其他页面字段；部分保存与分模块编辑令牌、`server.toml` 只读摘要 API 属于后续 Phase 2。

## 文档同步检查

Weknora 的上传任务在取得远端文档 ID 后完成，文档列表在后端确认解析完成后显示「已同步」。状态核对任务每 6 小时分批读取已启用目标，按知识库、后端和当前版本更新 `sync_states`。常规定时同步和上传后立即同步通过 `refresh_status=false` 关闭解析状态扫描。上传前在任务中记录实际发送的路径和文件指纹。HTTP 500、超时或进程中断后，重试先核对远端。知识库、目录、文件名和指纹唯一匹配时才能恢复关联。

移动产生的上传沿用同一核对流程。启动恢复会重新开放中断的上传待办，包括没有发送指纹的旧任务。远端核对结束后，状态回写或重传前再次读取目标策略。

文档下载由 `GET /api/v1/kbs/{kb_slug}/docs/{doc_slug}/download` 提供。路由校验归属组或平台管理员权限和文档关联，`ArchiveStorage` 从本地归档返回当前版本原件。

知识库的后端目标在 `backend_targets.config_json.sync_policy` 保存显式策略（`immediate` / `scheduled` / `paused`）。新库未显式配置的目标随当前默认检索后端计算，默认后端定时同步，其余暂不同步。存量库沿用旧布尔值，`knowledge_bases.sync_on_upload` 保留兼容。同步前的远端建库、补排及领取任务共用同一后端范围，指定后端时不触碰其他目标，暂不同步时保留任务。上传队列只触发 `immediate`，HTTP 文档上传的 `later` 默认保持延后。

知识库默认检索配置（默认后端 + Weknora 默认 Agent）对归属组普通用户开放编辑。后端选项使用登录可读的 `GET /api/v1/backends-catalog` 投影，Agent 选项使用登录可读的 `GET /api/v1/backends/{slug}/agents`（响应只含 agent_id/name/agent_type/is_builtin）；`GET /backends` 管理 payload、agent-types 与创建 Agent 仍要求管理员。前端 `resolveDefaultAgentId`（`src/lib/knowledgeAgentSelection.ts`）决定保存值：仅已知非 Weknora 后端或显式清空才置 null，后端类型无法判定时保留已保存的 Agent。

以下变化必须在同一提交更新 README、CLAUDE、AGENTS 或示例：

- CLI 命令、配置副作用或部署步骤；
- 新增/删除能力来源、知识后端、Agent backend；
- 工作流格式、节点、导入信封；
- 目录重命名、公共时间/日志/error 规范；
- 测试命令和发布构建链。

注释、docstring 和用户可见错误优先中文；标识符、协议字段和外部产品名保留英文。

工作流 AI 辅助收束为单个 Agent 节点：`design_agent_node` 使用扁平字符串协议
（结构化输出 Schema 在 `output_schema_json` 中编码），服务端解析并校验后才返回
节点草案。前端应用前检查草案上下文未变化，只替换目标节点，不自动保存或改连线。

单节点助手的下游影响分析复用 `workflowNodeIds.mapNodeTemplates` 遍历模板。
`workflowOutputImpact` 收集输出契约变化的直接引用，包含嵌套脚本参数和边条件；
提醒在当前编辑会话派生，作为 `upstream_changes` 注入助手，不能据此自动改写业务映射。

知识库程序接入位于 `api/routes/knowledge_public.py`，只开放文档列表、上传、按库移除。
复用现有服务权限检查；独立的 Bearer dependency 只用于这三个路由，不扩展全局身份
解析器。`access_control/personal_api_keys.py` 负责个人 Key 生命周期，持久层只存摘要，
每次鉴权确认账号仍 active，知识库权限按请求时归属判断。OpenAPI 从实际路由生成。
个人 Key 管理依赖 `personal_actor`，只调用 `RequestIdentityResolver.resolve_base`；
其他知识库页面仍沿用原 actor，禁止改动全局维护管理员身份映射来修复个人凭据问题。
