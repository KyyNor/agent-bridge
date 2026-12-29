<script setup lang="ts">
import {
  WEB_WORKSPACE_CLIENT_REQUIRED_REASON,
  WEB_WORKSPACE_DISABLED_REASON,
  WEB_WORKSPACE_ENABLED,
  currentWebWorkspaceUnavailableReason,
  defaultWorkspaceModeForAvailability,
  hasAvailableWorkspaceMode,
  isRunningInIsolatedClient,
  parseWorkspaceMode,
  workspaceNoAvailableModeReason,
  workspaceScopeForMode,
  type WorkspaceMode,
} from '../../lib/workspaceModes'
import WorkspaceTerminal from '../../components/dsh/WorkspaceTerminal.vue'
import TerminalDirectoryPicker from '../../components/dsh/TerminalDirectoryPicker.vue'
import WorkspaceFiles from '../../components/dsh/WorkspaceFiles.vue'
import { TERMINAL_THEMES, readTerminalTheme, saveTerminalTheme } from '../../lib/workspaceTerminalTheme'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '../../api/client'
import type { WorkspaceAgent, WorkspaceAgentDescriptor } from '../../api/types'
import {
  isWorkspaceAlive,
  normalizeWorkspaceAgent,
  normalizeWorkspaceScope,
  workspaceAgentLabel,
  workspaceAgentSupportsTerminal,
  workspaceEntryUrl,
  workspaceTitle,
} from '../../lib/workspaceAgents'
import { Button } from '../../components/ui/button'
import { LoadingState } from '../../components/ui/feedback'
import ErrorState from '../../components/ui/feedback/ErrorState.vue'

type Phase = 'choosing' | 'starting' | 'active' | 'error'

const route = useRoute()
const router = useRouter()
const phase = ref<Phase>('starting')
const terminalTheme = ref(readTerminalTheme())
watch(terminalTheme, saveTerminalTheme)
const activeProfile = ref<string | null>(null)
const errorMessage = ref('')
const iframeKey = ref(0)
const workingDirectory = ref('')
const keepAliveTimer: { id: number | null } = { id: null }

const requestedProfile = typeof route.query.profile === 'string' ? route.query.profile : ''
const explicitMode = parseWorkspaceMode(route.query.mode)
const isolatedClient = isRunningInIsolatedClient()
const agent = computed<WorkspaceAgent>(() => normalizeWorkspaceAgent(route.query.agent))
const mode = ref<WorkspaceMode>(explicitMode ?? 'web')
const noAvailableMode = ref(false)
const scope = ref(normalizeWorkspaceScope(route.query.scope))
const personalAgent = ref<WorkspaceAgent | null>(null)
const effectiveAgent = computed(() => scope.value === 'personal' ? personalAgent.value || agent.value : agent.value)
const agentLabel = computed(() => workspaceAgentLabel(agent.value))
const title = computed(() => workspaceTitle(agent.value, scope.value))
const webRequiresIsolatedClient = computed(() => mode.value === 'web' && !isolatedClient)
// scope 与 agent 决定 iframe 指向的代理前缀：个人与共享是两个独立的工作台入口；
// 授权成功后改用后端返回的 workspace_url（权威值）。
const iframeSrc = ref(workspaceEntryUrl(agent.value, scope.value))

onMounted(async () => {
  if (route.query.mode === 'browser') {
    errorMessage.value = '远程浏览器已下线。请选择个人网页终端，或复制直达链接到专用隔离客户端。'
    noAvailableMode.value = true
    phase.value = 'error'
    return
  }
  if (!explicitMode) {
    await resolveDefaultMode()
    if (noAvailableMode.value) return
  } else if (agent.value === 'dshbot' && mode.value === 'terminal') {
    await loadWorkspaceDescriptor()
  }
  convergeScopeForMode(mode.value)
  if (mode.value === 'terminal' && !workspaceAgentSupportsTerminal(effectiveAgent.value)) {
    noAvailableMode.value = true
    errorMessage.value = `${workspaceAgentLabel(agent.value)} 暂不支持网页终端，请返回入口使用隔离客户端。`
    phase.value = 'error'
  } else if (mode.value === 'terminal') phase.value = 'choosing'
  else void enterWorkspace()
})
onUnmounted(stopKeepAlive)

