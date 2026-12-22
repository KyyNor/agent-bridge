import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'

const root = resolve(import.meta.dirname, '..')
const read = (path: string) => readFileSync(resolve(root, path), 'utf-8')

test('路由提供 /settings 二级导航子页并保留旧系统配置与用户权限链接重定向', () => {
  const router = read('src/router/index.ts')
  assert.match(router, /path: '\/settings'/)
  assert.match(router, /component: SettingsLayout/)
  for (const [path, name] of [
    ["path: ''", "name: 'settings'"],
    ["path: 'general'", "name: 'settings-general'"],
    ["path: 'models'", "name: 'settings-models'"],
    ["path: 'workspace'", "name: 'settings-workspace'"],
    ["path: 'knowledge'", "name: 'settings-knowledge'"],
    ["path: 'memory'", "name: 'settings-memory'"],
    ["path: 'schedules'", "name: 'settings-schedules'"],
    ["path: 'retention'", "name: 'settings-retention'"],
    ["path: 'gateway'", "name: 'settings-gateway'"],
    ["path: 'users/:routeKey(.*)*'", "name: 'settings-users'"],
  ]) {
    const pathIndex = router.indexOf(path)
    const nameIndex = router.indexOf(name)
    assert.ok(pathIndex >= 0, `missing route path ${path}`)
    assert.ok(nameIndex > pathIndex, `missing route name ${name} after ${path}`)
  }
  assert.match(router, /path: '\/system-config', redirect:/)
  assert.match(router, /path: '\/access-control\/:routeKey\(\.\*\)\*',[\s\S]*?redirect:/)
  assert.match(router, /\/settings\/users/)
})

test('设置布局提供分组二级导航、全局搜索与键盘快捷键，并保持管理员可见边界', () => {
  const layout = read('src/views/settings/SettingsLayout.vue')
  const app = read('src/App.vue')
  assert.match(layout, /SETTINGS_RAIL_GROUPS/)
  assert.match(layout, /searchSettingsItems/)
  assert.match(layout, /role="combobox"/)
  assert.match(layout, /aria-label="搜索配置项"/)
  assert.match(layout, /event\.key === '\/'/)
  assert.match(layout, /overflow-x-auto/)
  assert.match(layout, /RouterView/)
  assert.match(app, /const adminOnlyNavigationKeys = new Set\(\['settings'\]\)/)
  assert.match(app, /key: 'settings', label: '系统设置'/)
  assert.match(app, /key: 'profiles', label: '能力平面'/)
  assert.match(app, /key: 'scripts'/)
  assert.match(app, /key: 'skills'/)
  assert.match(app, /key: 'model-evaluations'/)
  // 导航位置本轮不动：不出现在其他分组
  assert.match(app, /label: '系统设置',[\s\S]*key: 'model-evaluations'[\s\S]*key: 'skills'[\s\S]*key: 'scripts'/)
})

test('设置页统一提供粘性保存栏、未保存离开保护与保存反馈', () => {
  const saveBar = read('src/components/settings/SettingsSaveBar.vue')
  assert.match(saveBar, /sticky bottom-0/)
  assert.match(saveBar, /保存中/)
  assert.match(saveBar, /未保存修改/)
  assert.match(saveBar, /role="alert"/)
  assert.match(saveBar, /role="status"/)
  assert.match(saveBar, /aria-live="polite"/)
  const guard = read('src/composables/useUnsavedChangesGuard.ts')
  assert.match(guard, /registerRouteLeaveGuard/)
  assert.match(guard, /beforeunload/)
  assert.match(guard, /离开并放弃修改/)

  for (const page of [
    'GeneralSettingsView',
    'ModelsSettingsView',
    'WorkspaceSettingsView',
    'KnowledgeSettingsView',
    'MemorySettingsView',
    'SchedulesSettingsView',
    'RetentionSettingsView',
    'GatewaySettingsView',
  ]) {
    const source = read(`src/views/settings/${page}.vue`)
    assert.match(source, /useUnsavedChangesGuard/, page)
    assert.match(source, /SettingsSaveBar/, page)
  }
})

