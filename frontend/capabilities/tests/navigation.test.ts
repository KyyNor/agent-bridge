import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { resolve } from 'node:path'

const root = resolve(import.meta.dirname, '..')
const router = readFileSync(resolve(root, 'src/router/index.ts'), 'utf8')
const app = readFileSync(resolve(root, 'src/App.vue'), 'utf8')
const appShell = readFileSync(resolve(root, 'src/components/AppShell.vue'), 'utf8')
const workspaceView = readFileSync(resolve(root, 'src/views/workspace/WorkspaceView.vue'), 'utf8')
const workspaceQuickEntry = readFileSync(resolve(root, 'src/lib/workspaceQuickEntry.ts'), 'utf8')
const pageHeader = readFileSync(resolve(root, 'src/components/PageHeader.vue'), 'utf8')
const viteConfig = readFileSync(resolve(root, 'vite.config.ts'), 'utf8')

test('uses Vue Router History mode and has explicit deep-link routes', () => {
  assert.match(router, /createWebHistory\('\/agent-bridge\/'\)/)
  assert.match(router, /path: '\/services\/:routeKey\(\.\*\)\*'/)
  assert.match(router, /path: '\/workflow\/:routeKey\(\.\*\)\*'/)
  assert.match(router, /path: '\/agent-runs\/:routeKey\(\.\*\)\*'/)
  assert.match(router, /path: '\/model-evaluations\/:routeKey\(\.\*\)\*'/)
  assert.match(router, /path: '\/:pathMatch\(\.\*\)\*'/)
  assert.match(viteConfig, /agent-bridge-dev-history-fallback/)
  assert.match(viteConfig, /startsWith\('\/agent-bridge\/'\)/)
})

test('App delegates view selection to RouterView and no longer owns fragment history', () => {
  assert.match(app, /<RouterView(?: v-else)? v-slot=/)
  assert.doesNotMatch(app, /hashchange|popstate|location\.hash|window\.history/)
  assert.doesNotMatch(app, /<DashboardView v-if/)
})

test('navigation configuration reflects the confirmed information architecture', () => {
  assert.match(app, /items: \[[\s\S]*key: 'dashboard', label: '平台概览'[\s\S]*key: 'profiles', label: '能力平面'[\s\S]*\],[\s\S]*label: '知识管理'/)
  assert.match(app, /label: '知识管理',[\s\S]*key: 'services'/)
  assert.doesNotMatch(app, /能力治理/)
  assert.doesNotMatch(app, /key: 'tools', label: '工具目录'/)
  assert.doesNotMatch(app, /key: 'tool-debug', label: '工具调试'/)
})

test('system settings navigation is limited to maintenance administrators', () => {
  assert.match(app, /const adminOnlyNavigationKeys = new Set\(\['settings'\]\)/)
  assert.match(app, /actorContext\.value\?\.is_maintenance_admin \|\| !adminOnlyNavigationKeys\.has\(item\.key\)/)
  assert.match(app, /!actor\.is_maintenance_admin && adminOnlyNavigationKeys\.has\(navKey\)/)
  assert.match(app, /router\.replace\(\{ name: 'dashboard' \}\)/)
  assert.match(app, /label: '系统设置'[\s\S]*key: 'settings'/)
  assert.doesNotMatch(app, /key: 'system-config'/)
  assert.doesNotMatch(app, /key: 'access-control'/)
})

test('secondary capability tool pages use the shared page-header return pattern', () => {
  assert.doesNotMatch(router, /path: '\/tools'/)
  assert.match(router, /path: '\/tool-debug'.*backTo: '\/services'/)
  assert.match(app, /:show-back="Boolean\(navMeta\.backTo\)"/)
  assert.match(app, /@back="returnToParent"/)
  assert.match(pageHeader, /v-if="showBack"[^>]*@click="\$emit\('back'\)"/)
  assert.match(pageHeader, /<ArrowLeft/)
  assert.match(pageHeader, />\s*返回\s*</)
})

test('workspace nav item exposes a square quick-entry button driven by the remembered selection', () => {
  // 主按钮语义不变：仍进入选择页。
  assert.match(app, /key: 'workspace', label: 'Agent 工作台'/)
  // 快捷按钮随浏览器记忆启用/禁用，并由同标签页写入事件即时更新。
  assert.match(app, /workspaceHasHistory/)
  assert.match(app, /hasPreferredSelection/)
  assert.match(app, /subscribePreferredSelection/)
  assert.match(app, /openLastWorkspace\(router\)/)
  assert.match(app, /暂无历史选择/)
  // 方形图标按钮带 aria-label、title，并在无记忆时禁用。
  assert.match(appShell, /item\.action/)
  assert.match(appShell, /:disabled="item\.action\.disabled"/)
  assert.match(appShell, /:aria-label="item\.action\.label"/)
  assert.match(appShell, /:title="item\.action\.title"/)
  assert.match(appShell, /ArrowUpRight/)
  // 禁用按钮不可聚焦：原因同时写进名称，并经 aria-describedby 关联视觉隐藏说明。
  assert.match(app, /暂无历史选择/)
  assert.match(app, /label: disabled \? `直接进入最近访问的工作台，\$\{reason\}`/)
  assert.match(appShell, /function navActionHintId\(key: string\): string \{\s*return `nav-action-hint-\$\{key\}`/)
  assert.match(appShell, /:aria-describedby="item\.action\.hint \? navActionHintId\(item\.key\) : undefined"/)
  assert.match(appShell, /:id="navActionHintId\(item\.key\)"/)
  assert.match(appShell, /class="sr-only"/)
  // 选择页与快捷入口共用同一套 live 参数拼接，页面不再自己解析 query。
  assert.match(workspaceView, /openWorkspaceLive/)
  assert.match(workspaceView, /defaultWorkspaceMode\(browserSecurityReason\.value\)/)
  assert.doesNotMatch(workspaceView, /name: 'workspace-live'/)
  assert.match(workspaceQuickEntry, /name: 'workspace-live'/)
  assert.match(workspaceQuickEntry, /'_blank', 'noopener'/)
})
