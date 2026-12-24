import assert from 'node:assert/strict'
import test from 'node:test'
import {
  browserGpuDevicePlaceholder,
  browserGpuPlanText,
  browserGpuRuntimeText,
  gpuDeviceCompatible,
  normalizeBrowserGpuDevice,
} from '../src/lib/workspaceGpu.ts'
import { workspaceRuntimeFormFromConfig } from '../src/lib/workspaceModelConfig.ts'

test('GPU 模式切换清空不兼容设备并保留兼容选择器', () => {
  assert.equal(normalizeBrowserGpuDevice('nvidia', '0,1'), '0,1')
  assert.equal(normalizeBrowserGpuDevice('auto', '0,1'), '0,1')
  assert.equal(normalizeBrowserGpuDevice('vaapi', '0,1'), '')
  assert.equal(normalizeBrowserGpuDevice('nvidia', '/dev/dri/renderD128'), '')
  assert.equal(normalizeBrowserGpuDevice('auto', '/dev/dri/renderD128'), '')
  assert.equal(normalizeBrowserGpuDevice('off', '0'), '')
  assert.equal(normalizeBrowserGpuDevice('vaapi', '/dev/dri/renderD128'), '/dev/dri/renderD128')
  assert.equal(normalizeBrowserGpuDevice('vaapi', '/dev/dri'), '/dev/dri')
  assert.equal(normalizeBrowserGpuDevice('vaapi', '/dev/dri/card0'), '')
  assert.equal(normalizeBrowserGpuDevice('auto', ' 0 '), '0')
  assert.equal(gpuDeviceCompatible('off', ''), true)
  assert.equal(gpuDeviceCompatible('off', '0'), false)
})

test('GPU 设备占位符与状态文案区分计划与运行态回退', () => {
  assert.match(browserGpuDevicePlaceholder('off'), /无需设备/)
  assert.match(browserGpuDevicePlaceholder('vaapi'), /renderD/)
  assert.match(browserGpuDevicePlaceholder('auto'), /0,1/)

  const plan = browserGpuPlanText({
    mode: 'nvidia',
    method: 'auto',
    device: '0',
    effective: 'nvidia',
    effective_method: 'gpus',
    effective_device: '0',
    hardware: true,
    reason: '',
  })
  assert.match(plan, /NVIDIA NVENC/)
  assert.match(plan, /--gpus/)
  assert.match(plan, /设备 0/)

  const cpuPlan = browserGpuPlanText({
    mode: 'auto',
    method: 'auto',
    device: '',
    effective: 'cpu',
    effective_method: '',
    effective_device: '',
    hardware: false,
    reason: '未检测到 NVIDIA 设备',
  })
  assert.match(cpuPlan, /CPU 编码/)
  assert.match(cpuPlan, /未检测到 NVIDIA 设备/)

  assert.equal(browserGpuRuntimeText(null), '当前账号最新运行实例：暂无记录')
  const runtime = browserGpuRuntimeText({
    effective: 'cpu',
    effective_method: '',
    effective_device: '',
    fallback: true,
    reason: 'GPU 容器启动后未就绪',
  })
  assert.match(runtime, /当前账号最新运行实例/)
  assert.match(runtime, /CPU 编码/)
  assert.match(runtime, /已回退 CPU/)
  assert.match(runtime, /未就绪/)
})

test('运行配置回显规范化不兼容的历史 GPU 设备', () => {
  const legacy = workspaceRuntimeFormFromConfig({
    browser_gpu_mode: 'auto',
    browser_gpu_device: '/dev/dri/renderD128',
  } as any)
  assert.equal(legacy.browser_gpu_mode, 'auto')
  assert.equal(legacy.browser_gpu_device, '')

  const kept = workspaceRuntimeFormFromConfig({
    browser_gpu_mode: 'vaapi',
    browser_gpu_device: '/dev/dri/renderD128',
  } as any)
  assert.equal(kept.browser_gpu_mode, 'vaapi')
  assert.equal(kept.browser_gpu_device, '/dev/dri/renderD128')
})
