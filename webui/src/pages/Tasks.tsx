import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '@/api/client'
import type { TaskRun, TaskSchedule } from '@/api/types'
import { Calendar, ChevronLeft, ChevronRight, History, Plus } from '@/components/ActionIcons'
import { PageShell } from '@/components/PageShell'
import { QueryLoadState } from '@/components/QueryLoadState'
import { TaskCard } from '@/components/TaskCard'
import { TaskDialog } from '@/components/TaskDialog'
import {
  CancelActionButton,
  historyTaskOptions,
  runDiagnostics,
  runElapsed,
  StatusBadge,
  taskReason,
  TaskResultDialog,
} from '@/components/TaskRunViews'
import { useHubEvent } from '@/hooks/useHubEvent'
import { queryKeys } from '@/queries/queryKeys'
import { dialog } from '@/stores/dialogStore'
import { toast } from '@/stores/toastStore'
import { extractErrorMessage } from '@/utils/errors'
import { formatRelativeTime } from '@/utils/timeFormat'

const RUNS_PER_PAGE = 10
const pageButtonClass = 'ga-btn-icon'

export default function Tasks() {
  const qc = useQueryClient()
  const schedulesQuery = useQuery({
    queryKey: queryKeys.tasks.schedules,
    queryFn: api.taskSchedules,
  })
  const schData = schedulesQuery.data
  const core = useQuery({ queryKey: ['health', 'core-contract'], queryFn: api.coreContractHealth })
  const actions = useQuery({
    queryKey: ['tasks', 'actions'],
    queryFn: api.taskActions,
    enabled: schData?.schedules.some((s) => s.execution?.kind === 'action') ?? false,
  })
  const [taskFilter, setTaskFilter] = useState('')
  const allRunsQuery = useQuery({
    queryKey: queryKeys.tasks.runs,
    queryFn: () => api.taskRuns(80),
  })
  const filteredRunsQuery = useQuery({
    queryKey: [...queryKeys.tasks.runs, taskFilter],
    queryFn: () => api.taskRuns(80, taskFilter),
    enabled: Boolean(taskFilter),
  })
  const runsQuery = taskFilter ? filteredRunsQuery : allRunsQuery
  const runData = runsQuery.data

  useHubEvent('task:', (event) => {
    if (event.topic === 'task:upsert' || event.topic === 'task:delete') {
      void qc.invalidateQueries({ queryKey: queryKeys.tasks.schedules })
    }
    if (event.topic === 'task:fired' || event.topic === 'task:done' || event.topic === 'task:error') {
      void qc.invalidateQueries({ queryKey: queryKeys.tasks.runs })
    }
  })

  const [editor, setEditor] = useState<Partial<TaskSchedule> | null>(null)
  const [selectedRun, setSelectedRun] = useState<TaskRun | null>(null)
  const [runPage, setRunPage] = useState(0)

  const schedules = schData?.schedules ?? []
  const runs = runData?.runs ?? []
  const enabledCount = schedules.filter((s) => s.enabled).length
  const runningCount = (allRunsQuery.data?.runs ?? []).filter((r) => r.status === 'running').length
  const pageCount = Math.max(1, Math.ceil(runs.length / RUNS_PER_PAGE))
  const page = Math.min(runPage, pageCount - 1)
  useEffect(() => {
    if (page !== runPage) setRunPage(page)
  }, [page, runPage])
  const start = page * RUNS_PER_PAGE
  const pageRuns = runs.slice(start, start + RUNS_PER_PAGE)

  const triggerNow = async (id: string): Promise<void> => {
    const ok = await dialog.confirm(
      '立即触发一次定时任务？',
      '这会按所选执行方式立即运行一次，可在运行历史中查看结果。',
      { confirmText: '触发' },
    )
    if (!ok) return
    try {
      await api.triggerTaskSchedule(id)
      toast.success('已触发定时任务')
      void qc.invalidateQueries({ queryKey: queryKeys.tasks.runs })
    } catch (e: unknown) {
      toast.error(taskReason(extractErrorMessage(e, '触发失败')))
    }
  }

  return (
    <PageShell
      title="定时任务"
      titleExtra={
        <div className="flex flex-wrap items-center gap-1.5 text-[11px] font-medium" aria-label="任务状态概览">
          <span className="inline-flex items-center gap-1.5 rounded-full border border-line/65 bg-bg-soft/90 px-2.5 py-0.5 tabular-nums text-ink-muted">
            <span
              aria-hidden="true"
              className={`h-1.5 w-1.5 rounded-full ${enabledCount > 0 ? 'bg-status-success' : 'bg-ink-faint/55'}`}
            />
            <span>已启用 {enabledCount}/{schedules.length}</span>
          </span>
          <span className="inline-flex items-center gap-1 rounded-full border border-line/65 bg-bg-soft/90 px-2.5 py-0.5 tabular-nums text-ink-faint">
            <History className="h-3 w-3" aria-hidden="true" />
            <span>记录 {runs.length} 条</span>
          </span>
          {runningCount > 0 && (
            <span className="inline-flex items-center gap-1 rounded-full border border-status-warning-line bg-status-warning-soft px-2 py-0.5 tabular-nums text-status-warning">
              <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-status-warning animate-pulse" />
              <span>运行中 {runningCount}</span>
            </span>
          )}
        </div>
      }
      actions={
        <button
          type="button"
          onClick={() => setEditor({ type: 'cron', enabled: true, cron: '0 8 * * *', name: '' })}
          className="ga-btn-primary"
        >
          <Plus className="h-3.5 w-3.5" aria-hidden="true" />
          <span>新建任务</span>
        </button>
      }
    >
      <div className="ga-page-board">
        {core.data?.ok === false && core.data.status !== 'not_probed' && (
          <p role="status" className="ga-paper-card p-3 text-sm text-status-warning">
            GA 核心不可用。Agent 任务触发时会被拒绝并记录原因；已注册的本地动作不依赖 GA 核心。
          </p>
        )}
        <section>
          <div className="mb-2.5 flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-ink">任务计划</h2>
            <span className="text-xs tabular-nums text-ink-faint">{schedules.length} 项任务</span>
          </div>
          {!schedulesQuery.data && (schedulesQuery.isLoading || schedulesQuery.isError) ? (
            <QueryLoadState query={schedulesQuery} label="计划" />
          ) : schedules.length > 0 ? (
            <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
              {schedules.map((s) => {
                const actionId = s.execution?.kind === 'action' ? s.execution.action_id : undefined
                return (
                  <TaskCard
                    key={s.id}
                    s={s}
                    actionLabel={actions.data?.actions.find((a) => a.id === actionId)?.label}
                    onEdit={() => setEditor(s)}
                    onFire={() => triggerNow(s.id)}
                  />
                )
              })}
            </div>
          ) : (
            <div className="ga-paper-card border-dashed bg-bg-card/55 p-8 text-center">
              <div className="mx-auto flex max-w-sm flex-col items-center gap-2.5">
                <span className="inline-flex h-10 w-10 items-center justify-center rounded-xl border border-line/80 bg-bg-soft text-accent">
                  <Calendar className="h-5 w-5" aria-hidden="true" />
                </span>
                <div className="text-sm font-medium text-ink">尚无定时任务</div>
                <button
                  type="button"
                  onClick={() => setEditor({ type: 'cron', enabled: true, cron: '0 8 * * *', name: '' })}
                  className="ga-btn-sm-primary mt-1"
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>创建定时任务</span>
                </button>
              </div>
            </div>
          )}
        </section>

        <section>
          <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-baseline gap-2">
              <h2 className="text-sm font-semibold text-ink">运行历史</h2>
              {runs.length > 0 && <span className="text-[11px] tabular-nums text-ink-faint">共 {runs.length} 条</span>}
            </div>
            <select
              aria-label="按任务筛选运行历史"
              className="ga-input text-xs"
              value={taskFilter}
              onChange={(e) => {
                setTaskFilter(e.target.value)
                setRunPage(0)
              }}
            >
              <option value="">全部任务</option>
              {Array.from(historyTaskOptions(schedules, allRunsQuery.data?.runs ?? [], taskFilter)).map(([id, label]) => (
                <option key={id} value={id}>{label}</option>
              ))}
            </select>
            {pageCount > 1 && (
              <nav aria-label="运行历史分页" className="flex items-center gap-1.5 text-xs text-ink-faint">
                <button
                  type="button"
                  aria-label="上一页"
                  title="上一页"
                  className={pageButtonClass}
                  disabled={page === 0}
                  onClick={() => setRunPage(page - 1)}
                >
                  <ChevronLeft size={15} aria-hidden="true" />
                </button>
                <span role="status" className="min-w-28 text-center tabular-nums whitespace-nowrap text-[11px]">
                  第 {page + 1} / {pageCount} 页 · {runs.length} 条
                </span>
                <button
                  type="button"
                  aria-label="下一页"
                  title="下一页"
                  className={pageButtonClass}
                  disabled={page === pageCount - 1}
                  onClick={() => setRunPage(page + 1)}
                >
                  <ChevronRight size={15} aria-hidden="true" />
                </button>
              </nav>
            )}
          </div>
          <div className="ga-paper-card overflow-hidden">
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead className="border-b border-line/45 bg-bg-soft/65 text-[11px] font-medium text-ink-faint">
                  <tr>
                    <th className="px-3 py-2 text-left whitespace-nowrap">时间</th>
                    <th className="px-3 py-2 text-left whitespace-nowrap">任务</th>
                    <th className="px-3 py-2 text-left whitespace-nowrap">状态</th>
                    <th className="px-3 py-2 text-left whitespace-nowrap">触发到结束</th>
                    <th className="px-3 py-2 text-left">结果摘要</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-line/35">
                  {pageRuns.map((r: TaskRun) => {
                    const diagnostics = runDiagnostics(r)
                    const showDiagnostics = Boolean(diagnostics) && (r.status !== 'done' || !r.has_result)
                    const preview = r.status === 'running' ? '等待运行结束' : showDiagnostics ? diagnostics : r.has_result ? r.result_preview : '未记录输出'
                    const inlinePreview = (showDiagnostics || r.execution_kind === 'action' ? preview : preview.replace(/^[#>*\-\s]+/gm, ''))
                      .replace(/\s+/g, ' ').trim()
                    return (
                      <tr key={r.id} className="align-middle transition-colors hover:bg-bg-soft/55">
                        <td className="px-3 py-1.5 text-[11px] tabular-nums text-ink-muted whitespace-nowrap">{formatRelativeTime(r.fired_at)}</td>
                        <td className="px-3 py-1.5 font-medium text-ink whitespace-nowrap max-w-[12rem] truncate" title={r.task_name || r.task_id}>{r.task_name || r.task_id}</td>
                        <td className="px-3 py-1.5 whitespace-nowrap"><StatusBadge status={r.status} /></td>
                        <td className="px-3 py-1.5 whitespace-nowrap tabular-nums text-ink-muted">{runElapsed(r) ?? '—'}</td>
                        <td className="px-3 py-1.5 text-ink-muted max-w-xl">
                          <div className="flex items-center gap-2 min-w-0">
                            <span className="truncate" title={preview || undefined}>
                              {inlinePreview || preview || '—'}
                            </span>
                            {(r.has_result || diagnostics) && (
                              <button type="button" className="ga-btn-xs shrink-0" onClick={() => setSelectedRun(r)}>
                                详情
                              </button>
                            )}
                            {r.execution_kind === 'action' && r.status === 'running' && <CancelActionButton run={r} />}
                            {r.stream_id && (
                              <span className="shrink-0 rounded bg-bg-soft px-1.5 py-0.5 font-mono text-[10px] leading-none text-ink-faint">
                                {r.stream_id}
                              </span>
                            )}
                          </div>
                        </td>
                      </tr>
                    )
                  })}
                  {runs.length === 0 && (
                    <tr>
                      <td colSpan={5} className="px-3 py-5 text-center text-xs text-ink-faint">
                        <QueryLoadState query={runsQuery} label="运行历史">
                          {taskFilter ? '该任务暂无运行历史' : '尚无运行历史'}
                        </QueryLoadState>
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </section>
      </div>

      {editor && <TaskDialog initial={editor} onClose={() => setEditor(null)} />}
      {selectedRun && <TaskResultDialog run={selectedRun} onClose={() => setSelectedRun(null)} />}
    </PageShell>
  )
}
