<script setup lang="ts">
import { computed } from 'vue'
import type { SchedulerStatus } from '@/api/types'
import { formatLocalDatetime } from '@/lib/time'
import {
  documentSyncRunText,
  runningWorkflowText,
  schedulerRunBadgeStatus,
  schedulerRunLabel,
  workflowRunCountText,
} from '@/lib/schedulerStatus'
import { Badge } from '@/components/ui/badge'
import { EmptyState } from '@/components/ui/feedback'
import StatusBadge from '@/components/StatusBadge.vue'

const props = withDefaults(defineProps<{
  status: SchedulerStatus | null
  mode?: 'full' | 'retention'
}>(), { mode: 'full' })

const runCountText = computed(() => workflowRunCountText(props.status))
const runningText = computed(() => runningWorkflowText(props.status))

function jobKey(job: { repo_key?: string; plugin_key?: string }, index: number): string {
  return `${job.plugin_key || job.repo_key || 'job'}-${index}`
}
</script>

<template>
  <div v-if="!status" role="status">
    <EmptyState compact title="无法获取调度状态" description="请检查服务状态后重试。" />
  </div>
  <div v-else class="space-y-4">
    <div v-if="status.data_retention">
      <div class="flex flex-wrap items-center gap-2.5">
        <span class="text-xs font-medium text-muted-foreground">数据生命周期</span>
        <StatusBadge
          :status="status.data_retention.running ? 'running' : 'disabled'"
          :label="status.data_retention.running ? '运行中' : '已暂停'"
        />
        <span class="font-mono text-xs text-muted-foreground">每日 {{ status.data_retention.cleanup_time }}</span>
      </div>
    </div>

    <template v-if="mode === 'full'">
      <div>
        <div class="mb-2 flex flex-wrap items-center gap-2.5">
          <span class="text-xs font-medium text-muted-foreground">代码同步</span>
          <StatusBadge
            :status="status.code_sync.running ? 'running' : 'disabled'"
            :label="status.code_sync.running ? '运行中' : '已暂停'"
          />
          <span v-if="status.code_sync.cron" class="font-mono text-xs text-muted-foreground">{{ status.code_sync.cron }}</span>
        </div>
        <div v-if="status.code_sync.jobs.length === 0" class="py-2 text-center text-xs text-muted-foreground">
          {{ status.code_sync.running ? '没有活跃的代码仓库' : '—' }}
        </div>
        <div v-else class="overflow-x-auto rounded-md border border-border">
          <table class="w-full min-w-[520px]">
            <thead>
              <tr class="border-b border-border bg-muted/30">
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">仓库</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">下次执行</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">最近进度</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(job, index) in status.code_sync.jobs" :key="jobKey(job, index)" class="border-b border-border/60 last:border-b-0">
                <td class="px-3 py-2 font-mono text-sm">{{ job.repo_key || '—' }}</td>
                <td class="px-3 py-2 text-xs text-muted-foreground">{{ formatLocalDatetime(job.next_run_at) }}</td>
                <td class="px-3 py-2 text-xs text-muted-foreground">
                  <StatusBadge
                    v-if="job.progress"
                    class="mr-2"
                    :status="schedulerRunBadgeStatus(job.progress.status)"
                    :label="schedulerRunLabel(job.progress.status)"
                  />
                  <span>{{ job.progress?.message || '暂无执行记录' }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div>
        <div class="mb-2 flex flex-wrap items-center gap-2.5">
          <span class="text-xs font-medium text-muted-foreground">代码理解</span>
          <StatusBadge
            :status="status.understand.running ? 'running' : 'disabled'"
            :label="status.understand.running ? '运行中' : '已暂停'"
          />
          <span v-if="status.understand.cron" class="font-mono text-xs text-muted-foreground">{{ status.understand.cron }}</span>
        </div>
        <div v-if="status.understand.jobs.length === 0" class="py-2 text-center text-xs text-muted-foreground">
          {{ status.understand.running ? '没有开启自动理解的仓库' : '—' }}
        </div>
        <div v-else class="overflow-x-auto rounded-md border border-border">
          <table class="w-full min-w-[520px]">
            <thead>
              <tr class="border-b border-border bg-muted/30">
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">仓库</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">下次执行</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">最近进度</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(job, index) in status.understand.jobs" :key="jobKey(job, index)" class="border-b border-border/60 last:border-b-0">
                <td class="px-3 py-2 font-mono text-sm">{{ job.repo_key || '—' }}</td>
                <td class="px-3 py-2 text-xs text-muted-foreground">{{ formatLocalDatetime(job.next_run_at) }}</td>
                <td class="px-3 py-2 text-xs text-muted-foreground">
                  <StatusBadge
                    v-if="job.progress"
                    class="mr-2"
                    :status="schedulerRunBadgeStatus(job.progress.status)"
                    :label="schedulerRunLabel(job.progress.status)"
                  />
                  <span>{{ job.progress?.message || '暂无执行记录' }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div>
        <div class="mb-2 flex flex-wrap items-center gap-2.5">
          <span class="text-xs font-medium text-muted-foreground">插件更新</span>
          <StatusBadge
            :status="status.plugin_update.running ? 'running' : 'disabled'"
            :label="status.plugin_update.running ? '运行中' : '已暂停'"
          />
        </div>
        <div v-if="status.plugin_update.jobs.length === 0" class="py-2 text-center text-xs text-muted-foreground">
          {{ status.plugin_update.running ? '没有配置插件 Git URL' : '—' }}
        </div>
        <div v-else class="overflow-x-auto rounded-md border border-border">
          <table class="w-full min-w-[520px]">
            <thead>
              <tr class="border-b border-border bg-muted/30">
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">插件</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">下次执行</th>
                <th class="px-3 py-2 text-left text-xs font-medium text-muted-foreground">最近进度</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(job, index) in status.plugin_update.jobs" :key="jobKey(job, index)" class="border-b border-border/60 last:border-b-0">
                <td class="px-3 py-2 font-mono text-sm">{{ job.plugin_key || job.repo_key || '—' }}</td>
                <td class="px-3 py-2 text-xs text-muted-foreground">{{ formatLocalDatetime(job.next_run_at) }}</td>
                <td class="px-3 py-2 text-xs text-muted-foreground">
                  <StatusBadge
                    v-if="job.progress"
                    class="mr-2"
                    :status="schedulerRunBadgeStatus(job.progress.status)"
                    :label="schedulerRunLabel(job.progress.status)"
                  />
                  <span>{{ job.progress?.message || '暂无执行记录' }}</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div>
        <div class="mb-2 flex flex-wrap items-center gap-2.5">
          <span class="text-xs font-medium text-muted-foreground">知识同步</span>
          <StatusBadge
            :status="status.doc_sync?.running ? 'running' : 'disabled'"
            :label="status.doc_sync?.running ? '运行中' : '已暂停'"
          />
          <span v-if="status.doc_sync?.cron" class="font-mono text-xs text-muted-foreground">{{ status.doc_sync.cron }}</span>
        </div>
        <div class="space-y-2 rounded-md border border-border bg-muted/20 p-3">
          <div class="flex flex-wrap items-center gap-2 text-xs">
            <span class="text-muted-foreground">当前执行</span>
            <StatusBadge
              v-if="status.doc_sync?.current_run"
              :status="schedulerRunBadgeStatus(status.doc_sync.current_run.status)"
              :label="schedulerRunLabel(status.doc_sync.current_run.status)"
            />
            <span class="text-muted-foreground">{{ documentSyncRunText(status.doc_sync?.current_run) }}</span>
          </div>
          <div class="flex flex-wrap items-center gap-2 text-xs">
            <span class="text-muted-foreground">最近一次</span>
            <StatusBadge
              v-if="status.doc_sync?.last_run"
              :status="schedulerRunBadgeStatus(status.doc_sync.last_run.status)"
              :label="schedulerRunLabel(status.doc_sync.last_run.status)"
            />
            <span class="text-muted-foreground">{{ documentSyncRunText(status.doc_sync?.last_run) }}</span>
            <span v-if="status.doc_sync?.last_run?.finished_at" class="font-mono text-muted-foreground">
              {{ formatLocalDatetime(status.doc_sync.last_run.finished_at) }}
            </span>
          </div>
        </div>
      </div>

      <div>
        <div class="mb-2 flex flex-wrap items-center gap-2.5">
          <span class="text-xs font-medium text-muted-foreground">工作流调度</span>
          <StatusBadge
            :status="status.workflow?.running ? 'running' : 'disabled'"
            :label="status.workflow?.running ? '运行中' : '已暂停'"
          />
          <span class="font-mono text-xs text-muted-foreground">
            每日 {{ status.workflow?.start_time || '--' }} → {{ status.workflow?.stop_time || '--' }}
          </span>
          <Badge v-if="status.workflow?.in_window" variant="secondary" class="bg-info-soft text-info-soft-fg">窗口内</Badge>
          <span class="text-xs text-muted-foreground">
            全局并发 {{ status.workflow?.max_concurrent_runs || 4 }}，单工作流 {{ status.workflow?.max_concurrent_runs_per_workflow || 2 }}
          </span>
        </div>
        <div class="space-y-2 rounded-md border border-border bg-muted/20 p-3 text-xs text-muted-foreground">
          <div>正在执行：{{ runningText }}</div>
          <div>今日结束：{{ status.workflow?.finished_today?.length ? status.workflow.finished_today.join(', ') : '无' }}</div>
          <div>运行计数：{{ runCountText }}</div>
        </div>
      </div>
    </template>
  </div>
</template>
