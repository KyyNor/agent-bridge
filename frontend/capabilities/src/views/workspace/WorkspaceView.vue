<script setup lang="ts">
import {
  WEB_WORKSPACE_CLIENT_REQUIRED_REASON,
  WORKSPACE_MODE_ORDER,
  currentRemoteBrowserUnavailableReason,
  currentWebWorkspaceUnavailableReason,
  defaultWorkspaceMode,
  defaultWorkspaceModeForAvailability,
  hasAvailableWorkspaceMode,
  isRunningInIsolatedClient,
  workspaceNoAvailableModeReason,
  type WorkspaceMode,
  type WorkspaceModeAvailability,
} from '../../lib/workspaceBrowser'
import { copyTextToClipboard } from '../../lib/clipboard'
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ExternalLink } from '@lucide/vue'
import { api } from '../../api/client'
import type { DshRuntimeStatus, ProjectProfile, WorkspaceAgent, WorkspaceAgentDescriptor, WorkspaceScope } from '../../api/types'
import {
  readPreferredSelection,
  resolvePreferredProfile,
  writePreferredSelection,
} from '../../lib/dshWorkspacePreference'
import { openWorkspaceLive } from '../../lib/workspaceQuickEntry'
import { formatLocalDatetime } from '../../lib/time'
import {
  DEFAULT_WORKSPACE_AGENT,
  WORKSPACE_AGENTS,
  WORKSPACE_STATUS_LABELS,
  isWorkspaceAlive,
  workspaceAgentLabel,
  workspaceAgentSupportsTerminal,
  workspaceEntryUrl,
  workspaceTitle,
} from '../../lib/workspaceAgents'
import { Button } from '../../components/ui/button'
import { Card, CardContent } from '../../components/ui/card'
import StatusBadge from '../../components/StatusBadge.vue'
import ErrorState from '../../components/ui/feedback/ErrorState.vue'
import WorkspaceOptionGrid from '../../components/dsh/WorkspaceOptionGrid.vue'
import WorkspaceBrowserModeControl from '../../components/dsh/WorkspaceBrowserModeControl.vue'
import WorkspaceWebModeControl from '../../components/dsh/WorkspaceWebModeControl.vue'

/** 选择卡片的数据形状：与 WorkspaceOptionGrid 的泛型 props 对应。 */
type Option<T extends string> = {
  value: T
  label: string
  sublabel?: string
  description?: string
}

const router = useRouter()
const loading = ref(true)
const profiles = ref<ProjectProfile[]>([])
const profilesError = ref('')
const selectedProfile = ref('')
const agent = ref<WorkspaceAgent>(DEFAULT_WORKSPACE_AGENT)
const scope = ref<WorkspaceScope>('personal')
const webUnavailableReason = currentWebWorkspaceUnavailableReason()
const isolatedClient = isRunningInIsolatedClient()
const webClientGuide = isolatedClient ? '' : WEB_WORKSPACE_CLIENT_REQUIRED_REASON
const browserSecurityReason = computed(() => currentRemoteBrowserUnavailableReason())
const mode = ref<WorkspaceMode>(defaultWorkspaceMode(browserSecurityReason.value))
// 初始默认模式要等 Agent 目录返回远程浏览器可用性后再落定，期间用户不可操作。
const ready = ref(false)
const runtime = ref<DshRuntimeStatus | null>(null)
const actionError = ref('')
const stopping = ref(false)
const copyingHandoff = ref(false)
const copyNotice = ref('')

const activeProfiles = computed(() => profiles.value.filter(profile => profile.status === 'active'))
const running = computed(() => isWorkspaceAlive(runtime.value?.status))
// 共享 runtime 运行期间能力平面锁定为其 active profile，不允许修改。
const profileLocked = computed(() => scope.value === 'shared' && (running.value || runtime.value?.status === 'unhealthy'))

