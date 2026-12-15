import { useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '@/api/client'
import type { TaskRun, TaskSchedule } from '@/api/types'
import { CloseIconButton } from '@/components/ActionIcons'
import { MarkdownView } from '@/components/MarkdownView'
import { ModalOverlay } from '@/components/ModalOverlay'
import { queryKeys } from '@/queries/queryKeys'
import { dialog } from '@/stores/dialogStore'
import { toast } from '@/stores/toastStore'
import { extractErrorMessage } from '@/utils/errors'
import { formatRelativeTime } from '@/utils/timeFormat'

const TASK_REASONS = new Map<string, string>([
  ['already_running', '该任务已有一次运行尚未结束'],
  ['session_active', '定时任务的 Agent 会话正在运行'],
  ['capacity_full', 'Agent 运行容量已满'],
  ['agent_busy', 'Agent 正忙，请稍后再试'],
  ['core_unavailable', 'Agent 核心服务不可用'],
  ['shutting_down', '服务正在关闭'],
  ['not_found', '任务不存在'],
  ['disabled', '任务已禁用'],
  ['action_not_running', '该动作已不在运行'],
  ['watch_timeout', '等待 Agent 结果超时；本次只停止跟踪，未停止 Agent'],
])

const TASK_RUN_STATUS_LABELS: Record<string, string> = {
  done: '完成',
  running: '运行中',
  error: '失败',
  failed: '失败',
  cancelled: '已取消',
  skipped: '已跳过',
  timeout: '超时',
}

export function taskReason(reason: string): string {
  return TASK_REASONS.get(reason) ?? reason
}

export function historyTaskOptions(schedules: TaskSchedule[], recent: TaskRun[], current: string): Map<string, string> {
  const options = new Map(schedules.map((s) => [s.id, s.name || s.id]))
  for (const run of recent) {
    if (!options.has(run.task_id)) options.set(run.task_id, run.task_name || run.task_id)
  }
  if (current && !options.has(current)) options.set(current, current)
  return options
}

export function actionArgumentSummary(args: Record<string, string>): string {
  const keys = Object.keys(args)
  if (!keys.length) return '无参数'
  const names = keys.slice(0, 3).map((k) => (k.length > 24 ? `${k.slice(0, 24)}…` : k))
  return `参数 ${keys.length} 项 · ${names.join('、')}${keys.length > names.length ? '…' : ''}`
}

export function runElapsed(run: TaskRun): string | null {
  if (!run.finished_at || run.status === 'skipped') return null
  const seconds = Math.max(0, run.finished_at - run.fired_at)
  const minutes = Math.floor(seconds / 60)
  return minutes ? `${minutes} 分 ${seconds % 60} 秒` : `${seconds} 秒`
}

export function runDiagnostics(run: TaskRun): string {
  return [run.note ? taskReason(run.note) : '', run.exit_code == null ? '' : `退出码 ${run.exit_code}`].filter(Boolean).join(' · ')
}

export function StatusBadge({ status }: { status: string }) {
  const cls = status === 'done'
    ? 'bg-status-success-soft text-status-success'
    : status === 'running'
      ? 'bg-status-warning-soft text-status-warning'
      : status === 'skipped' || status === 'cancelled'
        ? 'bg-bg-soft text-ink-muted'
        : 'bg-status-danger-soft text-status-danger'
  return (
    <span className={`inline-flex items-center rounded px-1.5 py-0.5 text-[10px] font-medium leading-none ${cls}`}>
      {TASK_RUN_STATUS_LABELS[status] ?? status}
    </span>
  )
}

export function CancelActionButton({ run }: { run: TaskRun }) {
  const qc = useQueryClient()
  const [requested, setRequested] = useState(false)
  const busy = useRef(false)
  const cancel = async () => {
    if (busy.current) return
    busy.current = true
    try {
      const confirmed = await dialog.confirm('取消本次动作？', '只停止当前这次运行，不会禁用定时计划。', { confirmText: '取消本次运行' })
      if (!confirmed) return
      setRequested(true)
      await api.cancelTaskRun(run.id)
      toast.success('已请求取消本次动作')
    } catch (error) {
      setRequested(false)
      toast.error(taskReason(extractErrorMessage(error, '取消失败')))
    } finally {
      busy.current = false
      void qc.invalidateQueries({ queryKey: queryKeys.tasks.runs })
    }
  }
  return (
    <button type="button" className="ga-btn-xs shrink-0" disabled={requested} onClick={() => void cancel()}>
      {requested ? '已请求取消' : '取消运行'}
    </button>
  )
}

export function TaskResultDialog({ run, onClose }: { run: TaskRun; onClose: () => void }) {
  const result = useQuery({
    queryKey: ['tasks.runResult', run.id],
    queryFn: () => api.taskRunResult(run.id),
    staleTime: Infinity,
    enabled: run.has_result,
  })
  return (
    <ModalOverlay onClose={onClose} labelledBy="task-result-title" panelClassName="flex flex-col w-[48rem] max-w-[92vw] max-h-[85vh] p-5">
      <div className="mb-4 flex items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 id="task-result-title" className="text-base font-semibold text-ink">运行详情</h2>
          <p className="text-xs text-ink-muted">{run.task_name || run.task_id} · {formatRelativeTime(run.fired_at)}</p>
        </div>
        <CloseIconButton label="关闭运行详情" title="关闭" variant="ghost" iconSize={15} onClick={onClose} />
      </div>
      <div className="min-h-0 min-w-0 overflow-auto text-sm text-ink">
        <div className="mb-3 flex flex-wrap items-center gap-2">
          <StatusBadge status={run.status} />
          {runElapsed(run) && <span>触发到结束：{runElapsed(run)}</span>}
          <span className="whitespace-pre-wrap break-words">{runDiagnostics(run)}</span>
        </div>
        {!run.has_result ? (
          <p className="text-ink-muted">未记录输出</p>
        ) : result.isPending ? (
          <p role="status">正在加载输出…</p>
        ) : result.isError ? (
          <div role="alert">
            无法加载完整输出。
            <button type="button" className="ga-btn-link ml-1" onClick={() => { void result.refetch() }}>重试</button>
          </div>
        ) : run.execution_kind === 'action' ? (
          <pre className="overflow-auto whitespace-pre-wrap break-words font-mono text-xs">{result.data.result_text}</pre>
        ) : (
          <MarkdownView>{result.data.result_text}</MarkdownView>
        )}
      </div>
    </ModalOverlay>
  )
}
