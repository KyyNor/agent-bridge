/**
 * 系统设置中心的静态目录：二级导航模块、分组与配置项搜索索引。
 *
 * 这里只描述前端信息架构，不参与权限判断；设置页整体仅对维护管理员开放。
 */

export type SettingsModuleId =
  | 'overview'
  | 'general'
  | 'models'
  | 'workspace'
  | 'knowledge'
  | 'memory'
  | 'schedules'
  | 'retention'
  | 'gateway'
  | 'users'

export type SettingsModuleIconName =
  | 'grid'
  | 'shield'
  | 'sliders'
  | 'app'
  | 'book'
  | 'brain'
  | 'clock'
  | 'archive'
  | 'gateway'
  | 'users'

export interface SettingsModuleMeta {
  id: SettingsModuleId
  title: string
  group: string
  routeName: string
  description: string
  tags: string[]
  icon: SettingsModuleIconName
}

export const SETTINGS_MODULES: SettingsModuleMeta[] = [
  {
    id: 'overview',
    title: '概览',
    group: '基础',
    routeName: 'settings',
    description: '系统设置总览、状态摘要与配置入口',
    tags: ['状态摘要', '模块入口', '配置搜索'],
    icon: 'grid',
  },
  {
    id: 'general',
    title: '通用与安全',
    group: '基础',
    routeName: 'settings-general',
    description: '管理员访问密码、管理员会话与服务监听只读说明',
    tags: ['管理员密码', '管理员会话', 'server.toml 说明'],
    icon: 'shield',
  },
  {
    id: 'models',
    title: '模型与接入',
    group: '模型与运行',
    routeName: 'settings-models',
    description: '公共模型连接与 Coding Agent 运行配置',
    tags: ['公共模型连接', 'Coding Agent 后端'],
    icon: 'sliders',
  },
  {
    id: 'workspace',
    title: 'Agent 工作台',
    group: '模型与运行',
    routeName: 'settings-workspace',
    description: 'DSH / DSH Bots / Pi Agent / Orca / Kettu 运行配置',
    tags: ['启动命令', '模型接入', 'AI Vision', '组级配置'],
    icon: 'app',
  },
  {
    id: 'knowledge',
    title: '知识与检索',
    group: '知识与数据',
    routeName: 'settings-knowledge',
    description: '文档知识后端、产物检索缓存与代码仓库分类',
    tags: ['文档知识后端', '检索缓存', '仓库分类'],
    icon: 'book',
  },
  {
    id: 'memory',
    title: '记忆',
    group: '知识与数据',
    routeName: 'settings-memory',
    description: '记忆后端与 Claude Mem 运行配置',
    tags: ['记忆后端', 'Claude Mem'],
    icon: 'brain',
  },
  {
    id: 'schedules',
    title: '调度与任务',
    group: '知识与数据',
    routeName: 'settings-schedules',
    description: '知识调度、插件更新、工作流调度与调度状态',
    tags: ['cron', '插件更新', '工作流调度', '调度状态'],
    icon: 'clock',
  },
  {
    id: 'retention',
    title: '数据保留',
    group: '知识与数据',
    routeName: 'settings-retention',
    description: '运行详情与历史数据的保留窗口和清理时间',
    tags: ['保留窗口', '清理时间', '缩短确认'],
    icon: 'archive',
  },
  {
    id: 'gateway',
    title: '能力网关',
    group: '网关与权限',
    routeName: 'settings-gateway',
    description: '顶层 MCP 工具开关与 MCP 超时',
    tags: ['顶层 MCP', 'MCP 超时'],
    icon: 'gateway',
  },
  {
    id: 'users',
    title: '用户与权限',
    group: '网关与权限',
    routeName: 'settings-users',
    description: '用户目录、小组与归属关系',
    tags: ['用户目录', '小组管理', '归属关系'],
    icon: 'users',
  },
]

export interface SettingsRailGroup {
  label: string
  ids: SettingsModuleId[]
}

export const SETTINGS_RAIL_GROUPS: SettingsRailGroup[] = [
  { label: '基础', ids: ['overview', 'general'] },
  { label: '模型与运行', ids: ['models', 'workspace'] },
  { label: '知识与数据', ids: ['knowledge', 'memory', 'schedules', 'retention'] },
  { label: '网关与权限', ids: ['gateway', 'users'] },
]

export interface SettingsSearchItem {
  module: SettingsModuleId
  title: string
  subtitle: string
  keywords: string
  anchor?: string
  tab?: string
}

