<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import { api } from '@/api/client'
import type { WorkspaceBrowserRemoteStatus, WorkspaceBrowserStatus } from '@/api/types'
import {
  browserGpuDevicePlaceholder,
  browserGpuPlanText,
  browserGpuRuntimeText,
  normalizeBrowserGpuDevice,
} from '@/lib/workspaceGpu'
import {
  browserCpusError,
  browserMemoryError,
  browserMemoryGb,
  browserMemoryMbFromGb,
  browserPortPoolError,
  browserSshPortError,
} from '@/lib/workspaceBrowserResources'
import { useWorkspaceRuntimeContext } from './workspaceRuntimeContext'

const ctx = useWorkspaceRuntimeContext()
const browserStatus = ref<WorkspaceBrowserStatus | null>(null)
const browserStatusLoading = ref(false)
const browserStatusError = ref('')
const remoteStatus = ref<WorkspaceBrowserRemoteStatus | null>(null)
const remoteStatusLoading = ref(false)
const remoteStatusError = ref('')

const gpuDevicePlaceholder = computed(() =>
  browserGpuDevicePlaceholder(ctx.state.form.browser_gpu_mode),
)
const gpuMethodDisabled = computed(
  () => ctx.state.form.browser_gpu_mode === 'off' || ctx.state.form.browser_gpu_mode === 'vaapi',
)
const gpuDeviceDisabled = computed(() => ctx.state.form.browser_gpu_mode === 'off')
const memoryError = computed(() => browserMemoryError(ctx.state.form.browser_memory_mb))
const cpusError = computed(() => browserCpusError(ctx.state.form.browser_cpus))
const memoryGb = computed<number>({
  get: () => browserMemoryGb(ctx.state.form.browser_memory_mb),
  set: value => {
    const numeric = typeof value === 'number' ? value : Number(value)
    ctx.state.form.browser_memory_mb = Number.isFinite(numeric)
      ? browserMemoryMbFromGb(numeric)
      : 0
  },
})
const remoteMemoryError = computed(() => browserMemoryError(ctx.state.form.browser_remote_memory_mb))
const remoteCpusError = computed(() => browserCpusError(ctx.state.form.browser_remote_cpus))
const remotePortError = computed(() => browserSshPortError(ctx.state.form.browser_remote_ssh_port))
const remotePoolError = computed(() => browserPortPoolError(ctx.state.form.browser_remote_port_pool))
const remoteMemoryGb = computed<number>({
  get: () => browserMemoryGb(ctx.state.form.browser_remote_memory_mb),
  set: value => {
    const numeric = typeof value === 'number' ? value : Number(value)
    ctx.state.form.browser_remote_memory_mb = Number.isFinite(numeric)
      ? browserMemoryMbFromGb(numeric)
      : 0
  },
})
const remoteKeyPathSet = computed(() => Boolean(ctx.state.runtimeConfig?.browser_remote_ssh_key_path_set))
const remoteStatusText = computed(() => {
  if (!remoteStatus.value) return ''
  if (!remoteStatus.value.configured) return remoteStatus.value.reason || '远程容器运行时尚未配置'
  if (!remoteStatus.value.available) return remoteStatus.value.reason || '远程容器运行时不可用'
  return '远程容器运行时可用'
})

// 切换 GPU 模式时丢弃不兼容的旧设备值（例如 NVIDIA 设备切到 VAAPI/auto/off）。
watch(
  () => ctx.state.form.browser_gpu_mode,
  mode => {
    const normalized = normalizeBrowserGpuDevice(mode, ctx.state.form.browser_gpu_device)
    if (normalized !== ctx.state.form.browser_gpu_device) {
      ctx.state.form.browser_gpu_device = normalized
    }
  },
)

async function refreshBrowserStatus() {
  browserStatusLoading.value = true
  browserStatusError.value = ''
  try {
    browserStatus.value = await api.getBrowserStatus()
  } catch (error: any) {
    browserStatusError.value = error?.message || '无法获取远程浏览器运行状态'
  } finally {
    browserStatusLoading.value = false
  }
}

