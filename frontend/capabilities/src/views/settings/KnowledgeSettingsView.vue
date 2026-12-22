<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { api } from '@/api/client'
import type { BackendInfo, CodeRepoCategory } from '@/api/types'
import { KNOWLEDGE_SYNC_FIELDS } from '@/lib/syncConfigFields'
import { isIntegerInRange, validateKnowledgeSyncConfig } from '@/lib/syncConfigValidation'
import { useSettingsAnchorScroll } from '@/composables/useSettingsAnchorScroll'
import { useSyncConfigSection } from '@/composables/useSyncConfigSection'
import { useToast } from '@/composables/useToast'
import { useUnsavedChangesGuard } from '@/composables/useUnsavedChangesGuard'
import { confirm } from '@/composables/useConfirm'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { LoadingState, EmptyState } from '@/components/ui/feedback'
import { Dialog, DialogClose, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import SettingsCard from '@/components/settings/SettingsCard.vue'
import SettingsField from '@/components/settings/SettingsField.vue'
import SettingsSaveBar from '@/components/settings/SettingsSaveBar.vue'
import StatusBadge from '@/components/StatusBadge.vue'

const { toast } = useToast()

// ── 产物检索缓存（knowledge_sync_config 行字段） ──
const {
  loading: syncLoading,
  saving: syncSaving,
  loadError: syncLoadError,
  saveError: syncSaveError,
  saveMessage: syncSaveMessage,
  form: syncForm,
  dirty: syncDirty,
  dirtyCount: syncDirtyCount,
  load: loadSyncConfig,
  save: saveSyncConfig,
} = useSyncConfigSection(KNOWLEDGE_SYNC_FIELDS, {
  successMessage: '产物检索缓存已保存，新的缓存时长立即生效',
})

const cacheTtlValid = computed(() => isIntegerInRange(syncForm.value.artifact_search_cache_ttl_hours, 1, 168))
const cacheValidationError = computed(() => validateKnowledgeSyncConfig(syncForm.value))

useUnsavedChangesGuard(() => syncDirty.value, {
  message: '产物检索缓存还有未保存的修改，离开后修改会丢失。',
})

// ── 文档知识后端 ──
const backends = ref<BackendInfo[]>([])
const backendsLoading = ref(true)
const backendsLoadError = ref('')
const backendActionError = ref('')
const showBackendDialog = ref(false)
const backendForm = ref({
  slug: '',
  backend_type: 'ragflow',
  base_url: '',
  api_key: '',
  timeout: 120,
  embedding_model_id: '',
  summary_model_id: '',
  rerank_model_id: '',
})
const backendSaving = ref(false)
const backendError = ref('')
const editingBackend = ref(false)
const backendExpectedEditToken = ref<string | null>('')

const backendTypes = [
  { value: 'ragflow', label: 'RagFlow' },
  { value: 'weknora', label: 'Weknora' },
  { value: 'mock', label: 'Mock (测试)' },
]

const needsBackendConnection = computed(() => ['ragflow', 'weknora'].includes(backendForm.value.backend_type))
const isWeknora = computed(() => backendForm.value.backend_type === 'weknora')
const supportsModelConfig = computed(() => isWeknora.value)

async function loadBackends() {
  backendsLoading.value = true
  backendsLoadError.value = ''
  try {
    backends.value = await api.listBackends()
    backendActionError.value = ''
  } catch (error: any) {
    backends.value = []
    backendsLoadError.value = error?.message || '无法加载知识后端列表'
  } finally {
    backendsLoading.value = false
  }
}

function openAddBackend() {
  editingBackend.value = false
  backendExpectedEditToken.value = ''
  backendForm.value = {
    slug: '',
    backend_type: 'ragflow',
    base_url: '',
    api_key: '',
    timeout: 120,
    embedding_model_id: '',
    summary_model_id: '',
    rerank_model_id: '',
  }
  backendError.value = ''
  backendActionError.value = ''
  showBackendDialog.value = true
}

async function openEditBackend(backend: BackendInfo) {
  backendActionError.value = ''
  try {
    backends.value = await api.listBackends()
  } catch (error: any) {
    backendActionError.value = error?.message || '加载知识后端最新配置失败'
    return
  }
  const latest = backends.value.find(item => item.slug === backend.slug)
  if (!latest) {
    backendActionError.value = `知识后端「${backend.slug}」已不存在，请刷新列表`
    return
  }
  editingBackend.value = true
  backendExpectedEditToken.value = latest.edit_token ?? null
  backendForm.value = {
    slug: latest.slug,
    backend_type: latest.backend_type,
    base_url: latest.base_url || '',
    api_key: '',
    timeout: latest.timeout,
    embedding_model_id: latest.embedding_model_id || '',
    summary_model_id: latest.summary_model_id || '',
    rerank_model_id: latest.rerank_model_id || '',
  }
  backendError.value = ''
  showBackendDialog.value = true
}

async function saveBackend() {
  backendError.value = ''
  if (!backendForm.value.slug) {
    backendError.value = '请填写后端标识'
    return
  }
  backendSaving.value = true
  try {
    const data: Record<string, unknown> = {
      slug: backendForm.value.slug,
      backend_type: backendForm.value.backend_type,
      timeout: backendForm.value.timeout,
      expected_edit_token: backendExpectedEditToken.value,
    }
    if (needsBackendConnection.value) {
      data.base_url = backendForm.value.base_url || null
      if (backendForm.value.api_key) data.api_key = backendForm.value.api_key
    }
    if (supportsModelConfig.value) {
      data.embedding_model_id = backendForm.value.embedding_model_id || null
      data.summary_model_id = backendForm.value.summary_model_id || null
    }
    if (isWeknora.value) {
      data.rerank_model_id = backendForm.value.rerank_model_id || null
    }

    if (editingBackend.value) {
      await api.updateBackend(backendForm.value.slug, data)
    } else {
      await api.createBackend(data as any)
    }
    showBackendDialog.value = false
    await loadBackends()
    toast({ title: '知识后端已保存', variant: 'success' })
  } catch (error: any) {
    backendError.value = error?.message || '保存失败'
  } finally {
    backendSaving.value = false
  }
}

async function deleteBackend(slug: string) {
  backendActionError.value = ''
  if (!await confirm({
    title: '删除知识后端',
    description: `确定删除知识后端「${slug}」？删除后相关知识库的对应后端目标会标记为未激活，相关知识库将无法继续使用该后端。`,
    destructive: true,
    confirmText: '删除',
  })) return
  try {
    await api.deleteBackend(slug)
    await loadBackends()
    toast({ title: `知识后端「${slug}」已删除`, variant: 'success' })
  } catch (error: any) {
    backendActionError.value = error?.message || '删除知识后端失败'
  }
}

// ── 代码仓库分类 ──
const categories = ref<CodeRepoCategory[]>([])
const categoriesLoading = ref(true)
const categoriesLoadError = ref('')
const categoryActionError = ref('')
const showCategoryDialog = ref(false)
const categoryForm = ref({ category_key: '', name: '', description: '' })
const categorySaving = ref(false)
const categoryError = ref('')
const editingCategory = ref(false)
const categoryExpectedEditToken = ref<string | null>('')

async function loadCategories() {
  categoriesLoading.value = true
  categoriesLoadError.value = ''
  try {
    categories.value = await api.listCategories()
    categoryActionError.value = ''
  } catch (error: any) {
    categories.value = []
    categoriesLoadError.value = error?.message || '无法加载代码仓库分类'
  } finally {
    categoriesLoading.value = false
  }
}

function openAddCategory() {
  editingCategory.value = false
  categoryExpectedEditToken.value = ''
  categoryForm.value = { category_key: '', name: '', description: '' }
  categoryError.value = ''
  categoryActionError.value = ''
  showCategoryDialog.value = true
}

async function openEditCategory(category: CodeRepoCategory) {
  categoryActionError.value = ''
  try {
    categories.value = await api.listCategories()
  } catch (error: any) {
    categoryActionError.value = error?.message || '加载分类最新配置失败'
    return
  }
  const latest = categories.value.find(item => item.category_key === category.category_key)
  if (!latest) {
    categoryActionError.value = `分类「${category.category_key}」已不存在，请刷新列表`
    return
  }
  editingCategory.value = true
  categoryExpectedEditToken.value = latest.edit_token ?? null
  categoryForm.value = { category_key: latest.category_key, name: latest.name, description: latest.description }
  categoryError.value = ''
  showCategoryDialog.value = true
}

async function saveCategory() {
  categoryError.value = ''
  if (!categoryForm.value.category_key.trim()) {
    categoryError.value = '请填写分类标识'
    return
  }
  if (!categoryForm.value.name.trim()) {
    categoryError.value = '请填写分类名称'
    return
  }
  categorySaving.value = true
  try {
    await api.upsertCategory({
      ...categoryForm.value,
      expected_edit_token: categoryExpectedEditToken.value,
    })
    showCategoryDialog.value = false
    await loadCategories()
    toast({ title: '仓库分类已保存', variant: 'success' })
  } catch (error: any) {
    categoryError.value = error?.message || '保存失败'
  } finally {
    categorySaving.value = false
  }
}

async function deleteCategory(key: string) {
  categoryActionError.value = ''
  if (!await confirm({
    title: '删除分类',
    description: `确定删除代码仓库分类「${key}」？已归类仓库可能需要重新整理，此操作不会删除仓库。`,
    destructive: true,
    confirmText: '删除',
  })) return
  try {
    await api.deleteCategory(key)
    await loadCategories()
    toast({ title: `仓库分类「${key}」已删除`, variant: 'success' })
  } catch (error: any) {
    categoryActionError.value = error?.message || '删除分类失败'
  }
}

async function saveCacheTtl() {
  await saveSyncConfig(cacheValidationError.value)
}

useSettingsAnchorScroll(() => !syncLoading.value && !backendsLoading.value && !categoriesLoading.value)

onMounted(() => {
  void Promise.all([loadSyncConfig(), loadBackends(), loadCategories()])
})
</script>

<template>
  <div class="space-y-5">
    <p class="text-xs leading-relaxed text-muted-foreground">
      具体知识库与仓库内容在
      <RouterLink to="/knowledge" class="font-medium text-primary hover:underline">文档知识</RouterLink>
      与
      <RouterLink to="/code-repos" class="font-medium text-primary hover:underline">代码知识</RouterLink>
      页面维护；本页只维护系统级后端、检索缓存与仓库分类目录。
    </p>

    <SettingsCard
      anchor="knowledge-backends"
      title="文档知识后端"
      description="文档知识同步与检索的目标后端。后端标识创建后不可修改；删除后相关知识库的对应后端目标会标记为未激活。知识库本体、默认检索后端、同步策略与 Git 数据源在「文档知识」详情页维护。"
    >
      <template #actions>
        <Button variant="outline" size="sm" :disabled="backendsLoading" @click="loadBackends">刷新</Button>
        <Button size="sm" @click="openAddBackend">添加后端</Button>
      </template>

      <div v-if="backendActionError" role="alert" class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg">
        <span>{{ backendActionError }}</span>
        <Button variant="outline" size="sm" @click="loadBackends">刷新列表</Button>
      </div>

      <LoadingState v-if="backendsLoading" compact label="加载知识后端…" />
      <div
        v-else-if="backendsLoadError"
        role="alert"
        class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
      >
        <span>{{ backendsLoadError }}</span>
        <Button variant="outline" size="sm" @click="loadBackends">重试</Button>
      </div>
      <EmptyState
        v-else-if="backends.length === 0"
        compact
        title="暂无知识后端"
        description="点击「添加后端」开始配置文档知识同步与检索目标。"
      />
      <div v-else class="overflow-x-auto rounded-md border border-border">
        <table class="w-full min-w-[680px]">
          <thead>
            <tr class="border-b border-border bg-muted/30">
              <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">标识</th>
              <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">类型</th>
              <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">Base URL</th>
              <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">状态</th>
              <th class="px-3 py-2 text-right text-xs font-medium text-muted-foreground">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="backend in backends" :key="backend.slug" class="border-b border-border/60 last:border-b-0">
              <td class="px-3 py-2 align-top">
                <div class="font-mono text-sm">{{ backend.slug }}</div>
                <div v-if="backend.api_key_set" class="mt-0.5 text-[11px] text-muted-foreground">API Key 已配置</div>
              </td>
              <td class="px-3 py-2 text-sm">{{ backend.backend_type }}</td>
              <td class="max-w-[280px] truncate px-3 py-2 font-mono text-xs text-muted-foreground" :title="backend.base_url || ''">{{ backend.base_url || '—' }}</td>
              <td class="px-3 py-2">
                <StatusBadge
                  :status="backend.runtime_status === 'active' ? 'running' : 'error'"
                  :label="backend.runtime_status === 'active' ? '运行中' : '未激活'"
                />
              </td>
              <td class="px-3 py-2 text-right">
                <div class="flex justify-end gap-1.5">
                  <Button variant="ghost" size="sm" class="h-7 text-xs" @click="openEditBackend(backend)">编辑</Button>
                  <Button variant="ghost" size="sm" class="h-7 text-xs text-destructive" @click="deleteBackend(backend.slug)">删除</Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </SettingsCard>

    <SettingsCard
      anchor="cache-ttl"
      title="产物检索缓存"
      description="artifacts_search 结果的磁盘缓存时长（小时），控制工作流产物检索的缓存命中表现；保存后立即按新时长生效，当前版本不因新产物主动清理缓存。"
    >
      <LoadingState v-if="syncLoading" compact label="加载同步配置…" />
      <div
        v-else-if="syncLoadError"
        role="alert"
        class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
      >
        <span>{{ syncLoadError }}</span>
        <Button variant="outline" size="sm" @click="loadSyncConfig">重试</Button>
      </div>
      <template v-else>
        <SettingsField
          label="缓存时长（小时）"
          for-id="knowledge-cache-ttl"
          :error="cacheTtlValid ? '' : '请输入 1～168 之间的整数'"
        >
          <Input
            id="knowledge-cache-ttl"
            v-model.number="syncForm.artifact_search_cache_ttl_hours"
            type="number"
            min="1"
            max="168"
            placeholder="8"
            class="w-32 font-mono text-sm"
          />
          <template #hint>
            artifacts_search 结果的默认缓存时长，保存后立即按新时长生效（默认 8 小时）。
          </template>
        </SettingsField>
        <p class="text-[11px] leading-relaxed text-muted-foreground">
          该字段与调度、数据保留、MCP 超时同属 knowledge_sync_config 单行配置；Phase 1 保存仍整行提交（自动保留其他页面字段原值），Phase 2 将支持按模块独立保存。
        </p>
      </template>
    </SettingsCard>

    <SettingsCard
      anchor="repo-categories"
      title="代码仓库分类"
      description="用于代码知识页面的仓库分类筛选与归属；删除分类不会删除仓库，但需要重新整理归类。分类标识仅支持小写英文、数字、点、下划线和短横线。"
    >
      <template #actions>
        <Button variant="outline" size="sm" :disabled="categoriesLoading" @click="loadCategories">刷新</Button>
        <Button size="sm" @click="openAddCategory">添加分类</Button>
      </template>

      <div class="rounded-md border border-warning/30 bg-warning-soft px-3 py-2 text-xs leading-relaxed text-warning-soft-fg">
        <strong>权限提示：</strong>当前 <code class="font-mono">GET /api/v1/code-repo/categories</code> 仅维护管理员可读，但普通成员也可打开「代码知识」页面；非管理员读取分类失败时分类目录为空。Phase 2 将统一分类读取权限或迁移分类管理入口。
      </div>
      <div v-if="categoryActionError" role="alert" class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg">
        <span>{{ categoryActionError }}</span>
        <Button variant="outline" size="sm" @click="loadCategories">刷新列表</Button>
      </div>

      <LoadingState v-if="categoriesLoading" compact label="加载仓库分类…" />
      <div
        v-else-if="categoriesLoadError"
        role="alert"
        class="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive-soft px-3 py-2 text-xs text-destructive-soft-fg"
      >
        <span>{{ categoriesLoadError }}</span>
        <Button variant="outline" size="sm" @click="loadCategories">重试</Button>
      </div>
      <EmptyState
        v-else-if="categories.length === 0"
        compact
        title="暂无分类"
        description="点击「添加分类」开始配置代码仓库分类。"
      />
      <div v-else class="overflow-x-auto rounded-md border border-border">
        <table class="w-full min-w-[600px]">
          <thead>
            <tr class="border-b border-border bg-muted/30">
              <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">标识</th>
              <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">名称</th>
              <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">描述</th>
              <th class="px-3 py-2 text-right text-xs font-medium text-muted-foreground">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="category in categories" :key="category.category_key" class="border-b border-border/60 last:border-b-0">
              <td class="px-3 py-2 font-mono text-xs">{{ category.category_key }}</td>
              <td class="px-3 py-2 text-sm">{{ category.name }}</td>
              <td class="px-3 py-2 text-xs text-muted-foreground">{{ category.description || '—' }}</td>
              <td class="px-3 py-2 text-right">
                <div class="flex justify-end gap-1.5">
                  <Button variant="ghost" size="sm" class="h-7 text-xs" @click="openEditCategory(category)">编辑</Button>
                  <Button variant="ghost" size="sm" class="h-7 text-xs text-destructive" @click="deleteCategory(category.category_key)">删除</Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </SettingsCard>

    <SettingsSaveBar
      :actions="[{
        key: 'cache-ttl',
        label: '保存产物检索缓存',
        dirty: syncDirty,
        saving: syncSaving,
        disabled: !cacheTtlValid,
        error: syncSaveError,
        success: syncSaveMessage,
        onSave: saveCacheTtl,
      }]"
      :dirty-count="syncDirtyCount"
      hint="Phase 1 仍以整份 knowledge_sync_config 提交，保存时会保留其他页面字段的原值。"
    />

    <Dialog :open="showBackendDialog" @update:open="showBackendDialog = $event">
      <DialogContent class="sm:max-w-[520px]">
        <DialogHeader>
          <DialogTitle>{{ editingBackend ? '编辑后端' : '添加后端' }}</DialogTitle>
        </DialogHeader>
        <form class="space-y-4" @submit.prevent="saveBackend">
          <div v-if="backendError" role="alert" class="rounded-lg bg-destructive-soft p-3 text-sm text-destructive">{{ backendError }}</div>
          <div class="space-y-2">
            <label for="backend-slug" class="text-sm font-medium">后端标识 <span class="text-destructive">*</span></label>
            <Input id="backend-slug" v-model="backendForm.slug" placeholder="my-ragflow" :disabled="editingBackend" required />
          </div>
          <div class="space-y-2">
            <label for="backend-type" class="text-sm font-medium">后端类型 <span class="text-destructive">*</span></label>
            <select id="backend-type" v-model="backendForm.backend_type" :disabled="editingBackend" class="h-9 w-full rounded-md border border-border bg-background px-3 text-sm">
              <option v-for="type in backendTypes" :key="type.value" :value="type.value">{{ type.label }}</option>
            </select>
          </div>
          <template v-if="needsBackendConnection">
            <div class="space-y-2">
              <label for="backend-base-url" class="text-sm font-medium">Base URL <span class="text-destructive">*</span></label>
              <Input id="backend-base-url" v-model="backendForm.base_url" placeholder="http://localhost:9380" />
            </div>
            <div class="space-y-2">
              <label for="backend-api-key" class="text-sm font-medium">API Key{{ editingBackend ? '（留空保持不变）' : '' }}</label>
              <Input id="backend-api-key" v-model="backendForm.api_key" type="password" placeholder="ragflow-xxxx" />
            </div>
          </template>
          <template v-if="supportsModelConfig">
            <div class="space-y-2">
              <label for="backend-embedding-model" class="text-sm font-medium">Embedding Model ID</label>
              <Input id="backend-embedding-model" v-model="backendForm.embedding_model_id" placeholder="emb-1" />
            </div>
            <div class="space-y-2">
              <label for="backend-summary-model" class="text-sm font-medium">Summary Model ID</label>
              <Input id="backend-summary-model" v-model="backendForm.summary_model_id" placeholder="chat-1" />
            </div>
          </template>
          <div v-if="isWeknora" class="space-y-2">
            <label for="backend-rerank-model" class="text-sm font-medium">Rerank Model ID<span class="font-normal text-muted-foreground">（可选，hybrid 类 agent 需要）</span></label>
            <Input id="backend-rerank-model" v-model="backendForm.rerank_model_id" placeholder="留空则不自动配置 rerank" />
          </div>
          <div class="space-y-2">
            <label for="backend-timeout" class="text-sm font-medium">超时（秒）</label>
            <Input id="backend-timeout" v-model.number="backendForm.timeout" type="number" :min="10" :max="600" />
          </div>
        </form>
        <DialogFooter>
          <DialogClose as-child><Button variant="outline" type="button">取消</Button></DialogClose>
          <Button :disabled="backendSaving" @click="saveBackend()">{{ backendSaving ? '保存中...' : '保存' }}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <Dialog :open="showCategoryDialog" @update:open="showCategoryDialog = $event">
      <DialogContent class="sm:max-w-[460px]">
        <DialogHeader>
          <DialogTitle>{{ editingCategory ? '编辑分类' : '添加分类' }}</DialogTitle>
        </DialogHeader>
        <form class="space-y-4" @submit.prevent="saveCategory">
          <div v-if="categoryError" role="alert" class="rounded-lg bg-destructive-soft p-3 text-sm text-destructive">{{ categoryError }}</div>
          <div class="space-y-2">
            <label for="category-key" class="text-sm font-medium">分类标识 <span class="text-destructive">*</span></label>
            <Input id="category-key" v-model="categoryForm.category_key" placeholder="backend-services" :disabled="editingCategory" required />
          </div>
          <div class="space-y-2">
            <label for="category-name" class="text-sm font-medium">名称 <span class="text-destructive">*</span></label>
            <Input id="category-name" v-model="categoryForm.name" placeholder="后端服务" required />
          </div>
          <div class="space-y-2">
            <label for="category-description" class="text-sm font-medium">描述</label>
            <Input id="category-description" v-model="categoryForm.description" placeholder="后端服务相关仓库" />
          </div>
        </form>
        <DialogFooter>
          <DialogClose as-child><Button variant="outline" type="button">取消</Button></DialogClose>
          <Button :disabled="categorySaving" @click="saveCategory()">{{ categorySaving ? '保存中...' : '保存' }}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </div>
</template>
