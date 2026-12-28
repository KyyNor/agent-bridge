<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import { api } from '@/api/client'
import type { WorkspaceBrowserStatus } from '@/api/types'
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
} from '@/lib/workspaceBrowserResources'
import { useWorkspaceRuntimeContext } from './workspaceRuntimeContext'

const ctx = useWorkspaceRuntimeContext()
const browserStatus = ref<WorkspaceBrowserStatus | null>(null)
const browserStatusLoading = ref(false)
const browserStatusError = ref('')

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

watch(
  () => ctx.state.runtimeConfig,
  config => {
    if (config) {
      void refreshBrowserStatus()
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
      description="每业务用户按需启动一个 LinuxServer Chromium 容器，经 /agent-browser/ 代理 Selkies 流并自动登录打开工作台页面。使用本机 Docker / Podman 运行。容器只发布 Selkies 端口到回环地址，不映射 Docker socket。"
    >
      <label class="flex items-center gap-2 text-sm">
        <input v-model="ctx.state.form.browser_enabled" type="checkbox" class="h-4 w-4">
        启用远程浏览器入口
      </label>

      <SettingsField
        label="容器镜像"
        for-id="workspace-browser-image"
        hint="固定 tag 或 digest；修改后需在部署机 docker pull 或 podman pull 对应镜像。"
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

      <div class="space-y-4 rounded-lg border border-border p-3.5">
        <h3 class="text-sm font-medium text-foreground">容器运行配置</h3>

        <SettingsField
          label="容器内访问地址"
          for-id="workspace-browser-internal-base-url"
          hint="容器内 Chromium 访问 Agent Bridge 的基址。留空按服务监听主机推导（回环地址替换为 host.docker.internal）；Linux 宿主机需让该地址可到达服务端口；https 模式自动按服务器叶子证书 SPKI 放行本服务器证书。"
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
            <span class="text-sm text-foreground">单容器内存上限（GB）</span>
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
            <span class="text-sm text-foreground">单容器 CPU 上限（整数）</span>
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
            label="GPU 硬件编码"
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

      <p class="text-xs leading-relaxed text-muted-foreground">
        容器固定使用 <code class="font-mono">--shm-size=1gb</code>、pids 上限与 kiosk 加固（禁用终端/sudo/命令通道），不添加 <code class="font-mono">--privileged</code>、不挂载 Docker socket；每个容器挂载所属 Linux 用户 home 目录与独立 <code class="font-mono">/config</code> 卷。不修改 GPU 参数时容器沿用自动探测与 CPU 回退策略；保存后对之后新建或重建的容器生效。镜像、内存/CPU、内部地址、GPU 配置或组映射变化后，下次进入会先回收重建（不迁移容器数据）。
      </p>
    </SettingsCard>
  </div>
</template>