/** 后端目录不可用时的兜底目录：两种 Agent 的能力平面入口固定存在。 */
const agents = ref<WorkspaceAgentDescriptor[]>([])
const dshMergeState = ref('')
const dshMergePending = ref(false)
const descriptor = computed(() => agents.value.find(item => item.agent === agent.value) || null)
// 展示名优先取后端目录，取不到时用前端兜底文案。
const agentLabel = computed(() => descriptor.value?.display_name || workspaceAgentLabel(agent.value))
const sharedSupported = computed(() => descriptor.value ? descriptor.value.supports_shared : true)
const terminalSupported = computed(() =>
  (scope.value === 'personal' && descriptor.value?.personal_agent)
    ? workspaceAgentSupportsTerminal(descriptor.value.personal_agent)
    : descriptor.value ? descriptor.value.supports_terminal !== false : workspaceAgentSupportsTerminal(agent.value))
const browserSupported = computed(() =>
  descriptor.value ? descriptor.value.supports_browser !== false : false)
const browserAvailable = computed(() =>
  browserSupported.value
  && descriptor.value?.browser_available !== false
  && !browserSecurityReason.value)
const browserUnavailableReason = computed(() => {
  if (!descriptor.value) return '无法获取远程浏览器状态。'
  if (!browserSupported.value) return `${agentLabel.value} 暂不支持远程浏览器。`
  if (browserSecurityReason.value) return browserSecurityReason.value
  return descriptor.value.browser_unavailable_reason || ''
})

const agentOptions = computed<Option<WorkspaceAgent>[]>(() => agents.value.map(item => ({
  value: item.agent,
  label: item.display_name || workspaceAgentLabel(item.agent),
})))
const scopeOptions = computed<Option<WorkspaceScope>[]>(() => {
  const options: Option<WorkspaceScope>[] = [
    { value: 'personal', label: '个人', description: '独立工作台、会话与记忆' },
    { value: 'shared', label: '小组', description: '与同组成员共享工作台、会话与记忆' },
  ]
  return sharedSupported.value && mode.value !== 'terminal' ? options : options.filter(option => option.value === 'personal')
})
const profileOptions = computed<Option<string>[]>(() => [
  {
    value: '',
    label: '不使用能力平面',
    description: '仅使用工作台自带的模型与工具',
  },
  ...activeProfiles.value.map(profile => ({
    value: profile.profile_key,
    label: profile.name,
    sublabel: profile.profile_key,
    description: profile.description || '',
  })),
])

type ModeButton = {
  value: WorkspaceMode
  label: string
  disabled: boolean
  hintId: string
  hint: string
  hintClass: string
}

const modeButtons = computed<ModeButton[]>(() => {
  const byMode: Record<WorkspaceMode, Omit<ModeButton, 'value'>> = {
    browser: {
      label: '远程浏览器',
      disabled: !browserAvailable.value,
      hintId: 'workspace-browser-unavailable',
      hint: browserAvailable.value ? '' : browserUnavailableReason.value,
      hintClass: 'text-xs text-muted-foreground',
    },
    terminal: {
      label: '网页终端',
      disabled: !terminalSupported.value,
      hintId: 'workspace-terminal-unavailable',
      hint: terminalSupported.value ? '' : `${agentLabel.value} 暂不支持网页终端。`,
      hintClass: 'text-xs text-muted-foreground',
    },
    web: {
      label: 'Web 工作台',
      disabled: !!webUnavailableReason,
      hintId: 'workspace-web-unavailable',
      hint: webUnavailableReason || '',
      hintClass: 'text-xs text-warning-soft-fg',
    },
  }
  return WORKSPACE_MODE_ORDER.map(value => ({ value, ...byMode[value] }))
})
const modeHints = computed(() => modeButtons.value.filter(option => option.disabled && option.hint))
const modeAvailability = computed<WorkspaceModeAvailability>(() => ({
  browserAvailable: browserAvailable.value,
  terminalSupported: terminalSupported.value,
  webAvailable: !webUnavailableReason,
}))
const hasAvailableMode = computed(() => hasAvailableWorkspaceMode(modeAvailability.value))
const noAvailableModeReason = computed(() => hasAvailableMode.value
  ? ''
  : workspaceNoAvailableModeReason(agent.value, descriptor.value, {
      browserSecurityReason: browserSecurityReason.value,
      webUnavailableReason: webUnavailableReason,
    }))

