import { defineAsyncComponent, type Component } from 'vue'
import { createRouter, createWebHistory, type RouteLocationNormalized, type RouteRecordRaw } from 'vue-router'
import { canLeaveRoute } from './guards'
import AsyncViewError from '@/components/AsyncViewError.vue'
import { LoadingState } from '@/components/ui/feedback'

function asyncView(loader: () => Promise<Component>) {
  return defineAsyncComponent({
    loader,
    loadingComponent: LoadingState,
    errorComponent: AsyncViewError,
    delay: 150,
    timeout: 20_000,
    onError(error, retry, fail, attempts) {
      if (attempts === 1) retry()
      else fail()
    },
  })
}

const DashboardView = asyncView(() => import('@/views/dashboard/DashboardView.vue'))
const ServicesView = asyncView(() => import('@/views/capabilities/ServicesView.vue'))
const ProfilesView = asyncView(() => import('@/views/capabilities/ProfilesView.vue'))
const ToolDebugView = asyncView(() => import('@/views/capabilities/ToolDebugView.vue'))
const CodeRepoView = asyncView(() => import('@/views/knowledge/CodeRepoView.vue'))
const KnowledgeView = asyncView(() => import('@/views/knowledge/KnowledgeView.vue'))
const ModelEvaluationView = asyncView(() => import('@/views/system/ModelEvaluationView.vue'))
const AccessControlView = asyncView(() => import('@/views/system/AccessControlView.vue'))
const MemoryView = asyncView(() => import('@/views/knowledge/MemoryView.vue'))
const BusinessLedgerView = asyncView(() => import('@/views/knowledge/BusinessLedgerView.vue'))
const WorkflowView = asyncView(() => import('@/views/workflow/WorkflowView.vue'))
const SkillManagementView = asyncView(() => import('@/views/system/SkillManagementView.vue'))
const ScriptsView = asyncView(() => import('@/views/system/ScriptsView.vue'))
const LogsView = asyncView(() => import('@/views/monitoring/LogsView.vue'))
const StatsView = asyncView(() => import('@/views/monitoring/StatsView.vue'))
const AgentRunsView = asyncView(() => import('@/views/monitoring/AgentRunsView.vue'))
const WorkspaceView = asyncView(() => import('@/views/workspace/WorkspaceView.vue'))
const WorkspaceLiveView = asyncView(() => import('@/views/workspace/WorkspaceLiveView.vue'))
const NotFoundView = asyncView(() => import('@/views/NotFoundView.vue'))

// 系统设置中心：二级导航壳 + 按模块异步加载的子页。
const SettingsLayout = asyncView(() => import('@/views/settings/SettingsLayout.vue'))
const SettingsOverviewView = asyncView(() => import('@/views/settings/SettingsOverviewView.vue'))
const GeneralSettingsView = asyncView(() => import('@/views/settings/GeneralSettingsView.vue'))
const ModelsSettingsView = asyncView(() => import('@/views/settings/ModelsSettingsView.vue'))
const WorkspaceSettingsView = asyncView(() => import('@/views/settings/WorkspaceSettingsView.vue'))
const KnowledgeSettingsView = asyncView(() => import('@/views/settings/KnowledgeSettingsView.vue'))
const MemorySettingsView = asyncView(() => import('@/views/settings/MemorySettingsView.vue'))
const SchedulesSettingsView = asyncView(() => import('@/views/settings/SchedulesSettingsView.vue'))
const RetentionSettingsView = asyncView(() => import('@/views/settings/RetentionSettingsView.vue'))
const GatewaySettingsView = asyncView(() => import('@/views/settings/GatewaySettingsView.vue'))

export interface NavigationMeta {
  navKey?: string
  title?: string
  hideHeaderOnSubRoute?: boolean
  backTo?: string
  settingsModule?: string
}

function subRoute(route: RouteLocationNormalized): string {
  const segments = route.params.routeKey
  const path = Array.isArray(segments) ? segments.join('/') : String(segments || '')
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(route.query)) {
    if (Array.isArray(value)) value.forEach(item => { if (item != null) query.append(key, item) })
    else if (value != null) query.set(key, value)
  }
  const queryString = query.toString()
  return queryString ? `${path}?${queryString}` : path
}

