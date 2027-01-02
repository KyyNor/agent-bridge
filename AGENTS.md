# Agent Bridge 开发约定

本文件适用于整个仓库。源码在 `src/agent_bridge/`，管理前端在 `frontend/capabilities/`，独立桌面客户端在 `desktop-client/`。从实际代码和行为测试确认当前实现。修改以下领域时，先读对应契约和操作说明。

| 改动范围 | 先读 |
| --- | --- |
| CLI、部署、配置、发布 | [README.md](README.md)、[部署与信任模型](CLAUDE.md#部署与信任模型) |
| 能力、知识、存储和权限 | [能力中心](CLAUDE.md#能力中心)、[应用与存储](CLAUDE.md#应用与存储)、[文档同步检查](CLAUDE.md#文档同步检查)、[归属组迁移](docs/owner-group-migration.md) |
| Coding Agent 协议、模型、后端 | [Coding Agent](CLAUDE.md#coding-agent)、[DSH ACP 选型与兼容说明](docs/dsh-agent-backend.md) |
| 工作台、插件、容器及代理 | [Agent 工作台](CLAUDE.md#agent-工作台workspace-runtime)、[独立隔离客户端](desktop-client/README.md) |
| 编排、版本、任务刷新与运行 | [工作流](CLAUDE.md#工作流)、[测试与质量检查](README.md#测试与质量检查) |

## 开发原则

1. 应用层只编排领域服务和 adapter，不根据具体后端类型写 `isinstance` 或多段 `if/elif`。
2. 同一能力的不同实现必须通过 Protocol、adapter 和 registry 接入。新增实现时优先注册，不修改中心分发链。
3. 不通过 monkeypatch、动态 `setattr` 或修改任意异常对象传递业务状态。错误上下文使用明确类型，并通过 `raise ... from exc` 保留原因。
4. 重复出现的进程生命周期、网络传输、JSONL 解析、过滤和状态管理应提取为共享组件；保留各协议真实差异。
5. `AgentBridgeService` 是装配与兼容门面，不承载大段具体领域逻辑。新增业务进入对应领域 service。
6. Python 和 Vue 单文件应保持单一职责。文件持续增长到约 800 行时必须评估拆分；超过 1200 行原则上不再增加新职责。

## 权限、秘密与安全边界

- 服务端统一解析登录身份、当前小组与资源范围。资源权限走现有服务和 adapter。面向归属组普通用户的页面只用登录可读的脱敏接口，写入按 `owner_group_key` 判定。工作流编辑器首屏只读取脚本、技能、能力平面及 `GET /api/v1/agent-runtime/backends`，不得访问管理配置。知识库默认 Agent 选项只用登录可读的后端目录及脱敏 Agent 列表。后端类型无法判定时保留已保存的 `default_agent_id`，加载失败要提示并可重试。
- 个人 API Key 只用于知识库文档列表、上传和按库移除，不进入全局 actor。管理 Key 使用基础登录主体，维护管理员身份或匿名维护 Cookie 不能转为长期个人凭据。只存摘要，完整值仅生成时返回，禁止写入日志或持久化到前端；重置撤销旧值。每次调用重新校验当前权限和文档在请求库内的关联。删除不得影响其他库的关联；原件下载限归属组和平台管理员。
- MCP 服务配置只返回 Header 名称和掩码。用 `header_updates` 逐项修改，保留未提交值，`null` 删除。上游同步错误仅暴露安全分类和状态码，上游鉴权失败与平台登录失败用不同 HTTP 状态。日志、用户可见错误和诊断元数据不输出原始响应、秘密或私人数据。
- 受管凭据按能力经环境或既有受限存储传递。只许走环境的 API Key 和 capability 不落盘。用户可控目录的特权读写走 `agent_workspace/safe_files.py` 等现有安全文件 helper，拒绝软链、越界和竞态覆盖；按需降权并限制文件权限。用户修改必须保留；撤销托管内容时只恢复仍等于注入值的字段。
- HTTPS 单端口互斥，错误配置启动前明确失败，不回退 HTTP。本机地址统一用 `core/config.py` 推导；可选配置仅把路径探测错误视为缺失。受管子进程走 `managed_subprocess_trust_env`，保留显式值和系统根，合并包失败需告警且不阻断运行。仅本机 `/health` 可跳过校验，外部 TLS 保持校验，禁止全局关闭证书校验。证书须含信任锚；系统根不可读时不注入会替换系统信任的变量。
- 工作台代理只接当前登录主体有权访问的已登记 runtime，禁止接收任意目标端口。所有 WebSocket 校验同源 Origin，缺失或跨域明确拒绝。上游只接自身 Cookie，平台/统计 Cookie 不透传。一次性引导票据按白名单和时效验证，先验入口身份与 SSO 配置再消费，日志脱敏；不得把长期凭据写入命令行。
- 工作台文件侧栏按映射 Linux 身份操作，目录 fd 和身份快照固定访问边界，拒绝软链/越界，上传原子发布且不覆盖。禁止 root 直接读写用户文件。

## 兼容与迁移

- 迁移可重试且幂等。先回填并确认数据可用再删除旧字段，失败不写成功标记。无证据的归属保持受限，不静默共享、丢弃、迁移或降级用户配置。删除旧后端只触碰明确匹配的配置和受限数据目录，保留其他后端、用户归档和原始数据；复用 slug 的现役后端只修复旧引用。
- PageIndex 启动迁移收窄到真实旧配置和托管工作区；旧格式处理见[文档知识后端](CLAUDE.md#文档知识后端)。Claude 执行后端已移除，旧配置读取隔离并告警，保存与新 run 拒绝，旧默认值不静默替换；保留历史运行、transcript 和 claude-mem 数据。`profile use/sync` 通过 AGENTS.md 写入能力平面规则，不恢复 Claude 专用 MCP、Hook 与说明块。`profile unuse` 扫描项目和用户范围并按选择卸载托管项，保留用户自有配置。
- 数据保留任务统一走生命周期调度，禁止写入路径附带清理。活动任务、当前及仍被引用的产物、工作流任务、台账、知识库和文档、权限及 Script/Skill/Workflow 定义受保护。清理分批且保持外键与 FTS 一致，VACUUM 仅限受标记保护的首启迁移。查询调整时保护任务维度和时间窗聚合索引，见 `tests/test_storage_query_indexes.py`、`tests/test_data_retention.py`。
- 个人与共享路径不冲突时，未发现旧个人 DSH Bots 实例或已完成合并的用户，从两个入口直接进入同一 DSH Web 个人实例并加载两套插件的并集，只有发现旧个人实例且尚未合并才提示本人确认。业务用户名与小组映射的 Linux 用户名相同时，未合并的个人实例保持独立，不加载插件并集，也不允许自助合并。合并先停写，再以 Linux 用户身份合并到独立目录，启动核验后才发布。保留旧目录，共享实例维持原路径和插件集。历史附件说明只按可定位记录重建，保留用户文字及无记录的渠道消息。诊断用迁移 ID 关联，子进程只透传允许的阶段、原因码和安全元数据。
- 工作台模型迁移保留每模型配置和既有用户供应商。默认模型按小组、全局、Agent 自身行为解析，引用和目录一致性在事务内校验；在用模型不得由普通编辑静默删除。旧客户端不能用全局字段覆盖已拆分配置；模型目录及记忆配置变化从下次启动生效。AI Vision 接入按归属隔离，旧登记只移除托管项，保留用户配置与远端空间。

## 能力与知识契约

- 通用 MCP `execute` 仅兼容平铺参数收纳和无冲突合并；在 SDK 参数解析前完成，不改对外标准 Schema。目标 Schema 校验在统一执行审计内完成，不强转、不猜测包装字段、不联网解析 Schema 引用；冲突与校验失败不得执行目标工具。
- 知识后端走 `BackendAdapter`，可选能力走独立 runtime-checkable Protocol；能力来源走 `CapabilitySourceAdapter`。CodeGraph CLI/MCP 共用正式后端，后端缺失、索引未就绪或调用失败时明确报错，禁止恢复 SQLite 隐式文本索引降级。文件读取和列表走 Git 镜像。
- 工具不依赖 `tool_type` 分类，执行必须验证服务启用、工具 active、资源范围和 Profile 授权。Pin 按 Profile 与服务唯一，覆盖服务全部 active 工具；自动 pin 按服务成功调用量聚合，比例向上取整。旧分类行按服务幂等去重并清理旧自动 pin 缓存。
- 记忆使用独立 Protocol/registry。Hindsight bank ID 持久且不按 cwd 派生。普通 DSH Web/TUI 固定安装插件，关闭时通过托管 disabled 配置阻止采集和工具注册；独立 DSH Bots 不接入原生记忆。网关每个请求重新核验 capability、Profile、归属和 bank，只允许白名单操作，不传上游管理凭据或完整 bank 配置。切换不自动搬迁旧数据。
- 文档上传按目标区分 `immediate/scheduled/paused`，切换默认后端保留显式设置，兼容存量布尔配置。暂停保留待办；指定后端时建库、排队、恢复均不触碰其他目标。解析核对与上传独立，远端只读核对后重检目标仍有效才能回写或补传。上传结果不明确时先核对实际路径和内容指纹，唯一匹配才恢复关联，确认缺失才重传；旧任务不得重复发送有当前版本待办的文件。
- 产物全文检索用 jieba 与 FTS5，结构范围仍在主表过滤。中文按分词搜索，至少 3 字符的 ASCII 标识符可前缀匹配，短词与路径保留字面匹配。产物搜索和概览用公共磁盘缓存；概览按用户、小组、可见范围和日期隔离，手动刷新重建当前缓存。

## Agent 执行与工作台契约

- Coding Agent 暂用 `slug == type`，Mock 只能显式选用。思考力度留空沿用 CLI 默认，保存配置前走 registry 校验，后端声明取值；OpenCode 的 variant 由供应商决定。OpenCode 按 run 托管 HTTP server，adapter 负责事件映射。结构化输出统一 Draft 07，旧 Schema 只允许无损转换，不得静默弱化。
- DSH 后台执行是独立 ACP run，走标准 JSON-RPC 与 MCP 声明，不能解析 TUI 输出或依赖 Web 进程。模型路由必须用对应 profile/run 的 `--patch`，保留上游用户配置；ACP 的权限、取消与原始 update 诊断契约见 [DSH ACP 选型与兼容说明](docs/dsh-agent-backend.md)。Web/终端模型目录按模型传递上下文与输出，两者独立，0 不声明。模型发现临时 Key 不持久化；LiteLLM 主列表失败保留目录，成功的空列表可以清空目录。显式压缩窗口和输出预算须符合上游压缩器边界，保留 preset 用户配置、完整插件清单及 YAML 标签，失败明确报错，见 `tests/test_workspace_compaction.py`。
- 工作台由 `WorkspaceAgentAdapter` 与 registry 分发，终端走 `TERMINAL_ADAPTERS`。通用生命周期、代理及前端不按 Agent 增加中心分支。Web/终端和不同 Agent 的状态、capability、进程标记隔离。标记不得被环境清洗误删。停止和回收必须覆盖后代及按独立标记识别的孤儿，不能只杀进程组；uid/gid 切换走 launcher，禁止 `preexec_fn`。DSH 个人和共享使用目标 Linux home 内各自固定目录，共享并发只允许同一 Linux 用户一个实例。
- 代理按 `(agent, scope)` 路由及记忆归属，共享前缀先匹配并登记保留前缀。DSH 与 Bots 根据 agent 解析换票和刷新，服务端换 Cookie，禁止回放带 token 的 303。保留 DSH 会话 Cookie 的根路径及浏览器已提供的安全信号；只允许代理认领同源且非保留的路径。共享 capability 按 runtime 生命周期撤销。个人授权按用户隔离，随登录态到期，登出即撤销。续登复用活进程前必须复核 Profile 读权限、小组、Linux 映射和 token 摘要。
- Pi 只用上游公开启动契约，精确钉住成对版本。页面鉴权使用上游会话 Cookie，禁止代理注入 Basic Auth；必须拦截可能接管平台源站的 `/sw.js`，以剥前缀方式兼容无 basePath。Orca 配对沿用浏览器持有设备 token 的 E2EE 握手，代理不注入 Cookie/Basic；服务端不暴露内部端点，日志脱敏。Orca Profile 回写须确认进程退出，原存储与 SQLite 辅助文件执行安全校验，托管配置能恢复且保留用户改动。
- 隔离客户端刷新已配对的 Orca 标签时，先验平台会话与实际工作台授权，再核对当前同源、同范围的文档与持久设备。刷新权限检查不启动实例、不重新取配对。Orca HTTP 请求与 WebSocket 建连复用同一归属、Linux 映射和现役能力平面规则。拒绝时停止刷新，重新进入沿用原工作台入口。
- DSH 插件按兼容版本精确钉住，启动前以目标 Linux 用户安装，安装环境不带模型密钥。各 profile 锁和缓存分离，核验全部所需精确版本才写或信任成功指纹。清理及重试仅限对应受管 profile。受管 pnpm 配置保留用户键，内网安装和原生构建兼容按 [工作台文档](CLAUDE.md#agent-工作台workspace-runtime)。Web/Bots 安装失败告警并下次重试，终端失败明确拒绝启动并给恢复提示。
- 独立 DSH Bots、Orca 与 Kettu 只支持 Web。Kettu 锁定官方原版 daemon v0.2.4（SHA-256 见 README），不改上游 JS/HTML；只能经隔离客户端双分区访问，代理按 `X-AgentBridge-Workspace-Route: kettu:personal|shared` 确定性分流但绝不授权，转发前剥离路由头与平台 Cookie；Kettu 代理/配对/刷新只接受有效 Web SSO Cookie，拒绝 CLI 身份头与管理员 Cookie；数据目录按 `personal/u-<owner>` 与 `shared/u-<owner>` 分范围并从可信 home 以目录 fd + `O_NOFOLLOW` 逐段创建/读取；`remote/identity.json` 严格按真实 X25519 格式派生公钥再供引导页比对 32 字节 `Uint8Array`；引导页只在显式前缀根入口触发，路由头访问的 `/` 透传上游；所有 Kettu 前缀和 `/channel` 要求匹配分区头，登出或代次变化后断开 WS；`/frame/` 保留 `Origin: null` 并按完整 CSP source 边界回写 Host；`settings.json` 离线设置（含 `ownRelays=[]`）与 Pi/OpenCode/DSH 能力注入须安全合并并可恢复，损坏配置拒绝覆盖、恢复失败保留 marker；`control.sock` ≤103 字节，超长用含 scope 的稳定短哈希或明确报错；一次性配对校验在 `_resolve_target()` 前完成，按实例加锁并在 Runtime 锁内复核，管道校验 v1 direct 65 字节头及 0 至 16 条地址记录，Popen 后立即登记独立配对标记并在 90 秒超时回收，确认子树退出和配置恢复后才清除各自登记、共享范围他人请求 409，`#payload`/原始输出不进日志、状态或错误摘要；启用开关与 `WEB_WORKSPACE_ENABLED` 统一拦截代理/配对/刷新/启动，版本探测降权并区分 installed/probe_ok/version_matched/available。隔离客户端把 Kettu live URL 统一迁移到分区顶层并先授权 Profile，换号清存储/缓存/旧 Cookie、只同步 SSO Cookie 并立即关闭旧 Kettu 标签，刷新 401 禁止重载、409 重跑授权/同步/引导入口。网页终端仅支持个人范围，进入目录选择不得启动进程；授权后显式启动，单连接、重放有界、断线有时限。退出、失效明确发送终态，前端仅对链路异常有限退避，不对终态重连。
- Web 工作台在入口与 HTTP/WS 代理统一隔离客户端 UA 和授权检查，普通浏览器可复制一次性链接交给隔离客户端，或使用个人网页终端。隔离客户端只访问固定规范 IP 与端口，禁止扩展目标或放开网络降级；请求、重定向、下载和 WebRTC 都必须在隔离范围内，检测失败关停。生产客户端不得带 E2E 测试入口。
- Windows 便携启动器与内置 Electron EXE 的 PE 文件图标统一由客户端亮色图标生成并在打包时核验。窗口图标仍随主题切换。
- 工作台完成提醒只收个人 DSH、Pi Web 的结构化结算。合并的 Bots 普通对话归入 DSH。Bridge 核验 SSO、个人 runtime 归属、能力平面可读性与实例代次，按会话和轮次去重。授权后的提醒列表仅附带最终助手消息的纯文本预览，最多 160 个 Unicode 字符，按完整字素簇截断并排除隐藏内容与链接目标。生 HTML 仅提取可确认的正文结构，折叠区只取首个直接摘要，弹窗和未识别组件不进入预览。提醒列表同时核验尚存的通知 ID，切号、失效或撤权时关闭受影响的本地通知。通知激活只带随机 ID，点击重新鉴权后优先复用原会话标签，完整正文通过原会话展示。Orca 保留原配对边界，需受支持且已授权的宿主订阅方可接入。桌面提醒查询和点击授权走同源单次 WebSocket 请求，由工作台 Chromium 分区携带正常 SSO Cookie，避免页面 HTTP 长连接占满连接池。

## 工作流与数据一致性

- 工作流 `agent` 与 `output` 节点的 `timeout_seconds` 仅为运行控制参数；工作流名称/描述、节点显示名称和 Output 配置标题均为展示字段。调整这些字段不能改变增量复用判定或触发下游重跑。版本判定走双口径：执行语义口径（`content_hash`，剥离 name/description/timeout/title）喂重跑与 stale 判定，必须稳定不变；版本历史口径（`version_hash`，含这些字段）喂版本号递增与 diff，会随之变更并产生新 `revision_no`，但版本号递增本身不触发重跑。不要用 `revision_no` 作为并发/复用令牌，并发控制用独立的 `edit_version`。
- 工作流保存支持 `task_refresh_policy=auto|defer`：`auto` 将受影响的最新完成任务标记为 `stale`，`defer` 只创建新 revision、不改变任务队列；延期结果保持 `completed` 并通过派生的 `needs_refresh` 标记，后续必须经显式刷新操作才进入增量队列。不得通过伪造 `content_hash` 隐藏执行语义变化，运行中的任务仍受版本快照护栏保护。
- `task_key` 是工作流任务的唯一身份，`task_version` 是版本演进线。同 `task_key` 出现新 `task_version` 时，尚未运行或无需继续重试的旧版本（`pending`/`stale`/`failed`/`abandoned`）必须由下发入口（`_apply_workflow_tasks`，`workflow_set_task` 单发/批量与 Excel 导入共用）统一标为 `superseded`，调度器永不领取；`running` 旧版本让它跑完、`completed` 旧版本保留为历史产物。跨版本禁止增量复用：`select_baseline` 的 `task_version` 硬等值不得放宽，新版本首次执行必须全量。存量“同 task_key 多 version 排队”数据由 `backfill_workflow_tasks_superseded` 启动迁移幂等回填。
- 启动回收遗留运行、任务租约并恢复调度窗口计数，手动/批量终态刷新概览；前端队列不承诺跨重启续跑。
- 工作流 AI 只设计单个 `agent` 节点，禁止恢复完整 DAG 生成。模型只填写名称、prompt、
  result_mode 和输出 Schema；ID/位置/执行配置沿用编辑器。可能被条件跳过的祖先不能
  在生成提示词里被硬引用，必须保留生成后校验及应用前上下文变化检查。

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
- Web 工作台保留 Chrome 111 基线和特性检测。普通浏览器的个人 DSH/Pi 默认网页终端，小组范围和仅支持 Web 的 Agent 引导至隔离客户端。旧浏览器链接提示退役，升级过程保留旧配置、状态和用户数据。快捷入口复用上次选择和统一 URL 拼接。
- 组件级渲染测试位于 `frontend/capabilities/tests/component/`，由 `npm run test` 中的 Vitest + happy-dom 执行；`npm run check` 必须保持通过。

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