/** 当前模式不可用时的回落：远程浏览器 → 网页终端（隔离客户端内 Web 优先）。 */
function fallbackWorkspaceMode(): WorkspaceMode {
  return defaultWorkspaceModeForAvailability(modeAvailability.value, isolatedClient)
}

watch(mode, () => {
  if (!ready.value) return
  actionError.value = ''
  copyNotice.value = ''
  if (mode.value === 'terminal') scope.value = 'personal'
  if (mode.value === 'browser' && !browserAvailable.value) {
    mode.value = fallbackWorkspaceMode()
    return
  }
  void loadRuntime()
})
watch(scope, () => {
  if (!ready.value) return
  actionError.value = ''
  copyNotice.value = ''
  void loadRuntime()
})
watch(agent, () => {
  if (!ready.value) return
  actionError.value = ''
  copyNotice.value = ''
  // 当前模式与 Agent 能力不匹配时回落到可用模式，避免进入必然失败的组合。
  if (mode.value === 'terminal' && !terminalSupported.value) mode.value = fallbackWorkspaceMode()
  if (mode.value === 'browser' && !browserAvailable.value) mode.value = fallbackWorkspaceMode()
  // Agent 不支持小组共享时回落到个人范围，避免进入必然失败的组合。
  if (scope.value === 'shared' && !sharedSupported.value) scope.value = 'personal'
  else void loadRuntime()
})
watch(selectedProfile, () => {
  if (!ready.value) return
  copyNotice.value = ''
})
watch(terminalSupported, () => {
  if (!ready.value) return
  if (mode.value === 'terminal' && !terminalSupported.value) mode.value = fallbackWorkspaceMode()
})

onMounted(async () => {
  const preferred = readPreferredSelection()
  agent.value = preferred.agent
  await loadAgents()
  // 远程浏览器可用时默认选中；不可用时回退网页终端（终端不可用再保留现有降级）。
  const resolvedMode = fallbackWorkspaceMode()
  mode.value = resolvedMode
  const preferredScope = resolvedMode === 'terminal' ? 'personal' : preferred.scope
  scope.value = preferredScope === 'shared' && !sharedSupported.value ? 'personal' : preferredScope
  await Promise.all([loadProfiles(), loadRuntime(), loadDshMergeStatus()])
  loading.value = false
  ready.value = true
})

async function loadAgents() {
  try {
    const list = await api.listWorkspaceAgents()
    agents.value = list.length ? list : fallbackAgents()
  } catch {
    agents.value = fallbackAgents()
  }
  // 记忆中的 Agent 不在当前部署目录内时回落到默认 Agent。
  if (!agents.value.some(item => item.agent === agent.value)) agent.value = DEFAULT_WORKSPACE_AGENT
  if (scope.value === 'shared' && !sharedSupported.value) scope.value = 'personal'
}

function fallbackAgents(): WorkspaceAgentDescriptor[] {
  return WORKSPACE_AGENTS.map(item => ({
    agent: item,
    display_name: workspaceAgentLabel(item),
    workspace_url: workspaceEntryUrl(item, 'personal'),
    shared_workspace_url: workspaceEntryUrl(item, 'shared'),
    supports_shared: true,
    supports_terminal: workspaceAgentSupportsTerminal(item),
    supports_browser: false,
    browser_available: false,
    browser_unavailable_reason: '无法获取远程浏览器状态。',
  }))
}

async function loadProfiles() {
  profilesError.value = ''
  try {
    profiles.value = await api.listProfiles()
    // 默认选中浏览器记忆的能力平面；记忆失效（被删/停用/无权限）时清除并回落。
    selectedProfile.value = resolvePreferredProfile(
      activeProfiles.value.map(profile => profile.profile_key),
    )
  } catch (e: any) {
    profiles.value = []
    profilesError.value = e.message || '无法加载能力平面'
  }
}

