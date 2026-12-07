<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterView, useRoute, useRouter } from 'vue-router'
import AppShell from './components/AppShell.vue'
import AdminAccessControl from './components/AdminAccessControl.vue'
import SidebarAccount from './components/SidebarAccount.vue'
import type { NavGroup, NavItemAction } from './components/AppShell.vue'
import AppErrorBoundary from './components/AppErrorBoundary.vue'
import PageHeader from './components/PageHeader.vue'
import SidebarTourButton from './components/SidebarTourButton.vue'
import ConfirmDialog from './components/ui/dialog/ConfirmDialog.vue'
import { ToastViewport } from './components/ui/toast'
import { hasSubRoute, type NavigationMeta } from './router'
import { api } from './api/client'
import type { AccessActorContext } from './api/types'
import { authenticationRequired, authenticationRequiredPresentation } from './lib/accessFeedback'
import { hasPreferredSelection, subscribePreferredSelection } from './lib/dshWorkspacePreference'
import { openLastWorkspace } from './lib/workspaceQuickEntry'
import ErrorState from './components/ui/feedback/ErrorState.vue'

const route = useRoute()
const router = useRouter()
const actorContext = ref<AccessActorContext | null>(null)
const adminOnlyNavigationKeys = new Set(['system-config', 'access-control'])

// 一级入口不显示分组标题；其余项目沿用现有的信息架构分组。
const navigationGroups: NavGroup[] = [
  {
    items: [
      { key: 'dashboard', label: '平台概览', description: '查看平台运行状态和关键指标' },
      { key: 'profiles', label: '知识平面', description: '管理能力访问策略和权限' },
      { key: 'workspace', label: 'Agent 工作台', description: '选择 Coding Agent、范围与能力平面后进入工作台' },
    ],
  },
  {
    label: '知识管理',
    items: [
      { key: 'knowledge', label: '文档知识', description: '管理文档知识库和文档' },
      { key: 'code-repos', label: '代码知识', description: '管理代码仓库和知识图谱' },
      { key: 'memory', label: '记忆区块', description: '管理 profile 绑定的 claude-mem 记忆区块' },
      { key: 'business-ledgers', label: '业务台账', description: '管理由 Excel 维护、可受控查询的业务数据' },
      { key: 'services', label: '能力接入', description: '管理和配置 MCP/OpenAPI 服务连接' },
    ],
  },
  { label: '自动化', items: [{ key: 'workflow', label: '工作流管理', description: '管理和编排知识工作流' }] },
  {
    label: '调用观测',
    items: [
      { key: 'logs', label: '调用日志', description: '查看和分析工具调用记录' },
      { key: 'agent-runs', label: 'Agent 运行', description: '查看 Agent 运行记录、Prompt 和事件流' },
      { key: 'stats', label: '调用统计', description: '查看工具调用统计和趋势' },
    ],
  },
  {
    label: '系统管理',
    items: [
      { key: 'system-config', label: '系统管理', description: '配置调度计划、公共模型、仓库分类和知识后端' },
      { key: 'access-control', label: '小组权限', description: '维护用户与数据小组映射' },
      { key: 'model-evaluations', label: '模型评估', description: '以 Docker 隔离执行通用、数学、指令、代码和 Agent 评测' },
      { key: 'skills', label: 'Skill 管理', description: '维护内置技能提示词' },
      { key: 'scripts', label: '脚本管理', description: '管理受控脚本并在线测试运行' },
    ],
  },
]

const navMeta = computed(() => route.meta as NavigationMeta)
const activeNavKey = computed(() => navMeta.value.navKey || '')
const showPageHeader = computed(() => !navMeta.value.hideHeaderOnSubRoute || !hasSubRoute(route))

// 侧栏「Agent 工作台」右侧的快捷按钮：按浏览器记住的上次选择直接进入，无记忆时禁用。
const workspaceHasHistory = ref(hasPreferredSelection())
let stopWorkspaceSelectionWatch: (() => void) | null = null
const workspaceQuickAction = computed<NavItemAction>(() => {
  const disabled = !workspaceHasHistory.value
  const reason = '暂无历史选择'
  return {
    // 禁用按钮不可聚焦，原因同时写进名称与 aria-describedby 说明。
    label: disabled ? `直接进入最近访问的工作台，${reason}` : '直接进入最近访问的工作台',
    title: disabled ? reason : '直接进入最近访问的工作台',
    hint: disabled ? reason : undefined,
    disabled,
    onActivate: () => { openLastWorkspace(router) },
  }
})

const navGroups = computed(() => navigationGroups
  .map(group => ({
    ...group,
    items: group.items
      .filter(item => actorContext.value?.is_maintenance_admin || !adminOnlyNavigationKeys.has(item.key))
      .map(item => (item.key === 'workspace' ? { ...item, action: workspaceQuickAction.value } : item)),
  }))
  .filter(group => group.items.length > 0),
)

async function loadActorContext() {
  try {
    actorContext.value = await api.getAccessContext()
  } catch {
    // 401 会由全站认证失败状态接管；其他失败则按默认非管理员菜单展示。
  }
}

watch([actorContext, activeNavKey], ([actor, navKey]) => {
  if (actor && !actor.is_maintenance_admin && adminOnlyNavigationKeys.has(navKey)) {
    void router.replace({ name: 'dashboard' })
  }
})

onMounted(() => {
  void loadActorContext()
  // 同一标签页在选择页写入记忆后立即启用快捷按钮；其他标签页经 storage 事件同步。
  stopWorkspaceSelectionWatch = subscribePreferredSelection(() => {
    workspaceHasHistory.value = hasPreferredSelection()
  })
})

onUnmounted(() => {
  stopWorkspaceSelectionWatch?.()
  stopWorkspaceSelectionWatch = null
})

function returnToParent() {
  if (navMeta.value.backTo) void router.push(navMeta.value.backTo)
}
</script>

<template>
  <AppShell :nav-groups="navGroups" :active="activeNavKey">
    <template #footer>
      <div class="space-y-2">
        <SidebarTourButton />
        <AdminAccessControl />
        <SidebarAccount
          v-if="actorContext"
          :name="actorContext.user_name || actorContext.user_id"
          :user-id="actorContext.user_id"
          :group-name="actorContext.group_name"
        />
      </div>
    </template>
    <div class="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-scroll">
      <PageHeader
        v-if="showPageHeader"
        :title="navMeta.title || 'Agent Bridge'"
        :show-back="Boolean(navMeta.backTo)"
        @back="returnToParent"
      />
      <div class="min-w-0 p-7">
        <ErrorState
          v-if="authenticationRequired"
          :title="authenticationRequiredPresentation.title"
          :description="authenticationRequiredPresentation.description"
        />
        <RouterView v-else v-slot="{ Component }">
          <AppErrorBoundary :reset-key="route.fullPath">
            <component :is="Component" />
          </AppErrorBoundary>
        </RouterView>
      </div>
    </div>
    <ConfirmDialog />
    <ToastViewport />
  </AppShell>
</template>