const routes: RouteRecordRaw[] = [
  { path: '/', redirect: { name: 'dashboard' } },
  { path: '/dashboard', name: 'dashboard', component: DashboardView, meta: { navKey: 'dashboard', title: '平台概览' } },
  { path: '/services/:routeKey(.*)*', name: 'services', component: ServicesView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'services', title: '能力接入', hideHeaderOnSubRoute: true } },
  { path: '/profiles/:routeKey(.*)*', name: 'profiles', component: ProfilesView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'profiles', title: '能力平面', hideHeaderOnSubRoute: true } },
  { path: '/tool-debug', name: 'tool-debug', component: ToolDebugView, meta: { navKey: 'tool-debug', title: '工具调试', backTo: '/services' } },
  { path: '/knowledge/:routeKey(.*)*', name: 'knowledge', component: KnowledgeView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'knowledge', title: '文档知识', hideHeaderOnSubRoute: true } },
  { path: '/code-repos/:routeKey(.*)*', name: 'code-repos', component: CodeRepoView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'code-repos', title: '代码知识', hideHeaderOnSubRoute: true } },
  { path: '/memory/:routeKey(.*)*', name: 'memory', component: MemoryView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'memory', title: '记忆区块', hideHeaderOnSubRoute: true } },
  { path: '/business-ledgers/:routeKey(.*)*', name: 'business-ledgers', component: BusinessLedgerView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'business-ledgers', title: '业务台账', hideHeaderOnSubRoute: true } },
  { path: '/workflow/:routeKey(.*)*', name: 'workflow', component: WorkflowView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'workflow', title: '工作流管理', hideHeaderOnSubRoute: true } },
  { path: '/logs', name: 'logs', component: LogsView, meta: { navKey: 'logs', title: '调用日志' } },
  { path: '/agent-runs/:routeKey(.*)*', name: 'agent-runs', component: AgentRunsView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'agent-runs', title: 'Agent 运行', hideHeaderOnSubRoute: true } },
  { path: '/stats', name: 'stats', component: StatsView, meta: { navKey: 'stats', title: '调用统计' } },
  {
    path: '/settings',
    component: SettingsLayout,
    meta: { navKey: 'settings', title: '系统设置', settingsModule: 'overview' },
    children: [
      { path: '', name: 'settings', component: SettingsOverviewView, meta: { navKey: 'settings', title: '系统设置', settingsModule: 'overview' } },
      { path: 'general', name: 'settings-general', component: GeneralSettingsView, meta: { navKey: 'settings', title: '通用与安全', settingsModule: 'general' } },
      { path: 'models', name: 'settings-models', component: ModelsSettingsView, meta: { navKey: 'settings', title: '模型与接入', settingsModule: 'models' } },
      { path: 'workspace', name: 'settings-workspace', component: WorkspaceSettingsView, meta: { navKey: 'settings', title: 'Agent 工作台', settingsModule: 'workspace' } },
      { path: 'knowledge', name: 'settings-knowledge', component: KnowledgeSettingsView, meta: { navKey: 'settings', title: '知识与检索', settingsModule: 'knowledge' } },
      { path: 'memory', name: 'settings-memory', component: MemorySettingsView, meta: { navKey: 'settings', title: '记忆', settingsModule: 'memory' } },
      { path: 'schedules', name: 'settings-schedules', component: SchedulesSettingsView, meta: { navKey: 'settings', title: '调度与任务', settingsModule: 'schedules' } },
      { path: 'retention', name: 'settings-retention', component: RetentionSettingsView, meta: { navKey: 'settings', title: '数据保留', settingsModule: 'retention' } },
      { path: 'gateway', name: 'settings-gateway', component: GatewaySettingsView, meta: { navKey: 'settings', title: '能力网关', settingsModule: 'gateway' } },
      { path: 'users/:routeKey(.*)*', name: 'settings-users', component: AccessControlView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'settings', title: '用户与权限', settingsModule: 'users' } },
    ],
  },
  // 兼容旧书签与链接：/system-config 旧单页与 /access-control 旧用户权限页统一进入系统设置。
  { path: '/system-config', redirect: to => ({ name: 'settings', query: to.query, hash: to.hash }) },
  {
    path: '/access-control/:routeKey(.*)*',
    redirect: (to) => {
      const segments = to.params.routeKey
      const path = Array.isArray(segments) ? segments.join('/') : String(segments || '')
      return {
        path: path ? `/settings/users/${path}` : '/settings/users',
        query: to.query,
        hash: to.hash,
      }
    },
  },
  { path: '/model-evaluations/:routeKey(.*)*', name: 'model-evaluations', component: ModelEvaluationView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'model-evaluations', title: '模型评估', hideHeaderOnSubRoute: true } },
  { path: '/skills', name: 'skills', component: SkillManagementView, meta: { navKey: 'skills', title: 'Skill 管理' } },
  { path: '/scripts/:routeKey(.*)*', name: 'scripts', component: ScriptsView, props: route => ({ routeKey: subRoute(route) }), meta: { navKey: 'scripts', title: '脚本管理', hideHeaderOnSubRoute: true } },
  { path: '/workspace', name: 'workspace', component: WorkspaceView, meta: { navKey: 'workspace', title: 'Agent 工作台' } },
  { path: '/workspace/live', name: 'workspace-live', component: WorkspaceLiveView, meta: { navKey: 'workspace', title: 'Agent 工作台' } },
  { path: '/:pathMatch(.*)*', name: 'not-found', component: NotFoundView, meta: { title: '页面不存在' } },
]

export function hasSubRoute(route: RouteLocationNormalized): boolean {
  const value = route.params.routeKey
  return Array.isArray(value) ? value.length > 0 : Boolean(value)
}

export const router = createRouter({
  history: createWebHistory('/agent-bridge/'),
  routes,
  scrollBehavior: () => ({ top: 0 }),
})

router.beforeEach((to, from) => canLeaveRoute(to, from))

export { routes, subRoute }