export const SETTINGS_SEARCH_ITEMS: SettingsSearchItem[] = [
  { module: 'overview', title: '设置概览与搜索', subtitle: '系统设置首页', keywords: '概览 overview 搜索 search 状态 summary 设置', anchor: '' },
  { module: 'general', title: '管理员访问密码', subtitle: '修改管理员密码 / 全部管理员会话失效', keywords: 'admin password 密码 管理员 改密 会话 安全 current_password new_password', anchor: 'admin-password' },
  { module: 'general', title: '管理员会话', subtitle: '管理员模式 12 小时有效期 / 退出管理员模式', keywords: '管理员模式 退出 会话 logout admin session', anchor: 'admin-session' },
  { module: 'general', title: '服务与监听说明', subtitle: 'server.toml 部署配置（只读说明）', keywords: 'host port 端口 监听 https tls ssl 身份 sso 日志 logging admins default_backend server.toml', anchor: 'server-info' },

  { module: 'models', title: '公共模型连接', subtitle: '原公共模型配置 / retrieval probe / 全量探测关键词模型', keywords: '公共模型配置 公共模型连接 retrieval probe llm 全量探测 关键词模型 base url api key 小模型 qwen artifact', anchor: 'public-model' },
  { module: 'models', title: 'Coding Agent 运行配置', subtitle: 'server.toml [agents] / 默认后端 / 思考力度', keywords: 'agents server.toml 默认后端 DSH Pi Codex OpenCode 思考力度 effort command 命令 模型 model', anchor: 'coding-agent' },

  { module: 'workspace', title: '启动命令模板', subtitle: 'DSH / DSH Bots / Pi Agent / Orca / Kettu', keywords: 'DSH Pi Orca Kettu DSH Bots web_command pi_web_command orca_command kettu_command port patch 启动命令', anchor: 'workspace-commands', tab: 'runtime' },
  { module: 'workspace', title: 'Agent 工作台模型接入', subtitle: '可用模型 / Base URL / 全局默认模型', keywords: '可用模型 模型列表 context_window max_tokens 图片 vision default_model 默认模型 base url 从端点获取 拉取模型', anchor: 'workspace-models', tab: 'runtime' },
  { module: 'workspace', title: '隔离客户端登录有效期', subtitle: 'Agent 工作台 Runtime', keywords: 'client_session_ttl_minutes SSO Cookie 直达链接 MCP 授权 过期 续期', anchor: 'workspace-client-session', tab: 'runtime' },
  { module: 'workspace', title: '空闲回收阈值', subtitle: 'Agent 工作台 Runtime', keywords: 'idle_timeout_minutes idle timeout 空闲回收 720 分钟', anchor: 'workspace-idle', tab: 'runtime' },
  { module: 'workspace', title: 'AI Vision 接入', subtitle: 'aiv / 平台 URL / 采集模式', keywords: 'ai vision ai_vision aiv 可观测 平台 url email password 密码 空间 space id 采集模式 full privacy', anchor: 'ai-vision', tab: 'ai-vision' },
  { module: 'workspace', title: '组级配置', subtitle: 'Linux 用户 / 默认模型 / API Key', keywords: 'group linux_user 默认模型 api key 小组 组级配置 group-configs', anchor: 'group-configs', tab: 'groups' },
  { module: 'workspace', title: 'Pi 依赖版本', subtitle: '只读托管清单', keywords: 'pi versions @agegr/pi-web node 依赖版本 pi-versions', anchor: 'pi-versions', tab: 'versions' },

  { module: 'knowledge', title: '文档知识后端', subtitle: 'RagFlow / Weknora / Mock', keywords: 'backends ragflow weknora mock base url 后端 超时 embedding summary rerank 知识库 backend_type', anchor: 'knowledge-backends' },
  { module: 'knowledge', title: '产物检索缓存', subtitle: 'artifacts_search 缓存小时数', keywords: 'artifact_search_cache_ttl_hours artifacts_search 缓存 小时 ttl 检索', anchor: 'cache-ttl' },
  { module: 'knowledge', title: '代码仓库分类', subtitle: '仓库分类 CRUD', keywords: 'code repo categories 分类 category 代码仓库 repo-categories', anchor: 'repo-categories' },

  { module: 'memory', title: '记忆后端', subtitle: 'claude-mem / Hindsight', keywords: 'memory backend claude-mem hindsight url token api_token 测试连接 记忆后端', anchor: 'memory-backend' },
  { module: 'memory', title: 'Claude Mem 运行配置', subtitle: '.env / provider / model / secret', keywords: 'claude mem claude-mem env provider model base url auth token api key 运行配置 worker', anchor: 'claude-mem' },

  { module: 'schedules', title: '知识调度', subtitle: '代码同步 / 代码理解 / 知识同步 cron', keywords: 'cron 定时 代码同步 code_sync_cron understand_cron 知识同步 doc_sync_cron 超时 understand_timeout_minutes 调度 cron-parser', anchor: 'knowledge-schedules', tab: 'knowledge-schedules' },
  { module: 'schedules', title: '插件更新', subtitle: 'UA / Memory Git URL + cron', keywords: 'git url ua_git_url understand anything claude_mem_git_url claude-mem 插件 更新 cron ua_plugin_update_cron claude_mem_plugin_update_cron', anchor: 'plugin-updates', tab: 'plugin-updates' },
  { module: 'schedules', title: '工作流调度', subtitle: '窗口 / 并发 / 运行上限 / 重开期限', keywords: 'workflow 时间窗 并发 运行上限 重开期限 workflow_start_time workflow_stop_time workflow_max_runs workflow_max_concurrent_runs workflow_max_runtime_minutes workflow_task_rerun_days 工作流', anchor: 'workflow-schedule', tab: 'workflow-schedule' },
  { module: 'schedules', title: '调度状态', subtitle: '只读实时状态', keywords: 'scheduler status 状态 任务 运行中 下次执行 最近进度 当前执行 调度器', anchor: 'scheduler-status', tab: 'scheduler-status' },

  { module: 'retention', title: '数据保留', subtitle: '详情 / 历史保留天数与清理时间', keywords: 'retention retention_detail_days retention_history_days retention_cleanup_time 保留天数 清理时间 详情 历史 cleanup 数据生命周期', anchor: 'retention' },

  { module: 'gateway', title: '顶层 MCP 工具', subtitle: '顶层工具开关', keywords: 'top-level mcp tools wiki_search wiki_ask codegraph_explore memory_search artifacts_search workflow_get_task 开关 顶层工具', anchor: 'top-level-tools' },
  { module: 'gateway', title: 'MCP 超时', subtitle: 'mcp_timeout_seconds', keywords: 'mcp_timeout_seconds timeout 超时 150 mcp', anchor: 'mcp-timeout' },

  { module: 'users', title: '用户与小组归属', subtitle: '添加用户 / 修改小组', keywords: 'access users groups memberships 用户 小组 归属 维护管理员 user_id', anchor: 'users', tab: 'users' },
  { module: 'users', title: '维护小组', subtitle: '创建小组 / 删除小组', keywords: 'group 小组 创建 删除 成员 group_key 维护小组', anchor: 'groups', tab: 'groups' },
]