/** 网页终端仅支持个人范围：进入终端模式时收敛有效 scope 并同步 URL 查询串。 */
function convergeScopeForMode(nextMode: WorkspaceMode) {
  if (nextMode !== 'terminal') return
  const converged = workspaceScopeForMode(scope.value, nextMode)
  if (converged === scope.value) return
  scope.value = converged
  if (route.query.scope !== converged) {
    void router.replace({
      path: route.path,
      query: { ...route.query, scope: converged },
    })
  }
}

async function resolveDefaultMode() {
  const descriptor = await loadWorkspaceDescriptor()
  const webReason = currentWebWorkspaceUnavailableReason()
  const availability = {
    webAvailable: !webReason,
    terminalSupported: effectiveAgent.value !== agent.value
      ? workspaceAgentSupportsTerminal(effectiveAgent.value)
      : descriptor?.supports_terminal ?? workspaceAgentSupportsTerminal(agent.value),
  }
  mode.value = defaultWorkspaceModeForAvailability(availability, isolatedClient, scope.value)
  if (!hasAvailableWorkspaceMode(availability, scope.value)) {
    noAvailableMode.value = true
    errorMessage.value = workspaceNoAvailableModeReason(effectiveAgent.value, scope.value, webReason || 'Web 工作台不可用。')
    phase.value = 'error'
  }
}

async function loadWorkspaceDescriptor(): Promise<WorkspaceAgentDescriptor | null> {
  try {
    const list = await api.listWorkspaceAgents()
    const descriptor = list.find(item => item.agent === agent.value) || null
    personalAgent.value = descriptor?.personal_agent ?? null
    return descriptor
  } catch {
    return null
  }
}


function backToWorkspace() {
  stopKeepAlive()
  void router.push({
    name: 'workspace',
    query: {
      agent: agent.value,
      scope: scope.value,
      profile: requestedProfile,
      ...(mode.value === 'web' && route.query.mode !== 'browser' ? { mode: 'web' } : {}),
    },
  })
}

function chooseDirectory() {
  stopKeepAlive()
  phase.value = 'choosing'
  errorMessage.value = ''
}

async function enterWorkspace(directory?: string) {
  if (directory) workingDirectory.value = directory
  if (mode.value === 'terminal' && !workingDirectory.value) { chooseDirectory(); return }
  phase.value = 'starting'
  errorMessage.value = ''
  stopKeepAlive()
  try {
    if (mode.value === 'web' && !WEB_WORKSPACE_ENABLED) throw new Error(WEB_WORKSPACE_DISABLED_REASON)
    if (mode.value === 'web' && !isolatedClient) {
      throw new Error(`${WEB_WORKSPACE_CLIENT_REQUIRED_REASON}请返回工作台入口复制直达链接。`)
    }
    const webUnavailableReason = mode.value === 'web' ? currentWebWorkspaceUnavailableReason() : null
    if (webUnavailableReason) throw new Error(`${webUnavailableReason}请返回入口选择网页终端。`)
    if (mode.value === 'terminal' && !workspaceAgentSupportsTerminal(effectiveAgent.value)) {
      throw new Error(`${workspaceAgentLabel(agent.value)} 暂不支持网页终端，请返回入口使用隔离客户端。`)
    }
    if (mode.value === 'terminal' && scope.value !== 'personal') throw new Error('网页终端目前仅支持个人范围。')
    const result = mode.value === 'terminal'
      ? await api.startTerminal(effectiveAgent.value, workingDirectory.value, requestedProfile || null)
      : await api.authorizeDshWorkspace(requestedProfile || null, scope.value, agent.value, mode.value)
    if (mode.value === 'terminal') workingDirectory.value = result.working_directory || workingDirectory.value
    activeProfile.value = result.profile_key
    iframeSrc.value = result.workspace_url || workspaceEntryUrl(agent.value, scope.value)
    const session = route.query.session
    if (mode.value === 'web' && scope.value === 'personal' && typeof session === 'string'
        && /^[A-Za-z0-9_-]{1,128}$/.test(session)) {
      if (iframeSrc.value === '/agent-workspace/') iframeSrc.value += `#agent-bridge-open=${session}`
      if (iframeSrc.value === '/agent-workspace-pi/') iframeSrc.value += `?session=${session}`
    }
    phase.value = 'active'
    iframeKey.value += 1
    startKeepAlive()
  } catch (e: any) {
    errorMessage.value = e.message || '进入工作台失败'
    phase.value = 'error'
  }
}

