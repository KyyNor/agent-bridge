<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { api } from '@/api/client'
import type { AdminAccessStatus } from '@/api/types'
import { alert, confirm } from '@/composables/useConfirm'
import { useSettingsAnchorScroll } from '@/composables/useSettingsAnchorScroll'
import { useUnsavedChangesGuard } from '@/composables/useUnsavedChangesGuard'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState } from '@/components/ui/feedback'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import SettingsSaveBar from '@/components/settings/SettingsSaveBar.vue'
import StatusBadge from '@/components/StatusBadge.vue'

const adminAccessStatus = ref<AdminAccessStatus | null>(null)
const adminStatusLoading = ref(true)
const adminStatusError = ref('')
const adminPasswordForm = ref({ current_password: '', new_password: '', confirm_password: '' })
const adminPasswordSaving = ref(false)
const adminPasswordError = ref('')
const leavingAdminMode = ref(false)
const sessionError = ref('')

const adminPasswordDirty = computed(() => Boolean(
  adminPasswordForm.value.current_password
  || adminPasswordForm.value.new_password
  || adminPasswordForm.value.confirm_password,
))

useUnsavedChangesGuard(() => adminPasswordDirty.value, {
  message: '管理员密码表单还有未提交的内容，离开后已输入的内容会丢失。',
})
useSettingsAnchorScroll(() => !adminStatusLoading.value)

async function loadAdminAccessStatus() {
  adminStatusLoading.value = true
  adminStatusError.value = ''
  try {
    adminAccessStatus.value = await api.getAdminAccessStatus()
  } catch (error: any) {
    adminAccessStatus.value = null
    adminStatusError.value = error?.message || '无法加载管理员访问状态'
  } finally {
    adminStatusLoading.value = false
  }
}

async function changeAdminPassword() {
  adminPasswordError.value = ''
  const form = adminPasswordForm.value
  if (form.new_password.length < 8) {
    adminPasswordError.value = '新密码至少需要 8 个字符'
    return
  }
  if (form.new_password !== form.confirm_password) {
    adminPasswordError.value = '两次输入的新密码不一致'
    return
  }
  const accepted = await confirm({
    title: '修改管理员密码',
    description: '修改后所有已签发的管理员会话会立即失效，需要重新使用新密码进入管理员模式。',
    destructive: true,
    confirmText: '确认修改',
  })
  if (!accepted) return
  adminPasswordSaving.value = true
  try {
    await api.changeAdminPassword(form.current_password, form.new_password)
    adminPasswordForm.value = { current_password: '', new_password: '', confirm_password: '' }
    await alert({
      title: '管理员密码已更新',
      description: '旧的管理员会话已失效，请使用新密码重新进入管理员模式。',
    })
    window.location.reload()
  } catch (error: any) {
    adminPasswordError.value = error?.message || '修改管理员密码失败'
  } finally {
    adminPasswordSaving.value = false
  }
}

async function leaveAdminMode() {
  sessionError.value = ''
  const accepted = await confirm({
    title: '退出管理员模式',
    description: '退出后当前浏览器会恢复为你的业务用户身份与小组权限；已有管理员密码保持不变。',
    destructive: true,
    confirmText: '退出管理员模式',
  })
  if (!accepted) return
  leavingAdminMode.value = true
  try {
    await api.deleteAdminSession()
    window.location.reload()
  } catch (error: any) {
    sessionError.value = error?.message || '退出管理员模式失败'
  } finally {
    leavingAdminMode.value = false
  }
}

onMounted(loadAdminAccessStatus)
</script>

