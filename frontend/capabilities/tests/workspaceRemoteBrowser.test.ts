import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import test from 'node:test'

import { normalizeWorkspaceMode } from '../src/lib/workspaceBrowser.ts'
import { workspaceLiveQuery } from '../src/lib/workspaceQuickEntry.ts'

const root = resolve(import.meta.dirname, '..')

function readSrc(rel: string): string {
  return readFileSync(resolve(root, rel), 'utf-8')
}

test('远程浏览器是独立的工作台界面模式并从路由参数恢复', () => {
  assert.equal(normalizeWorkspaceMode('browser'), 'browser')
  assert.equal(normalizeWorkspaceMode('terminal'), 'terminal')
  assert.equal(normalizeWorkspaceMode('web'), 'web')
  // 缺省或未知值默认远程浏览器（非安全上下文时回退网页终端）。
  assert.equal(normalizeWorkspaceMode('unknown'), 'browser')
  assert.deepEqual(workspaceLiveQuery({
    agent: 'dshbot',
    scope: 'shared',
    profileKey: 'safe',
    mode: 'browser',
  }), {
    agent: 'dshbot',
    mode: 'browser',
    scope: 'shared',
    profile: 'safe',
  })
})

test('进入页提供远程浏览器按钮并在不可用时禁用说明', () => {
  const view = readSrc('src/views/workspace/WorkspaceView.vue')
  assert.match(view, /远程浏览器/)
  assert.match(view, /browser_available/)
  assert.match(view, /browserUnavailableReason/)
  assert.match(view, /supports_browser/)
  assert.match(view, /mode\.value !== 'terminal'/)
  // 浏览器模式请求 Web 工作台运行状态，而不是把 browser 传给运行接口
  assert.match(view, /requestedMode === 'browser' \? 'web' : requestedMode/)
})

test('直达页在浏览器模式启动会话后跳转 Selkies 页面', () => {
  const live = readSrc('src/views/workspace/WorkspaceLiveView.vue')
  const client = readSrc('src/api/client.ts')
  const types = readSrc('src/api/types.ts')
  assert.match(live, /startBrowserSession\(/)
  assert.match(live, /location\.replace\(/)
  assert.match(client, /startBrowserSession:[\s\S]*?\/agent-workspace\/browser\/session/)
  assert.match(types, /supports_browser\?: boolean/)
  assert.match(types, /browser_unavailable_reason\?: string/)
  assert.match(types, /interface WorkspaceBrowserSession/)
  assert.match(types, /interface WorkspaceBrowserStatus/)
  assert.match(types, /interface WorkspaceBrowserGpuStatus/)
})

test('系统管理页提供远程浏览器容器配置项', () => {
  const config = readSrc('src/views/settings/workspace/WorkspaceBrowserPanel.vue')
  for (const pattern of [
    /browser_enabled/,
    /browser_image/,
    /browser_idle_timeout_minutes/,
    /browser_max_containers/,
    /browser_memory_mb/,
    /browser_cpus/,
    /browser_internal_base_url/,
    /browser_gpu_mode/,
    /browser_gpu_device/,
    /browser_gpu_method/,
    /normalizeBrowserGpuDevice/,
    /browserGpuPlanText/,
    /browserGpuRuntimeText/,
    /getBrowserStatus/,
    /compute,video,utility/,
    /当前账号/,
    /远程浏览器/,
    /browser_remote_ssh_target/,
    /browser_remote_ssh_port/,
    /browser_remote_ssh_key_path/,
    /browser_remote_proxy_host/,
    /0\.0\.0\.0/,
    /防火墙/,
    /browser_remote_data_root/,
    /browser_remote_home_root/,
    /browser_remote_port_pool/,
    /browser_remote_cpus/,
    /browser_remote_memory_mb/,
    /browser_remote_internal_base_url/,
    /getBrowserRemoteStatus/,
    /阶段 A 仅 CPU/,
    /本地运行时/,
    /远程运行时/,
  ]) {
    assert.match(config, pattern)
  }
})

test('非安全上下文下 /workspace 禁用远程浏览器模式，直达页在启动前拒绝', () => {
  const view = readSrc('src/views/workspace/WorkspaceView.vue')
  const live = readSrc('src/views/workspace/WorkspaceLiveView.vue')
  const browser = readSrc('src/lib/workspaceBrowser.ts')
  assert.match(browser, /currentRemoteBrowserUnavailableReason/)
  assert.match(browser, /isSecureContext/)
  assert.match(view, /currentRemoteBrowserUnavailableReason/)
  assert.match(view, /browserSecurityReason\.value/)
  assert.match(view, /disabled: !browserAvailable\.value/)
  assert.match(view, /workspace-browser-unavailable/)
  assert.match(live, /mode\.value === 'browser'[\s\S]*?currentRemoteBrowserUnavailableReason\(\)/)
  const securityCheck = live.indexOf('currentRemoteBrowserUnavailableReason()', live.indexOf("mode.value === 'browser'"))
  const startCall = live.indexOf('startBrowserSession(')
  assert.ok(securityCheck >= 0 && startCall > securityCheck)
  // Orca 远程浏览器入口与代理前缀
  assert.match(readSrc('src/lib/workspaceAgents.ts'), /orca: \{ personal: '\/agent-workspace-orca\/', shared: '\/agent-workspace-orca-shared\/'/)
})

test('远程浏览器用户分辨率设置：分段齿轮按钮、四个选项与服务端偏好 API', () => {
  const view = readSrc('src/views/workspace/WorkspaceView.vue')
  const control = readSrc('src/components/dsh/WorkspaceBrowserModeControl.vue')
  const client = readSrc('src/api/client.ts')
  assert.match(view, /WorkspaceBrowserModeControl/)
  assert.match(control, /aria-label="远程浏览器设置"/)
  assert.match(control, /Settings/)
  assert.match(control, /BROWSER_RESOLUTION_OPTIONS/)
  assert.match(control, /BROWSER_RUNTIME_LOCATION_OPTIONS/)
  assert.match(control, /下次启动/)
  assert.match(control, /重建/)
  assert.match(control, /不迁移容器数据/)
  assert.match(control, /api\.getBrowserPreferences/)
  assert.match(control, /api\.saveBrowserPreferences/)
  assert.match(control, /remote_configured/)
  assert.match(control, /remote_unavailable_reason/)
  assert.match(control, /运行位置/)
  assert.match(client, /\/agent-workspace\/browser\/preferences/)
  assert.match(client, /\/agent-workspace\/browser\/remote-status/)
})

test('管理员远程浏览器资源：内存按 GB 小数、CPU 整数', () => {
  const panel = readSrc('src/views/settings/workspace/WorkspaceBrowserPanel.vue')
  assert.match(panel, /单容器内存上限（GB）/)
  assert.match(panel, /browserMemoryGb/)
  assert.match(panel, /browserMemoryMbFromGb/)
  assert.match(panel, /单容器 CPU 上限（整数）/)
  assert.match(panel, /step="1"/)
  assert.match(panel, /browserCpusError/)
  assert.match(panel, /browserMemoryError/)
})