function reloadWorkspace() {
  iframeKey.value += 1
}

function closeTab() {
  stopKeepAlive()
  window.close()
}

function startKeepAlive() {
  stopKeepAlive()
  // 定期查询自身 runtime：既能展示空闲状态，也能发现进程异常退出
  keepAliveTimer.id = window.setInterval(async () => {
    try {
      const status = await api.getDshRuntimeStatus(scope.value, agent.value, mode.value)
      if (!isWorkspaceAlive(status.status)) {
        stopKeepAlive()
        errorMessage.value = `${title.value}进程已停止或异常退出，请重新进入。`
        phase.value = 'error'
      }
    } catch {
      /* 状态查询失败不打断工作台 */
    }
  }, 60000)
}

function stopKeepAlive() {
  if (keepAliveTimer.id !== null) {
    window.clearInterval(keepAliveTimer.id)
    keepAliveTimer.id = null
  }
}
</script>

<template>
  <!-- 伪全屏工作台：只在独立标签页打开，浏览器地址保持 Agent Bridge 域名 -->
  <div class="fixed inset-0 z-[60] flex flex-col bg-background">
    <div class="flex h-11 shrink-0 items-center justify-between border-b border-border bg-card px-4" data-workspace-live-header>
      <div class="flex items-center gap-3">
        <span class="text-sm font-medium" data-workspace-live-title>{{ title }}</span>
        <span v-if="activeProfile" class="rounded-full bg-primary/10 px-2 py-px text-xs text-primary" data-workspace-live-profile>
          能力平面：{{ activeProfile }}
        </span>
        <span v-else-if="phase === 'active'" class="rounded-full bg-muted px-2 py-px text-xs text-muted-foreground" data-workspace-live-profile>
          未注入能力平面
        </span>
      </div>
      <div class="flex items-center gap-2">
        <Button v-if="phase === 'active' && mode === 'web'" variant="outline" size="sm" @click="reloadWorkspace()">刷新</Button>
        <label v-if="mode === 'terminal' && phase === 'active'" class="flex items-center gap-2 text-xs text-muted-foreground">
          <span>配色</span>
          <select v-model="terminalTheme" aria-label="终端配色" class="h-8 rounded-md border border-input bg-background px-2 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
            <option v-for="item in TERMINAL_THEMES" :key="item.id" :value="item.id">{{ item.label }}</option>
          </select>
        </label>
        <Button v-if="mode === 'terminal' && phase === 'active'" variant="outline" size="sm" @click="chooseDirectory()">重新进入</Button>
        <Button variant="outline" size="sm" @click="closeTab()">关闭工作台</Button>
      </div>
    </div>

    <TerminalDirectoryPicker v-if="phase === 'choosing'" :agent="agent" :initial-directory="workingDirectory || undefined" @start="enterWorkspace" @cancel="enterWorkspace()" />

    <div v-else-if="phase === 'starting'" class="flex flex-1 flex-col items-center justify-center gap-3">
      <LoadingState :label="`正在启动 ${title}，首次启动可能需要约一分钟...`" />
    </div>

    <div v-else-if="phase === 'active' && mode === 'terminal'" :key="iframeKey" class="flex min-h-0 flex-1 overflow-hidden">
      <WorkspaceFiles :agent="agent" />
      <WorkspaceTerminal :agent="agent" :theme-id="terminalTheme" @ended="stopKeepAlive" />
    </div>
    <iframe
      v-else-if="phase === 'active'"
      :key="iframeKey"
      :src="iframeSrc"
      class="h-full w-full flex-1 border-0 bg-background"
      :title="title"
      allow="clipboard-read; clipboard-write"
    />

    <div v-else class="flex flex-1 flex-col items-center justify-center gap-3 p-6">
      <ErrorState :title="`无法进入${title}`" :description="errorMessage || '请稍后重试。'" compact>
        <div class="flex gap-2">
          <Button v-if="noAvailableMode || webRequiresIsolatedClient" variant="outline" size="sm" @click="backToWorkspace()">返回工作台入口</Button>
          <template v-else>
            <Button v-if="mode === 'terminal'" variant="outline" size="sm" @click="chooseDirectory()">重新选择目录</Button>
            <Button size="sm" @click="enterWorkspace()">重试</Button>
          </template>
        </div>
      </ErrorState>
    </div>
  </div>
</template>