<template>
  <div class="space-y-5">
    <SettingsCard
      anchor="admin-password"
      title="管理员访问密码"
      description="用于从普通用户或裸访问切换到管理员模式。修改后会轮换会话密钥，所有已签发的管理员会话会立即失效。"
    >
      <template v-slot:badge>
        <StatusBadge
          v-if="adminAccessStatus"
          :status="adminAccessStatus.configured ? 'enabled' : 'disabled'"
          :label="adminAccessStatus.configured ? '已设置' : '未设置'"
        />
      </template>
      <template #actions>
        <Button variant="outline" size="sm" :disabled="adminStatusLoading" @click="loadAdminAccessStatus">刷新</Button>
      </template>

      <LoadingState v-if="adminStatusLoading" compact label="加载管理员状态…" />
      <div
        v-else-if="adminStatusError"
        role="alert"
        class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
      >
        <span>{{ adminStatusError }}</span>
        <Button variant="outline" size="sm" @click="loadAdminAccessStatus">重试</Button>
      </div>
      <div v-else-if="adminAccessStatus && !adminAccessStatus.configured" class="rounded-md border border-border bg-muted/20 px-3 py-3 text-sm text-muted-foreground">
        管理员密码尚未设置，请先使用左下角“切换管理员”入口完成首次设置。
      </div>
      <form v-else class="space-y-3" @submit.prevent="changeAdminPassword">
        <SettingsField label="当前管理员密码" for-id="admin-current-password">
          <Input
            id="admin-current-password"
            v-model="adminPasswordForm.current_password"
            type="password"
            autocomplete="current-password"
            placeholder="输入当前管理员密码"
          />
        </SettingsField>
        <SettingsField
          label="新密码"
          for-id="admin-new-password"
          hint="至少 8 个字符；修改成功后会轮换会话密钥，全部旧管理员 Cookie 立即失效。"
        >
          <Input
            id="admin-new-password"
            v-model="adminPasswordForm.new_password"
            type="password"
            autocomplete="new-password"
            placeholder="至少 8 个字符"
          />
        </SettingsField>
        <SettingsField label="确认新密码" for-id="admin-confirm-password">
          <Input
            id="admin-confirm-password"
            v-model="adminPasswordForm.confirm_password"
            type="password"
            autocomplete="new-password"
            placeholder="再次输入新密码"
          />
        </SettingsField>
        <p v-if="adminPasswordError" role="alert" class="text-xs text-destructive">{{ adminPasswordError }}</p>
      </form>

      <SettingsSaveBar
        :actions="[{
          key: 'admin-password',
          label: '修改管理员密码',
          dirty: adminPasswordDirty,
          saving: adminPasswordSaving,
          error: adminPasswordError,
          onSave: changeAdminPassword,
        }]"
        :dirty-count="adminPasswordDirty ? 1 : 0"
        hint="修改管理员密码会使全部旧管理员会话立即失效。"
      />
    </SettingsCard>

    <SettingsCard
      anchor="admin-session"
      title="管理员会话"
      tone="danger"
      description="当前浏览器的维护管理员模式状态。退出后恢复为你的业务用户身份与小组权限。"
    >
      <template v-slot:badge>
        <Badge variant="outline">危险操作</Badge>
      </template>
      <div v-if="adminStatusLoading" class="text-xs text-muted-foreground">加载中…</div>
      <div v-else-if="!adminAccessStatus" class="text-xs text-muted-foreground">无法获取管理员会话状态。</div>
      <div v-else class="flex flex-wrap items-center justify-between gap-3">
        <div class="space-y-1">
          <div class="flex flex-wrap items-center gap-2">
            <StatusBadge
              :status="adminAccessStatus.active ? 'success' : 'disabled'"
              :label="adminAccessStatus.active ? '管理员模式 · 有效' : '未进入管理员模式'"
            />
            <span class="text-xs text-muted-foreground">管理员会话有效期 12 小时</span>
          </div>
          <p class="max-w-2xl text-xs leading-relaxed text-muted-foreground">
            <template v-if="adminAccessStatus.active">
              当前浏览器已进入管理员模式。退出后恢复为你的业务用户身份与小组权限。
            </template>
            <template v-else-if="adminAccessStatus.configured">
              当前浏览器未处于管理员模式。如需维护全部数据，请使用左下角「切换管理员」入口输入管理员密码进入。
            </template>
            <template v-else>
              管理员密码尚未设置，请先使用左下角「切换管理员」入口完成首次设置。
            </template>
          </p>
        </div>
        <Button
          v-if="adminAccessStatus.active"
          variant="destructive"
          size="sm"
          :disabled="leavingAdminMode"
          @click="leaveAdminMode"
        >
          {{ leavingAdminMode ? '退出中…' : '退出管理员模式' }}
        </Button>
      </div>
      <p v-if="sessionError" role="alert" class="text-xs text-destructive">{{ sessionError }}</p>
    </SettingsCard>

    <SettingsCard
      anchor="server-info"
      title="服务与监听说明"
      description="监听地址、HTTPS/TLS、维护管理员、SSO 与日志配置来自部署环境的 config/server.toml。修改需在服务器编辑该文件并重启服务；本页面不提供 server.toml 写入。"
    >
      <template v-slot:badge>
        <Badge variant="outline">只读说明 · server.toml</Badge>
      </template>
      <div class="space-y-3 rounded-md border border-border bg-muted/20 p-3 text-xs leading-relaxed text-muted-foreground">
        <p>
          管理员只读摘要接口（脱敏展示 host / port / mode / TLS / admins / SSO / logging / default_backend）将在 Phase 2 提供。
          当前版本请按部署文档维护 <code class="font-mono">config/server.toml</code>；不要在浏览器或前端写入部署密钥。
        </p>
        <p>
          Coding Agent 的 <code class="font-mono">[agents]</code> 区块可在「模型与接入」页面维护，保存后立即刷新运行时。
        </p>
      </div>
      <template #actions>
        <Button as-child variant="outline" size="sm">
          <RouterLink to="/settings/models">前往模型与接入</RouterLink>
        </Button>
      </template>
    </SettingsCard>
  </div>
</template>