async function loadRuntime() {
  const requestedAgent = agent.value
  const requestedScope = scope.value
  const requestedMode = mode.value
  try {
    const status = await api.getDshRuntimeStatus(
      requestedScope,
      requestedAgent,
      requestedMode === 'browser' ? 'web' : requestedMode,
    )
    // 快速切换 Agent/范围时丢弃过期响应，避免状态卡展示上一个实例。
    if (requestedAgent !== agent.value || requestedScope !== scope.value || requestedMode !== mode.value) return
    runtime.value = status
  } catch {
    runtime.value = null
    return
  }
  // 共享 runtime 已运行：以 Runtime 当前 active profile 为准，覆盖浏览器旧选择。
  if (scope.value === 'shared' && running.value && runtime.value?.profile_key !== undefined) {
    selectedProfile.value = runtime.value.profile_key || ''
  }
}

/** 在新标签页打开伪全屏工作台；Agent、范围与能力平面经查询串传递，授权在目标页完成。
 *  当前选择记入浏览器 localStorage，下次进入默认选中同一组合。 */
function openWorkspace() {
  if (!hasAvailableMode.value) return
  writePreferredSelection({ agent: agent.value, scope: scope.value, profileKey: selectedProfile.value })
  openWorkspaceLive(router, {
    agent: agent.value,
    scope: scope.value,
    profileKey: selectedProfile.value,
    mode: mode.value,
  })
}

/** 普通浏览器选中 Web 工作台时，签发一次性直达链接并复制到剪贴板。 */
async function copyClientHandoffLink() {
  if (copyingHandoff.value) return
  copyingHandoff.value = true
  copyNotice.value = ''
  actionError.value = ''
  try {
    writePreferredSelection({ agent: agent.value, scope: scope.value, profileKey: selectedProfile.value })
    const handoff = await api.createWorkspaceClientHandoff({
      agent: agent.value,
      scope: scope.value,
      profile_key: selectedProfile.value || null,
    })
    const copied = await copyTextToClipboard(handoff.handoff_url || handoff.handoff_path)
    if (!copied) throw new Error('复制到剪贴板失败，请允许剪贴板权限后重试。')
    copyNotice.value = '已复制直达链接（5 分钟内有效），切换到隔离客户端即可自动打开'
  } catch (e: any) {
    actionError.value = e.message || '复制直达链接失败'
  } finally {
    copyingHandoff.value = false
  }
}

function handlePrimaryAction() {
  if (mode.value === 'web' && !isolatedClient) {
    void copyClientHandoffLink()
    return
  }
  openWorkspace()
}

async function loadDshMergeStatus() {
  try {
    dshMergeState.value = (await api.getDshMergeStatus()).state
  } catch {
    dshMergeState.value = ''
  }
}

async function mergeDshWorkspaces() {
  if (!window.confirm('确定合并个人 DSH 和 DSH Bots 工作台吗？迁移期间会停止这两个个人实例，旧目录会保留。')) return
  dshMergePending.value = true
  actionError.value = ''
  try {
    dshMergeState.value = (await api.confirmDshMerge()).state
    await loadAgents()
    await loadRuntime()
  } catch (error) {
    actionError.value = error instanceof Error ? error.message : '合并失败，可重试'
    await loadDshMergeStatus()
  } finally {
    dshMergePending.value = false
  }
}

async function stopRuntime() {
  if (scope.value === 'shared'
    && !window.confirm(`停止小组共享 ${agentLabel.value} 会影响同组的其他成员，确定停止吗？`)) {
    return
  }
  stopping.value = true
  actionError.value = ''
  try {
    await api.stopDshRuntime(scope.value, agent.value, mode.value === 'browser' ? 'web' : mode.value)
    await loadRuntime()
  } catch (e: any) {
    actionError.value = e.message || '停止工作台失败'
  } finally {
    stopping.value = false
  }
}
</script>