test('各设置模块保留原有配置项、危险确认与可见错误反馈', () => {
  const general = read('src/views/settings/GeneralSettingsView.vue')
  assert.match(general, /管理员访问密码/)
  assert.match(general, /api\.changeAdminPassword/)
  assert.match(general, /deleteAdminSession/)
  assert.match(general, /confirm\(\{/)
  assert.match(general, /server\.toml/)

  const models = read('src/views/settings/ModelsSettingsView.vue')
  for (const token of ['公共模型连接', 'Base URL', '全量探测关键词模型', 'Coding Agent 运行配置', 'default_backend', 'supportedEffortsFor', 'server.toml']) {
    assert.match(models, new RegExp(token.replace('.', '\\.')))
  }

  const workspace = read('src/views/settings/WorkspaceSettingsView.vue')
  assert.match(workspace, /运行与模型/)
  assert.match(workspace, /AI Vision 接入/)
  assert.match(workspace, /远程浏览器/)
  assert.match(workspace, /组级配置/)
  assert.match(workspace, /依赖版本/)
  assert.match(workspace, /provide\(WORKSPACE_RUNTIME_KEY, ctx\)/)
  for (const panel of ['WorkspaceRuntimePanel', 'WorkspaceAiVisionPanel', 'WorkspaceBrowserPanel', 'WorkspaceGroupConfigsPanel', 'WorkspaceVersionsPanel']) {
    assert.match(workspace, new RegExp(panel))
  }

  const knowledge = read('src/views/settings/KnowledgeSettingsView.vue')
  assert.match(knowledge, /文档知识后端/)
  assert.match(knowledge, /产物检索缓存/)
  assert.match(knowledge, /代码仓库分类/)
  assert.doesNotMatch(knowledge, /pageindex/i)
  assert.match(knowledge, /confirm\(\{/)

  const memory = read('src/views/settings/MemorySettingsView.vue')
  assert.match(memory, /记忆后端/)
  assert.match(memory, /Claude Mem 运行配置/)
  assert.match(memory, /api\.testMemoryBackend/)
  assert.match(memory, /Hindsight/)

  const schedules = read('src/views/settings/SchedulesSettingsView.vue')
  for (const token of ['知识调度', '插件更新', '工作流调度', '调度状态', 'code_sync_cron', 'understand_cron', 'doc_sync_cron', 'ua_git_url', 'claude_mem_git_url', 'workflow_start_time', 'workflow_stop_time', 'understand_timeout_minutes']) {
    assert.match(schedules, new RegExp(token))
  }
  assert.match(schedules, /SchedulerStatusPanel/)

  const retention = read('src/views/settings/RetentionSettingsView.vue')
  for (const token of ['retention_detail_days', 'retention_history_days', 'retention_cleanup_time', '保留窗口预览', '确认缩短保留窗口并立即清理']) {
    assert.match(retention, new RegExp(token))
  }
  assert.match(retention, /confirm\(\{/)

  const gateway = read('src/views/settings/GatewaySettingsView.vue')
  assert.match(gateway, /顶层 MCP 工具/)
  assert.match(gateway, /mcp_timeout_seconds/)
  assert.match(gateway, /confirm\(\{/)
  assert.match(gateway, /listTopLevelMcpTools/)
})

test('公共模型连接支持清空回未配置状态（二次确认与成功/失败提示）', () => {
  const models = read('src/views/settings/ModelsSettingsView.vue')
  assert.match(models, /clearRetrievalProbeLlmConfig/)
  assert.match(models, /清空配置/)
  assert.match(models, /confirm\(\{/)
  assert.match(models, /确认清空/)
  assert.match(models, /base_url: ''/)
  assert.match(models, /model: ''/)
  assert.match(models, /clear_api_key: true/)
  assert.match(models, /公共模型连接已清空/)
  assert.match(models, /清空公共模型连接失败/)
  assert.match(models, /retrievalProbeLlmConfigured/)
})

test('用户与权限页沿用现有页面并统一维护管理员术语', () => {
  const view = read('src/views/system/AccessControlView.vue')
  const groups = read('src/views/system/AccessGroupManagementView.vue')
  assert.match(view, /维护管理员/)
  assert.doesNotMatch(view, /映射维护员|系统维护员/)
  assert.match(view, /\/settings\/users\/groups/)
  assert.match(view, /route\.query\.tab === 'groups'/)
  assert.match(groups, /工作台组级配置/)
})

test('同步配置保存错误与加载错误不再静默吞掉', () => {
  const sync = read('src/composables/useSyncConfigSection.ts')
  assert.match(sync, /loadError\.value = error\?\.message \|\| '加载同步配置失败'/)
  assert.match(sync, /saveError\.value = error\?\.message \|\| '保存配置失败'/)
  assert.match(sync, /mergeSyncConfigForFields\(baseline\.value, form\.value, fields\)/)
  for (const page of ['KnowledgeSettingsView', 'SchedulesSettingsView', 'RetentionSettingsView', 'GatewaySettingsView']) {
    const source = read(`src/views/settings/${page}.vue`)
    assert.match(source, /useSyncConfigSection\(/, page)
    assert.match(source, /loadError/, page)
    assert.match(source, /重试/, page)
  }
})

test('移动端导航可折叠、设置子页可横向滚动', () => {
  const shell = read('src/components/AppShell.vue')
  assert.match(shell, /sidebarOpen/)
  assert.match(shell, /aria-label="打开导航菜单"/)
  assert.match(shell, /aria-label="关闭导航菜单"/)
  assert.match(shell, /max-lg:ml-0/)
  const layout = read('src/views/settings/SettingsLayout.vue')
  assert.match(layout, /lg:flex-row/)
  assert.match(layout, /overflow-x-auto/)
})