export function settingsModuleById(id: SettingsModuleId): SettingsModuleMeta {
  return SETTINGS_MODULES.find(module => module.id === id) ?? SETTINGS_MODULES[0]
}

export function searchSettingsItems(query: string, limit = 12): SettingsSearchItem[] {
  const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
  if (!terms.length) return []
  return SETTINGS_SEARCH_ITEMS
    .filter((item) => {
      const haystack = `${item.title} ${item.subtitle} ${item.keywords}`.toLowerCase()
      return terms.every(term => haystack.includes(term))
    })
    .slice(0, limit)
}

export interface SettingsLocation {
  name: string
  query?: Record<string, string>
  hash?: string
}

/** 生成设置模块的深链；`tab` 对应模块内分区，`anchor` 对应页内锚点。 */
export function settingsModuleLocation(
  module: SettingsModuleId,
  options: { anchor?: string; tab?: string } = {},
): SettingsLocation {
  const meta = settingsModuleById(module)
  const query: Record<string, string> = {}
  if (options.tab) query.tab = options.tab
  const location: SettingsLocation = { name: meta.routeName }
  if (Object.keys(query).length) location.query = query
  if (options.anchor) location.hash = `#${options.anchor}`
  return location
}

export function settingsSearchLocation(item: SettingsSearchItem): SettingsLocation {
  return settingsModuleLocation(item.module, { anchor: item.anchor, tab: item.tab })
}

export function settingsModuleForRouteName(routeName: unknown): SettingsModuleId | null {
  if (typeof routeName !== 'string') return null
  const meta = SETTINGS_MODULES.find(module => module.routeName === routeName)
  return meta?.id ?? null
}