async function refreshRemoteStatus() {
  remoteStatusLoading.value = true
  remoteStatusError.value = ''
  try {
    remoteStatus.value = await api.getBrowserRemoteStatus()
  } catch (error: any) {
    remoteStatusError.value = error?.message || '无法获取远程容器运行时状态'
  } finally {
    remoteStatusLoading.value = false
  }
}

watch(
  () => ctx.state.runtimeConfig,
  config => {
    if (config) {
      void refreshBrowserStatus()
      void refreshRemoteStatus()
    }
  },
  { immediate: true },
)
</script>

<template>
  <div class="space-y-5">
    <LoadingState v-if="ctx.state.runtimeLoading" compact label="加载工作台运行配置…" />
    <div
      v-else-if="ctx.state.runtimeLoadError"
      role="alert"
      class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
    >
      <span>{{ ctx.state.runtimeLoadError }}</span>
      <Button variant="outline" size="sm" @click="ctx.loadRuntimeConfig()">重试</Button>
    </div>
    <SettingsCard
      v-else-if="ctx.state.runtimeConfig"
      anchor="remote-browser"
      title="远程浏览器"
      description="每业务用户按需启动一个 LinuxServer Chromium 容器，经 /agent-browser/ 代理 Selkies 流并自动登录打开工作台页面。默认在本机 Docker / Podman 运行；管理员配置完整后，用户可在远程浏览器设置面板里选择在远端主机运行（SSH 全远端操作，阶段 A 仅 CPU 软件编码）。容器只发布 Selkies 端口到回环地址，不映射 Docker socket。"
    >
      <label class="flex items-center gap-2 text-sm">
        <input v-model="ctx.state.form.browser_enabled" type="checkbox" class="h-4 w-4">
        启用远程浏览器入口
      </label>

      <SettingsField
        label="容器镜像"
        for-id="workspace-browser-image"
        hint="固定 tag 或 digest；修改后需在部署机 docker pull 或 podman pull 对应镜像（远程运行时需在远端主机预拉取同一镜像）。"
      >
        <Input
          id="workspace-browser-image"
          v-model="ctx.state.form.browser_image"
          placeholder="lscr.io/linuxserver/chromium:version-4e17f678"
          class="font-mono text-xs"
        />
      </SettingsField>

      <div class="grid gap-3 sm:grid-cols-2">
        <label class="space-y-1 text-xs" for="workspace-browser-idle-timeout">
          <span class="text-sm text-foreground">空闲回收（分钟）</span>
          <Input
            id="workspace-browser-idle-timeout"
            v-model.number="ctx.state.form.browser_idle_timeout_minutes"
            type="number"
            min="1"
            max="1440"
            class="font-mono text-sm"
          />
        </label>
        <label class="space-y-1 text-xs" for="workspace-browser-max-containers">
          <span class="text-sm text-foreground">最大并发容器数</span>
          <Input
            id="workspace-browser-max-containers"
            v-model.number="ctx.state.form.browser_max_containers"
            type="number"
            min="1"
            max="50"
            class="font-mono text-sm"
          />
        </label>
      </div>

      <!-- 本地运行时 -->
      <div class="space-y-4 rounded-lg border border-border p-3.5">
        <div>
          <h3 class="text-sm font-medium text-foreground">本地运行时（默认）</h3>
          <p class="mt-0.5 text-xs text-muted-foreground">在部署机本机 Docker / Podman 上运行容器，默认所有用户走本地，行为与之前一致。</p>
        </div>

        <SettingsField
          label="本地容器内访问地址"
          for-id="workspace-browser-internal-base-url"
          hint="本地容器内 Chromium 访问 Agent Bridge 的基址。留空按服务监听主机推导（回环地址替换为 host.docker.internal）；Linux 宿主机需让该地址可到达服务端口；https 模式自动按服务器叶子证书 SPKI 放行本服务器证书。"
        >
          <Input
            id="workspace-browser-internal-base-url"
            v-model="ctx.state.form.browser_internal_base_url"
            placeholder="留空自动使用 http://host.docker.internal:<服务端口>"
            class="font-mono text-xs"
          />
        </SettingsField>

        <div class="grid gap-3 sm:grid-cols-2">
          <label class="space-y-1 text-xs" for="workspace-browser-memory-gb">
            <span class="text-sm text-foreground">本地单容器内存上限（GB）</span>
            <Input
              id="workspace-browser-memory-gb"
              v-model.number="memoryGb"
              type="number"
              min="0.25"
              max="64"
              step="0.25"
              :aria-invalid="Boolean(memoryError)"
              aria-describedby="workspace-browser-memory-hint"
              class="font-mono text-sm"
            />
            <span id="workspace-browser-memory-hint" class="block text-muted-foreground">按 GB 输入，允许小数（如 1.5、2、4.5）；1 GB = 1024 MB，范围 0.25–64 GB。</span>
            <span v-if="memoryError" role="alert" class="block text-destructive">{{ memoryError }}</span>
          </label>
          <label class="space-y-1 text-xs" for="workspace-browser-cpus">
            <span class="text-sm text-foreground">本地单容器 CPU 上限（整数）</span>
            <Input
              id="workspace-browser-cpus"
              v-model.number="ctx.state.form.browser_cpus"
              type="number"
              min="1"
              max="64"
              step="1"
              inputmode="numeric"
              :aria-invalid="Boolean(cpusError)"
              aria-describedby="workspace-browser-cpus-hint"
              class="font-mono text-sm"
            />
            <span id="workspace-browser-cpus-hint" class="block text-muted-foreground">只接受整数（1–64），不接受小数。</span>
            <span v-if="cpusError" role="alert" class="block text-destructive">{{ cpusError }}</span>
          </label>
        </div>

        <div class="grid gap-3 sm:grid-cols-2">
          <SettingsField
            label="GPU 硬件编码（仅本地）"
            for-id="workspace-browser-gpu-mode"
            hint="auto 仅在检测到 NVIDIA 设备与 nvidia-container-toolkit 运行时或 CDI 规格时启用 NVENC，设备只接受 NVIDIA 选择器；off 不使用设备；VAAPI 需显式选择（当前镜像 Mesa 25.0.7 在部分 AMD 核显有已知缺陷）。设备或运行时不可用、容器启动失败或启动后未就绪时自动回退 CPU 编码。"
          >
            <select
              id="workspace-browser-gpu-mode"
              v-model="ctx.state.form.browser_gpu_mode"
              class="h-9 w-full min-w-0 rounded-md border border-input bg-background px-3 text-sm"
            >
              <option value="auto">自动（NVIDIA NVENC，不可用时 CPU）</option>
              <option value="off">关闭（仅 CPU 编码）</option>
              <option value="nvidia">NVIDIA NVENC</option>
              <option value="vaapi">VAAPI（/dev/dri）</option>
            </select>
          </SettingsField>

          <SettingsField
            label="GPU 透传方式"
            for-id="workspace-browser-gpu-method"
            hint="仅 NVIDIA 模式生效：auto 在 Docker 优先 --gpus，Podman 使用 CDI；NVIDIA 能力为 compute,video,utility（保留 compute 以提供 NVENC 所需的 CUDA 驱动 libcuda.so，不申请 display/graphics/ngx），不会添加 --privileged 或挂载容器运行时 socket。"
          >
            <select
              id="workspace-browser-gpu-method"
              v-model="ctx.state.form.browser_gpu_method"
              :disabled="gpuMethodDisabled"
              class="h-9 w-full min-w-0 rounded-md border border-input bg-background px-3 text-sm disabled:opacity-60"
            >
              <option value="auto">自动（Docker --gpus / Podman CDI）</option>
              <option value="gpus">NVIDIA 运行时（--gpus）</option>
              <option value="cdi">CDI（--device nvidia.com/gpu=…）</option>
            </select>
          </SettingsField>
        </div>

        <SettingsField
          label="GPU 设备"
          for-id="workspace-browser-gpu-device"
          hint="auto/nvidia：留空表示 all，可填 0、0,1 或 all；vaapi：留空表示 /dev/dri，也可填 /dev/dri/renderD128 等 renderD* 渲染节点；off 需留空。切换模式会自动清空不兼容的设备值。"
        >
          <Input
            id="workspace-browser-gpu-device"
            v-model="ctx.state.form.browser_gpu_device"
            :disabled="gpuDeviceDisabled"
            :placeholder="gpuDevicePlaceholder"
            class="font-mono text-xs disabled:opacity-60 sm:max-w-md"
          />
        </SettingsField>

        <div class="rounded-md border border-border bg-muted/30 p-3 text-xs leading-relaxed">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-medium text-foreground">GPU 生效状态（当前账号）</span>
            <Button
              variant="outline"
              size="sm"
              :disabled="browserStatusLoading"
              @click="refreshBrowserStatus"
            >
              {{ browserStatusLoading ? '刷新中…' : '刷新状态' }}
            </Button>
          </div>
          <p v-if="browserStatusError" role="alert" class="text-destructive">{{ browserStatusError }}</p>
          <template v-else-if="browserStatus">
            <p class="text-muted-foreground">{{ browserGpuPlanText(browserStatus.gpu.plan) }}</p>
            <p class="text-muted-foreground">{{ browserGpuRuntimeText(browserStatus.gpu.runtime) }}</p>
          </template>
          <p v-else class="text-muted-foreground">加载 GPU 状态…</p>
        </div>

        <p class="text-xs leading-relaxed text-muted-foreground">
          GPU 模式只透传设备/NVIDIA 运行时并保留现有 CRF、帧率、分辨率与编码器菜单；Selkies 在 H.264 下自动使用硬件编码，切到 JPEG 仍走软件编码。同机运行大模型推理时建议优先使用核显 VAAPI 或第二块 GPU；同卡 NVENC 需按每会话约 0.5 GB 预留显存并关注并发会话上限与功耗/温度。
        </p>
      </div>

      <!-- 远程运行时 -->
      <div class="space-y-4 rounded-lg border border-border p-3.5">
        <div>
          <h3 class="text-sm font-medium text-foreground">远程运行时（SSH 仅管理操作，阶段 A 仅 CPU）</h3>
          <p class="mt-0.5 text-xs text-muted-foreground">
            容器与受管文件的创建、检查、停止和清理经 SSH 执行（root 免密、BatchMode、首次记录并校验 host key）；Selkies 视频流与 <code class="font-mono">/agent-browser/**</code> 代理不走 SSH 隧道，远端容器把端口发布到远端宿主机 <code class="font-mono">0.0.0.0:&lt;端口池端口&gt;:3000</code>，Agent Bridge 直接连接 <code class="font-mono">http://&lt;代理主机&gt;:&lt;端口&gt;</code>。填写 SSH 目标、私钥路径、远端 home 根路径与远端容器访问地址后，用户运行位置里的「远程」选项才可用；默认仍为本地。远端阶段 A 不传 GPU 参数、不探测远端 GPU，本地 GPU 设置不受影响。
          </p>
          <p class="mt-1 text-xs leading-relaxed text-muted-foreground">
            部署前提：远端主机允许 root 免密 SSH 登录并预装可用 Docker / Podman、已拉取上方镜像；远端 home 根路径（如 /mnt/nfs/home）是挂载给容器的共享目录，容器挂载源为「根路径/&lt;linux 用户名&gt;」，容器内仍挂到本机 identity.home；远端数据根目录保存 /config、策略、密钥与 wm-rc.xml；Agent Bridge 服务端口可从远端容器访问（填写下方远端内部访问地址，不回落 host.docker.internal）。<strong>防火墙必须限制远端端口池（默认 58900-58949）只允许 Agent Bridge 管理机访问</strong>；该端口仍受每容器随机 Selkies Basic Auth 与 origin 允许列表保护，不得暴露给公网。远端容器访问 Agent Bridge 服务端口也仅放行远端主机/容器网段。
          </p>
        </div>

        <div class="grid gap-3 sm:grid-cols-2">
          <SettingsField
            label="SSH 目标"
            for-id="workspace-browser-remote-ssh-target"
            hint="root@host；使用免密登录，不保存密码。"
          >
            <Input
              id="workspace-browser-remote-ssh-target"
              v-model="ctx.state.form.browser_remote_ssh_target"
              placeholder="root@192.168.1.10"
              class="font-mono text-xs"
            />
          </SettingsField>
          <label class="space-y-1 text-xs" for="workspace-browser-remote-ssh-port">
            <span class="text-sm text-foreground">SSH 端口</span>
            <Input
              id="workspace-browser-remote-ssh-port"
              v-model.number="ctx.state.form.browser_remote_ssh_port"
              type="number"
              min="1"
              max="65535"
              step="1"
              :aria-invalid="Boolean(remotePortError)"
              class="font-mono text-sm"
            />
            <span class="block text-muted-foreground">1–65535 的整数，默认 22。</span>
            <span v-if="remotePortError" role="alert" class="block text-destructive">{{ remotePortError }}</span>
          </label>
        </div>

        <SettingsField
          label="远端代理主机地址（可选）"
          for-id="workspace-browser-remote-proxy-host"
          hint="Agent Bridge 连接远端 Selkies 端口使用的主机名或 IP；留空沿用 SSH 目标中的主机。IPv6 使用 [addr] 写法（也可填裸 IPv6 自动规范化）。"
        >
          <Input
            id="workspace-browser-remote-proxy-host"
            v-model="ctx.state.form.browser_remote_proxy_host"
            placeholder="留空沿用 SSH 目标主机，例如 192.168.1.10"
            class="font-mono text-xs"
          />
        </SettingsField>

        <SettingsField
          label="SSH 私钥路径"
          for-id="workspace-browser-remote-ssh-key-path"
          hint="仅保存路径、只写不回显（API 响应只返回是否已设置），私钥文件应仅服务进程可读（0600）。留空保持不变；需要清除时勾选下方选项。"
        >
          <Input
            id="workspace-browser-remote-ssh-key-path"
            v-model="ctx.state.form.browser_remote_ssh_key_path"
            type="password"
            autocomplete="new-password"
            :placeholder="remoteKeyPathSet ? '已设置私钥路径（留空保持不变）' : '/root/.ssh/id_ed25519'"
            class="font-mono text-xs"
          />
          <label v-if="remoteKeyPathSet" class="mt-1.5 flex items-center gap-2 text-xs text-muted-foreground">
            <input
              v-model="ctx.state.form.clear_browser_remote_ssh_key_path"
              type="checkbox"
              class="h-3.5 w-3.5"
            >
            清除已保存的私钥路径
          </label>
        </SettingsField>

        <div class="grid gap-3 sm:grid-cols-2">
          <SettingsField
            label="远端数据根目录"
            for-id="workspace-browser-remote-data-root"
            hint="保存远端 /config、下载策略、Selkies 密钥与 wm-rc.xml；按用户隔离。"
          >
            <Input
              id="workspace-browser-remote-data-root"
              v-model="ctx.state.form.browser_remote_data_root"
              placeholder="/var/lib/agent-bridge/browser"
              class="font-mono text-xs"
            />
          </SettingsField>
          <SettingsField
            label="远端 home 根路径"
            for-id="workspace-browser-remote-home-root"
            hint="挂载源 = 根路径 + /linux 用户名（如 /mnt/nfs/home/linuxgroup），容器内仍挂到本机 identity.home 路径。"
          >
            <Input
              id="workspace-browser-remote-home-root"
              v-model="ctx.state.form.browser_remote_home_root"
              placeholder="/mnt/nfs/home"
              class="font-mono text-xs"
            />
          </SettingsField>
        </div>

        <div class="grid gap-3 sm:grid-cols-2">
          <SettingsField
            label="远端端口池"
            for-id="workspace-browser-remote-port-pool"
            hint="远端宿主机 Selkies 端口范围（start-end，最多 50 个，默认 58900-58949）；发布到 0.0.0.0，防火墙须仅允许 Agent Bridge 管理机访问该端口池。"
          >
            <Input
              id="workspace-browser-remote-port-pool"
              v-model="ctx.state.form.browser_remote_port_pool"
              placeholder="58900-58949"
              :aria-invalid="Boolean(remotePoolError)"
              class="font-mono text-xs"
            />
            <span v-if="remotePoolError" role="alert" class="mt-1 block text-xs text-destructive">{{ remotePoolError }}</span>
          </SettingsField>
          <SettingsField
            label="远端容器内部访问地址"
            for-id="workspace-browser-remote-internal-base-url"
            hint="远端容器内 Chromium 访问 Agent Bridge 的地址（http/https 完整地址，必填且从远端可达）；远程模式不会回落 host.docker.internal。"
          >
            <Input
              id="workspace-browser-remote-internal-base-url"
              v-model="ctx.state.form.browser_remote_internal_base_url"
              placeholder="http://<Agent Bridge 可达地址>:<端口>"
              class="font-mono text-xs"
            />
          </SettingsField>
        </div>

        <div class="grid gap-3 sm:grid-cols-2">
          <label class="space-y-1 text-xs" for="workspace-browser-remote-memory-gb">
            <span class="text-sm text-foreground">远端单容器内存上限（GB）</span>
            <Input
              id="workspace-browser-remote-memory-gb"
              v-model.number="remoteMemoryGb"
              type="number"
              min="0.25"
              max="64"
              step="0.25"
              :aria-invalid="Boolean(remoteMemoryError)"
              class="font-mono text-sm"
            />
            <span class="block text-muted-foreground">默认 8 GB；按 GB 输入并允许小数（如 4.5、8），保存为整数 MB。</span>
            <span v-if="remoteMemoryError" role="alert" class="block text-destructive">{{ remoteMemoryError }}</span>
          </label>
          <label class="space-y-1 text-xs" for="workspace-browser-remote-cpus">
            <span class="text-sm text-foreground">远端单容器 CPU 上限（整数）</span>
            <Input
              id="workspace-browser-remote-cpus"
              v-model.number="ctx.state.form.browser_remote_cpus"
              type="number"
              min="1"
              max="64"
              step="1"
              inputmode="numeric"
              :aria-invalid="Boolean(remoteCpusError)"
              class="font-mono text-sm"
            />
            <span class="block text-muted-foreground">默认 4；只接受 1–64 的整数，不接受小数。</span>
            <span v-if="remoteCpusError" role="alert" class="block text-destructive">{{ remoteCpusError }}</span>
          </label>
        </div>

        <div class="rounded-md border border-border bg-muted/30 p-3 text-xs leading-relaxed">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-medium text-foreground">远程运行时可用性 / 状态摘要</span>
            <Button
              variant="outline"
              size="sm"
              :disabled="remoteStatusLoading"
              @click="refreshRemoteStatus"
            >
              {{ remoteStatusLoading ? '刷新中…' : '刷新远程状态' }}
            </Button>
          </div>
          <p v-if="remoteStatusError" role="alert" class="text-destructive">{{ remoteStatusError }}</p>
          <template v-else-if="remoteStatus">
            <p :class="remoteStatus.available ? 'text-success' : 'text-warning-soft-fg'">{{ remoteStatusText }}</p>
            <p v-if="remoteStatus.runtime?.message" class="text-muted-foreground">{{ remoteStatus.runtime.message }}</p>
            <p v-if="remoteStatus.configured" class="text-muted-foreground">
              SSH {{ remoteStatus.ssh_target }}:{{ remoteStatus.ssh_port }} · 数据根 {{ remoteStatus.data_root }} · home 根 {{ remoteStatus.home_root }} · 端口池 {{ remoteStatus.port_pool }} · {{ remoteStatus.cpus }} CPU / {{ browserMemoryGb(remoteStatus.memory_mb ?? 0) }} GB · 内部地址 {{ remoteStatus.internal_base_url }}
            </p>
            <p v-if="remoteStatus.configured" class="text-muted-foreground">
              镜像 {{ remoteStatus.image }}：{{ remoteStatus.image_present ? '已在远端就绪' : '未在远端就绪（需在远端主机预拉取）' }}
            </p>
          </template>
          <p v-else class="text-muted-foreground">加载远程状态…</p>
        </div>
      </div>

      <p class="text-xs leading-relaxed text-muted-foreground">
        容器固定使用 <code class="font-mono">--shm-size=1gb</code>、pids 上限与 kiosk 加固（禁用终端/sudo/命令通道），不添加 <code class="font-mono">--privileged</code>、不挂载 Docker socket；每个容器挂载所属 Linux 用户 home 目录与独立 <code class="font-mono">/config</code> 卷。不修改 GPU 参数时本地容器保持 CPU 默认参数；保存后对之后新建或重建的容器生效。镜像、内存/CPU、内部地址、GPU 配置、运行位置或组映射变化后，下次进入会先回收重建（不迁移容器数据）。远程容器阶段 A 仅 CPU 软件编码，不传 GPU 参数也不探测远端 GPU，本地 GPU 配置保持独立生效。
      </p>
    </SettingsCard>
  </div>
</template>
