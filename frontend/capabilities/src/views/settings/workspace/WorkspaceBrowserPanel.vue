<script setup lang="ts">
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import { useWorkspaceRuntimeContext } from './workspaceRuntimeContext'

const ctx = useWorkspaceRuntimeContext()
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
      description="每业务用户按需启动一个 LinuxServer Chromium 容器，经 /agent-browser/ 代理 Selkies 流并自动登录打开工作台页面。需要部署机 Docker 可用并预拉取镜像；容器只发布 Selkies 端口到回环地址，不映射 Docker socket。"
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

      <SettingsField
        label="容器内访问地址"
        for-id="workspace-browser-internal-base-url"
        hint="容器内 Chromium 访问 Agent Bridge 的基址。留空按服务监听主机推导（回环地址替换为 host.docker.internal）；Linux 宿主机需让该地址可到达服务端口；https 模式自动按服务器叶子证书 SPKI 放行本服务器证书。"
      >
        <Input
          id="workspace-browser-internal-base-url"
          v-model="ctx.state.form.browser_internal_base_url"
          placeholder="留空自动使用 http://host.docker.internal:&lt;服务端口&gt;"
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
        <label class="space-y-1 text-xs" for="workspace-browser-memory-mb">
          <span class="text-sm text-foreground">单容器内存上限（MB）</span>
          <Input
            id="workspace-browser-memory-mb"
            v-model.number="ctx.state.form.browser_memory_mb"
            type="number"
            min="256"
            max="65536"
            class="font-mono text-sm"
          />
        </label>
        <label class="space-y-1 text-xs" for="workspace-browser-cpus">
          <span class="text-sm text-foreground">单容器 CPU 上限</span>
          <Input
            id="workspace-browser-cpus"
            v-model.number="ctx.state.form.browser_cpus"
            type="number"
            min="0.1"
            max="64"
            step="0.1"
            class="font-mono text-sm"
          />
        </label>
      </div>

      <div class="grid gap-3 sm:grid-cols-2">
        <SettingsField
          label="GPU 硬件编码"
          for-id="workspace-browser-gpu-mode"
          hint="auto 仅在检测到 NVIDIA 设备与 nvidia-container-toolkit 运行时或 CDI 规格时启用 NVENC；VAAPI 需显式选择（当前镜像 Mesa 25.0.7 在部分 AMD 核显有已知缺陷）。设备或运行时不可用、容器启动失败时自动回退 CPU 编码。"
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
          hint="仅 NVIDIA 模式生效：auto 在 Docker 优先 --gpus，Podman 使用 CDI；不会添加 --privileged 或挂载容器运行时 socket。"
        >
          <select
            id="workspace-browser-gpu-method"
            v-model="ctx.state.form.browser_gpu_method"
            class="h-9 w-full min-w-0 rounded-md border border-input bg-background px-3 text-sm"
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
        hint="留空表示全部设备（NVIDIA: all；VAAPI: /dev/dri）。NVIDIA 可填 0、0,1 或 all；VAAPI 可填 /dev/dri 或 /dev/dri/renderD128 等渲染节点路径。"
      >
        <Input
          id="workspace-browser-gpu-device"
          v-model="ctx.state.form.browser_gpu_device"
          placeholder="留空 = 全部设备"
          class="font-mono text-xs sm:max-w-md"
        />
      </SettingsField>

      <p class="text-xs leading-relaxed text-muted-foreground">
        GPU 模式只透传设备/NVIDIA 运行时并保留现有 CRF、帧率、分辨率与编码器菜单；Selkies 在 H.264 下自动使用硬件编码，切到 JPEG 仍走软件编码。同机运行大模型推理时建议优先使用核显 VAAPI 或第二块 GPU；同卡 NVENC 需按每会话约 0.5 GB 预留显存并关注并发会话上限与功耗/温度。
      </p>

      <p class="text-xs leading-relaxed text-muted-foreground">
        容器固定使用 <code class="font-mono">--shm-size=1gb</code>、pids 上限与 kiosk 加固（禁用终端/sudo/命令通道）；每个容器挂载所属 Linux 用户 home 目录与独立 <code class="font-mono">/config</code> 卷。镜像、内存/CPU、内部地址、GPU 配置或组映射变化后，下次进入会先回收重建。
      </p>
    </SettingsCard>
  </div>
</template>
