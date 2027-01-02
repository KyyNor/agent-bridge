<script setup lang="ts">
import { RouterLink } from 'vue-router'
import { formatLocalDatetime } from '@/lib/time'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState, EmptyState } from '@/components/ui/feedback'
import { Dialog, DialogClose, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import StatusBadge from '@/components/StatusBadge.vue'
import { useWorkspaceRuntimeContext } from './workspaceRuntimeContext'

const ctx = useWorkspaceRuntimeContext()
</script>

<template>
  <div class="space-y-5">
    <SettingsCard
      anchor="group-configs"
      title="组级配置"
      description="DeepSeek Harness、DSH Bots、Pi Agent、Orca 与 Kettu 共享组级 Linux 用户映射；默认模型与 API Key 按组配置。小组本身在「用户与权限」中创建。"
    >
      <template #actions>
        <Button as-child variant="outline" size="sm">
          <RouterLink to="/settings/users?tab=groups">管理小组</RouterLink>
        </Button>
        <Button
          size="sm"
          :disabled="ctx.availableGroupOptions.length === 0"
          @click="ctx.openCreateDialog()"
        >新增组配置</Button>
      </template>

      <p class="text-xs text-muted-foreground">
        默认模型必须来自全局可用模型列表；留空沿用全局默认；Linux 用户留空使用小组标识。
      </p>
      <div v-if="ctx.state.groupsError" role="alert" class="text-xs text-destructive">{{ ctx.state.groupsError }}</div>
      <div v-if="ctx.state.groupError" role="alert" class="rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg">
        {{ ctx.state.groupError }}
      </div>
      <div v-if="ctx.state.groupMessage" role="status" class="text-xs text-success">{{ ctx.state.groupMessage }}</div>

      <LoadingState v-if="ctx.state.groupLoading" compact label="加载组级配置…" />
      <template v-else>
        <div v-if="ctx.state.groupConfigs.length === 0" class="space-y-2">
          <EmptyState
            compact
            title="尚无组级工作台配置"
            description="配置后该组成员即可启动自己的工作台。小组需先在「用户与权限」中创建。"
          />
          <p v-if="ctx.availableGroupOptions.length === 0 && !ctx.state.groups.length" class="text-center text-xs text-muted-foreground">
            暂无可用小组，请先
            <RouterLink to="/settings/users?tab=groups" class="font-medium text-primary hover:underline">前往用户与权限创建小组</RouterLink>。
          </p>
        </div>
        <div v-else class="overflow-x-auto rounded-md border border-border">
          <table class="w-full min-w-[720px]">
            <thead>
              <tr class="border-b border-border bg-muted/30">
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">小组</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">Linux 用户</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">默认模型</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">API Key</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">更新时间</th>
                <th class="px-3 py-2 text-right text-xs font-medium text-muted-foreground">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="config in ctx.state.groupConfigs" :key="config.group_key" class="border-b border-border/60 last:border-b-0">
                <td class="px-3 py-2 font-mono text-sm">{{ config.group_key }}</td>
                <td class="px-3 py-2 font-mono text-xs">{{ config.linux_user }}</td>
                <td class="px-3 py-2 font-mono text-xs">{{ config.default_model || '沿用全局默认' }}</td>
                <td class="px-3 py-2">
                  <StatusBadge :status="config.api_key_set ? 'enabled' : 'disabled'" :label="config.api_key_set ? '已配置' : '未配置'" />
                </td>
                <td class="px-3 py-2 text-xs text-muted-foreground">{{ formatLocalDatetime(config.updated_at) }}</td>
                <td class="px-3 py-2 text-right">
                  <Button size="sm" variant="outline" @click="ctx.openEditDialog(config)">编辑</Button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </SettingsCard>

    <Dialog v-model:open="ctx.state.showGroupDialog">
      <DialogContent class="sm:max-w-[560px]">
        <DialogHeader>
          <DialogTitle>{{ ctx.state.editingGroupKey ? '编辑组级工作台配置' : '新增组级工作台配置' }}</DialogTitle>
        </DialogHeader>
        <div class="space-y-4">
          <div v-if="!ctx.state.editingGroupKey" class="grid gap-1.5 sm:grid-cols-[8rem_minmax(0,1fr)] sm:items-center sm:gap-3">
            <label for="workspace-group-key" class="text-sm">小组</label>
            <select
              id="workspace-group-key"
              v-model="ctx.state.groupForm.group_key"
              class="h-9 w-full min-w-0 rounded-md border border-input bg-background px-3 text-sm"
            >
              <option v-for="group in ctx.availableGroupOptions" :key="group.group_key" :value="group.group_key">
                {{ group.group_key }}（{{ group.name }}）
              </option>
            </select>
          </div>
          <div class="grid gap-1.5 sm:grid-cols-[8rem_minmax(0,1fr)] sm:items-center sm:gap-3">
            <label for="workspace-group-linux-user" class="text-sm">Linux 用户</label>
            <div class="flex flex-wrap items-center gap-2">
              <Input
                id="workspace-group-linux-user"
                v-model="ctx.state.groupForm.linux_user"
                :placeholder="ctx.state.groupForm.group_key"
                class="min-w-[10rem] flex-1 font-mono text-xs"
              />
              <span class="text-xs text-muted-foreground">留空使用小组标识；工作台进程以该用户身份运行</span>
            </div>
          </div>
          <div class="grid gap-1.5 sm:grid-cols-[8rem_minmax(0,1fr)] sm:items-center sm:gap-3">
            <label for="workspace-group-default-model" class="text-sm">默认模型</label>
            <div class="flex flex-wrap items-center gap-2">
              <select
                v-if="ctx.modelOptions.length"
                id="workspace-group-default-model"
                v-model="ctx.state.groupForm.default_model"
                class="h-9 min-w-[12rem] rounded-md border border-input bg-background px-3 font-mono text-xs"
              >
                <option value="">沿用全局默认</option>
                <option v-for="model in ctx.modelOptions" :key="model" :value="model">{{ model }}</option>
              </select>
              <Input
                v-else
                id="workspace-group-default-model"
                v-model="ctx.state.groupForm.default_model"
                placeholder="请先在运行配置中获取可用模型"
                class="font-mono text-xs"
              />
              <span v-if="!ctx.defaultModelValid" class="text-xs text-destructive">不在全局可用模型列表中</span>
            </div>
          </div>
          <div class="grid gap-1.5 sm:grid-cols-[8rem_minmax(0,1fr)] sm:items-center sm:gap-3">
            <label for="workspace-group-api-key" class="text-sm">API Key</label>
            <div class="flex flex-wrap items-center gap-2">
              <Input
                id="workspace-group-api-key"
                v-model="ctx.state.groupForm.api_key"
                type="password"
                placeholder="留空保持不变"
                class="min-w-[10rem] flex-1 font-mono text-xs"
                :disabled="ctx.state.groupForm.clear_api_key"
              />
              <label class="flex items-center gap-1.5 text-xs text-muted-foreground">
                <input v-model="ctx.state.groupForm.clear_api_key" type="checkbox" class="h-4 w-4">清除
              </label>
            </div>
          </div>
          <p v-if="ctx.state.groupDialogError" role="alert" class="text-xs text-destructive">{{ ctx.state.groupDialogError }}</p>
        </div>
        <DialogFooter>
          <DialogClose as-child>
            <Button variant="outline" size="sm">取消</Button>
          </DialogClose>
          <Button
            size="sm"
            :disabled="ctx.state.groupSaving || !ctx.defaultModelValid"
            @click="ctx.saveGroupConfig()"
          >
            {{ ctx.state.groupSaving ? '保存中...' : '保存' }}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </div>
</template>