<template>
  <div v-if="loading" class="py-12 text-center text-sm text-muted-foreground">加载中...</div>
  <div v-else class="space-y-4">
    <!-- 当前工作台状态 -->
    <Card>
      <CardContent class="p-5">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="min-w-0 space-y-2">
            <div class="flex flex-wrap items-center gap-2" role="status">
              <h2 class="text-sm font-semibold">{{ workspaceTitle(agent, scope) }}</h2>
              <StatusBadge
                :status="running ? 'running' : 'disabled'"
                :label="runtime ? WORKSPACE_STATUS_LABELS[runtime.status] || runtime.status : '未知'"
              />
            </div>
            <div class="flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground empty:hidden">
              <span v-if="runtime?.linux_user">运行身份：<span class="font-mono">{{ runtime.linux_user }}</span>（小组 Linux 用户）</span>
              <span v-if="runtime?.profile_key">当前能力平面：<span class="font-mono">{{ runtime.profile_key }}</span></span>
              <span v-if="runtime?.last_access_at">最近访问：{{ formatLocalDatetime(runtime.last_access_at) }}</span>
              <span v-if="running">空闲 {{ runtime?.idle_minutes ?? 0 }} 分钟（长期未使用会自动回收）</span>
            </div>
          </div>
          <div class="flex flex-wrap gap-2">
            <Button v-if="dshMergeState === 'confirmation_required'" variant="outline" size="sm"
              :disabled="dshMergePending" @click="mergeDshWorkspaces()">
              {{ dshMergePending ? '正在合并…' : '合并 DSH 和 DSH Bots' }}
            </Button>
            <Button variant="outline" size="sm" @click="loadRuntime()">刷新</Button>
            <Button v-if="running" variant="outline" size="sm" :disabled="stopping" @click="stopRuntime()">
              {{ stopping ? '停止中...' : `停止 ${agentLabel} 工作台` }}
            </Button>
          </div>
        </div>
        <p v-if="scope === 'shared' && running" class="mt-2 text-xs text-muted-foreground">停止共享工作台会影响同组其他成员</p>
        <p v-if="dshMergeState === 'shared_profile_conflict'" class="mt-2 text-xs text-muted-foreground">
          个人与共享工作台共用底层目录，此账号无法单独合并。
        </p>
        <p v-if="actionError" role="alert" class="mt-2 text-xs text-destructive">{{ actionError }}</p>
      </CardContent>
    </Card>

    <!-- Agent、范围与能力平面选择 -->
    <Card>
      <CardContent class="space-y-5 p-5">
        <div class="grid gap-5 xl:grid-cols-2">
          <fieldset class="min-w-0">
            <legend class="mb-2 text-sm font-medium">Coding Agent</legend>
            <WorkspaceOptionGrid v-model="agent" name="workspace-agent" :options="agentOptions" />
          </fieldset>
          <fieldset class="min-w-0">
            <legend class="mb-2 text-sm font-medium">界面</legend>
            <div class="flex flex-wrap items-center gap-2">
              <template v-for="option in modeButtons" :key="option.value">
                <WorkspaceBrowserModeControl
                  v-if="option.value === 'browser'"
                  :label="option.label"
                  :active="hasAvailableMode && mode === option.value"
                  :disabled="option.disabled"
                  :described-by="option.disabled ? option.hintId : undefined"
                  @select="mode = option.value"
                />
                <WorkspaceWebModeControl
                  v-else-if="option.value === 'web'"
                  :label="option.label"
                  :active="hasAvailableMode && mode === option.value"
                  :disabled="option.disabled"
                  :described-by="option.disabled ? option.hintId : undefined"
                  download-href="/api/v1/agent-workspace/client/download"
                  @select="mode = option.value"
                />
                <button
                  v-else
                  type="button"
                  :aria-pressed="hasAvailableMode && mode === option.value"
                  :disabled="option.disabled"
                  :aria-describedby="option.disabled ? option.hintId : undefined"
                  class="inline-flex h-8 items-center rounded-full border border-border bg-background px-3 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:opacity-50"
                  :class="hasAvailableMode && mode === option.value
                    ? 'bg-primary/5 text-primary'
                    : 'text-foreground hover:bg-muted'"
                  @click="mode = option.value"
                >{{ option.label }}</button>
              </template>
              <p
                v-for="option in modeHints"
                :key="option.hintId"
                :id="option.hintId"
                :class="option.hintClass"
              >{{ option.hint }}</p>
            </div>
            <p v-if="mode === 'terminal' && terminalSupported" class="mt-2 text-xs text-muted-foreground">终端仅支持个人范围。每个 Agent 一个会话，同时只允许一个页面输入。</p>
            <p v-else-if="mode === 'browser' && browserAvailable" class="mt-2 text-xs text-muted-foreground">在新标签页启动远程浏览器容器，自动登录并打开所选工作台页面；容器内浏览器挂载所属 Linux 用户 home 目录。点击「远程浏览器」右侧齿轮可设置运行位置（本地 / 远程）与分辨率（按账号保存，下次启动生效）。</p>
            <p v-else-if="mode === 'web' && webClientGuide" class="mt-2 text-xs text-muted-foreground">{{ webClientGuide }}</p>
            <p v-else-if="mode === 'web' && !webUnavailableReason" class="mt-2 text-xs text-muted-foreground">原生 Web 工作台在专用隔离客户端中打开；右侧下载按钮可下载 智能中枢 Agent 客户端（Windows 绿色版）。</p>
          </fieldset>
        </div>

        <div class="grid gap-5 border-t border-border pt-5 xl:grid-cols-2">
          <fieldset class="min-w-0">
            <legend class="mb-2 text-sm font-medium">工作空间范围</legend>
            <WorkspaceOptionGrid v-model="scope" name="workspace-scope" :options="scopeOptions" />
          </fieldset>
          <div class="min-w-0">
            <ErrorState v-if="profilesError" title="无法加载能力平面" :description="profilesError" compact>
              <Button variant="outline" size="sm" @click="loadProfiles()">重试</Button>
            </ErrorState>
            <fieldset v-else :disabled="profileLocked">
              <legend class="mb-2 text-sm font-medium">能力平面</legend>
              <p class="mb-2 text-xs text-muted-foreground">通过 MCP 提供 Agent Bridge 的工具与知识。</p>
              <p v-if="profileLocked" class="mb-2 text-xs text-muted-foreground">共享工作台的能力平面已锁定。</p>
              <WorkspaceOptionGrid v-model="selectedProfile" name="workspace-profile" :options="profileOptions" stacked />
            </fieldset>
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-3 border-t border-border pt-5">
          <Button
            size="sm"
            :disabled="!hasAvailableMode || (mode === 'web' && !isolatedClient && copyingHandoff)"
            :aria-describedby="!hasAvailableMode ? 'workspace-no-available-mode' : undefined"
            @click="handlePrimaryAction()"
          >
            <ExternalLink :size="14" aria-hidden="true" />{{
              mode === 'web' && !isolatedClient
                ? (copyingHandoff ? '正在复制...' : '复制隔离客户端链接')
                : `进入 ${agentLabel}`
            }}
          </Button>
          <span v-if="hasAvailableMode" class="text-xs text-muted-foreground">
            {{ mode === 'browser'
              ? '在新标签页打开远程浏览器。容器按需启动，首次启动可能需要约一分钟。'
              : mode === 'web' && !isolatedClient
                ? '链接 5 分钟内有效且只能使用一次。'
                : '在新标签页打开。工作台未运行时，启动约需 10 秒。' }}
          </span>
          <p v-if="copyNotice" role="status" class="text-xs text-primary">{{ copyNotice }}</p>
          <p v-else-if="mode === 'web' && !isolatedClient && actionError" role="alert" class="text-xs text-destructive">{{ actionError }}</p>
          <p v-else-if="!hasAvailableMode" id="workspace-no-available-mode" role="alert" class="text-xs text-warning-soft-fg">{{ noAvailableModeReason }}</p>
        </div>
      </CardContent>
    </Card>
  </div>
</template>
