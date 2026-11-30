import { QueryLoadState } from '@/components/QueryLoadState'
import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '@/api/client'
import type { TaskRun, TaskSchedule, TaskScheduleType } from '@/api/types'
import { PageShell } from '@/components/PageShell'
import { ModalOverlay } from '@/components/ModalOverlay'
import { formatRelativeTime } from '@/utils/timeFormat'
import { extractErrorMessage } from '@/utils/errors'
import { dialog } from '@/stores/dialogStore'
import { toast } from '@/stores/toastStore'
import { useHubEvent } from '@/hooks/useHubEvent'
import { useDirtyClose } from '@/hooks/useDirtyClose'
import { queryKeys } from '@/queries/queryKeys'
import { CronExpressionParser } from 'cron-parser'
import { CronCardLine, CronPreview } from '@/components/CronPreview'
import { MarkdownView } from '@/components/MarkdownView'
import { Calendar, ChevronLeft, ChevronRight, Clock, CloseIconButton, History, Pencil, Play, Plus, Power, Save, Trash2 } from '@/components/ActionIcons'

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
  const actions = useQuery({ queryKey: ['tasks', 'actions'], queryFn: api.taskActions,
    enabled: schData?.schedules.some(s => s.execution?.kind === 'action') ?? false })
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
        <p className="text-xs text-ink-muted">Gyra 需保持运行；退出或关机期间错过的触发不会补跑。</p>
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
                return <TaskCard key={s.id} s={s} actionLabel={actions.data?.actions.find(a => a.id === actionId)?.label}
                  onEdit={() => setEditor(s)} onFire={() => triggerNow(s.id)} />
              })}
            </div>
          ) : (
            <div className="ga-paper-card border-dashed bg-bg-card/55 p-8 text-center">
              <div className="mx-auto flex max-w-sm flex-col items-center gap-2.5">
                <span className="inline-flex h-10 w-10 items-center justify-center rounded-xl border border-line/80 bg-bg-soft text-accent">
                  <Calendar className="h-5 w-5" aria-hidden="true" />
                </span>
                <div className="text-sm font-medium text-ink">尚无定时任务</div>
                <p className="text-xs text-ink-faint">可配置按 Cron 时间点或间隔周期自动执行任务，结果将在运行历史中记录。</p>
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
            <select aria-label="按任务筛选运行历史" className="ga-input text-xs" value={taskFilter} onChange={e => {
              setTaskFilter(e.target.value)
              setRunPage(0)
            }}>
              <option value="">全部任务</option>
              {Array.from(historyTaskOptions(schedules, allRunsQuery.data?.runs ?? [], taskFilter)).map(([id, label]) => (
                <option key={id} value={id}>{label}</option>
              ))}
            </select>
            {pageCount > 1 && (
              <nav aria-label="运行历史分页" className="flex items-center gap-1.5 text-xs text-ink-faint">
                <button type="button" aria-label="上一页" title="上一页" className={pageButtonClass}
                  disabled={page === 0} onClick={() => setRunPage(page - 1)}>
                  <ChevronLeft size={15} aria-hidden="true" />
                </button>
                <span role="status" className="min-w-28 text-center tabular-nums whitespace-nowrap text-[11px]">
                  第 {page + 1} / {pageCount} 页 · {runs.length} 条
                </span>
                <button type="button" aria-label="下一页" title="下一页" className={pageButtonClass}
                  disabled={page === pageCount - 1} onClick={() => setRunPage(page + 1)}>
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
                  {runs.length === 0 && <tr><td colSpan={5} className="px-3 py-5 text-center text-xs text-ink-faint"><QueryLoadState query={runsQuery} label="运行历史">{taskFilter ? '该任务暂无运行历史' : '尚无运行历史'}</QueryLoadState></td></tr>}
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

function TaskCard({ s, actionLabel, onEdit, onFire }: { s: TaskSchedule; actionLabel?: string; onEdit: () => void; onFire: () => Promise<void> }) {
  const qc = useQueryClient()
  const [busyAction, setBusyAction] = useState<'fire' | 'toggle' | 'delete' | null>(null)
  const busyRef = useRef(false)
  const busy = busyAction !== null
  const fire = async () => {
    if (busyRef.current) return
    busyRef.current = true
    setBusyAction('fire')
    try {
      await onFire()
    } finally {
      busyRef.current = false
      setBusyAction(null)
    }
  }
  const toggle = async () => {
    if (busyRef.current) return
    busyRef.current = true
    setBusyAction('toggle')
    try {
      await api.upsertTaskSchedule({ ...s, type: s.type as TaskScheduleType, enabled: !s.enabled })
      toast.success(s.enabled ? '已禁用定时任务' : '已启用定时任务')
      void qc.invalidateQueries({ queryKey: queryKeys.tasks.schedules })
    } catch (e: unknown) {
      toast.error(extractErrorMessage(e, '切换失败'))
    } finally {
      busyRef.current = false
      setBusyAction(null)
    }
  }
  const remove = async () => {
    if (busyRef.current) return
    busyRef.current = true
    setBusyAction('delete')
    try {
      const ok = await dialog.confirm('删除该定时任务？', s.name || s.id, {
        confirmText: '删除',
        tone: 'danger',
      })
      if (!ok) return
      await api.deleteTaskSchedule(s.id)
      toast.success('已删除定时任务')
      void qc.invalidateQueries({ queryKey: queryKeys.tasks.schedules })
    } catch (e: unknown) {
      toast.error(extractErrorMessage(e, '删除失败'))
    } finally {
      busyRef.current = false
      setBusyAction(null)
    }
  }
  const TypeIcon = s.type === 'cron' ? Calendar : Clock
  const execution = s.execution
  const executionLabel = execution?.kind === 'action'
    ? `注册动作 · ${actionLabel || execution.action_id}`
    : `Agent · ${execution?.llm_key || '沿用定时任务系统会话模型'}`
  return (
    <div className={`ga-paper-card flex flex-col justify-between gap-3 p-4 ${s.enabled ? 'ring-1 ring-accent/20' : 'opacity-90'}`}>
      <div className="space-y-2.5">
        <div className="flex items-center justify-between gap-2.5">
          <div className="flex min-w-0 items-center gap-2.5">
            <span
              className={`inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-lg ring-1 ${
                s.enabled
                  ? 'bg-accent-soft/80 text-accent ring-accent/25'
                  : 'bg-bg-soft text-ink-faint ring-line/50'
              }`}
              title={s.type === 'cron' ? 'Cron 定时' : '周期循环'}
            >
              <TypeIcon className="h-3.5 w-3.5" aria-hidden="true" />
            </span>
            <div className="min-w-0">
              <div className="truncate text-sm font-semibold leading-snug text-ink" title={`${s.name || s.id} (${s.id})`}>
                {s.name || s.id}
              </div>
              <div className="text-[11px] leading-tight text-ink-faint">
                {s.type === 'cron' ? 'Cron 定时' : '周期循环'}
              </div>
            </div>
          </div>
          <span
            className={`shrink-0 rounded-full px-2 py-0.5 text-[11px] font-medium ${
              s.enabled
                ? 'border border-status-success-line bg-status-success-soft text-status-success'
                : 'bg-bg-soft text-ink-muted'
            }`}
          >
            {s.enabled ? '启用' : '禁用'}
          </span>
        </div>

        <div className="rounded-lg border border-line/45 bg-bg-soft/80 px-2.5 py-1.5 text-xs text-ink">
          {!s.enabled ? '已暂停自动触发（仍可手动触发）' : s.type === 'cron' ? <CronCardLine expr={s.cron} /> : `每 ${s.interval_minutes} 分钟`}
        </div>

        <p className="truncate text-xs text-ink-muted" title={executionLabel}>{executionLabel}</p>
        {execution?.kind === 'action' && <p className="truncate text-xs text-ink-faint">
          {actionArgumentSummary(execution.args ?? {})}
        </p>}
        {execution?.kind !== 'action' && (
          <p className="text-xs leading-relaxed line-clamp-2 break-words text-ink-muted" title={s.prompt || undefined}>
            {s.prompt?.trim() || '未设置 Prompt'}
          </p>
        )}
      </div>

      <div className="space-y-2 border-t border-line/45 pt-2.5">
        <div className="flex items-center justify-between gap-2 text-[11px] tabular-nums text-ink-faint">
          <span>触发 {s.fire_count ?? 0} 次</span>
          <span>{s.last_fired_at ? `最近 ${formatRelativeTime(s.last_fired_at)}` : '尚未触发'}</span>
        </div>
        <div className="flex items-center justify-between gap-2">
          <button type="button" onClick={() => { void fire() }} disabled={busy} className="ga-btn-sm-primary px-2.5">
            <Play className="h-3 w-3" aria-hidden="true" />
            <span>{busyAction === 'fire' ? '触发中…' : '立即触发'}</span>
          </button>
          <div className="ga-btn-group">
            <button
              type="button"
              onClick={() => { void toggle() }}
              disabled={busy}
              className="ga-btn-group-item"
              title={s.enabled ? '暂停任务' : '启用任务'}
            >
              <Power className="h-3 w-3" aria-hidden="true" />
              <span>{busyAction === 'toggle' ? (s.enabled ? '禁用中…' : '启用中…') : (s.enabled ? '禁用' : '启用')}</span>
            </button>
            <button
              type="button"
              onClick={onEdit}
              disabled={busy}
              aria-label="编辑任务"
              title="编辑"
              className="ga-btn-group-item px-2"
            >
              <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={() => { void remove() }}
              disabled={busy}
              aria-label="删除任务"
              title={busyAction === 'delete' ? '删除中…' : '删除'}
              className="ga-btn-group-item-danger px-2"
            >
              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
              {busyAction === 'delete' && <span>删除中…</span>}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}

function TaskDialog({ initial, onClose }: { initial: Partial<TaskSchedule>; onClose: () => void }) {
  const qc = useQueryClient()
  const [initialSnapshot] = useState<Partial<TaskSchedule>>(() => ({
    type: 'cron',
    enabled: true,
    name: '',
    prompt: '',
    cron: '0 8 * * *',
    interval_minutes: 60,
    ...initial,
  }))
  const [s, setS] = useState<Partial<TaskSchedule>>(initialSnapshot)
  const execution = s.execution ?? { kind: 'agent' as const }
  const drafts = useRef<Partial<Record<'agent' | 'action', NonNullable<TaskSchedule['execution']>>>>({})
  const actionMode = execution.kind === 'action'
  const models = useQuery({ queryKey: ['tasks', 'models'], queryFn: api.llms, enabled: !actionMode })
  const actions = useQuery({ queryKey: ['tasks', 'actions'], queryFn: api.taskActions, enabled: actionMode })
  const registered = actions.data?.actions ?? []
  const selected = execution.kind === 'action' ? registered.find(a => a.id === execution.action_id) : undefined
  const [saving, setSaving] = useState(false)
  const [errors, setErrors] = useState<Partial<Record<'name' | 'cron' | 'interval_minutes' | 'prompt', string>>>({})
  const [argErrors, setArgErrors] = useState<Record<string, string>>({})
  const argRefs = useRef(new Map<string, HTMLInputElement | HTMLSelectElement>())
  const [submitError, setSubmitError] = useState('')
  const nameRef = useRef<HTMLInputElement>(null)
  const cronRef = useRef<HTMLInputElement>(null)
  const intervalRef = useRef<HTMLInputElement>(null)
  const promptRef = useRef<HTMLTextAreaElement>(null)
  const numEq = (a?: number, b?: number) => (Number.isNaN(a) && Number.isNaN(b)) || a === b
  const isDirty = (s.name ?? '') !== (initialSnapshot.name ?? '')
    || JSON.stringify(s.execution) !== JSON.stringify(initialSnapshot.execution)
    || s.type !== initialSnapshot.type
    || Boolean(s.enabled) !== Boolean(initialSnapshot.enabled)
    || (s.prompt ?? '') !== (initialSnapshot.prompt ?? '')
    || (s.type === 'cron' && (s.cron ?? '') !== (initialSnapshot.cron ?? ''))
    || (s.type === 'interval' && !numEq(s.interval_minutes, initialSnapshot.interval_minutes))
  const { requestClose } = useDirtyClose({ dirty: isDirty, busy: saving, onClose })
  const save = async () => {
    if (saving) return
    const type = (s.type ?? 'cron') as TaskScheduleType
    const nextErrors: Partial<Record<'name' | 'cron' | 'interval_minutes' | 'prompt', string>> = {}
    let firstInvalid: HTMLElement | null = null
    if (!(s.name || '').trim()) {
      nextErrors.name = '请填写任务名称。'
      firstInvalid ??= nameRef.current
    }
    if (type === 'cron') {
      try {
        CronExpressionParser.parse((s.cron || '').trim())
      } catch {
        nextErrors.cron = 'Cron 表达式无效，例如 0 8 * * *。'
        firstInvalid ??= cronRef.current
      }
    } else if (type === 'interval') {
      const mins = Number(s.interval_minutes)
      if (!Number.isInteger(mins) || mins < 1) {
        nextErrors.interval_minutes = '执行周期必须为不小于 1 的整数分钟数。'
        firstInvalid ??= intervalRef.current
      }
    }
    if (!actionMode && !(s.prompt || '').trim()) {
      nextErrors.prompt = '请填写任务 Prompt。'
      firstInvalid ??= promptRef.current
    }
    if (Object.keys(nextErrors).length > 0) {
      setErrors(nextErrors)
      firstInvalid?.focus()
      return
    }
    if (execution.kind === 'action') {
      if (!selected) {
        setSubmitError('请选择可用的注册动作。')
        return
      }
      const invalid = Object.entries(selected.parameters).flatMap(([key, param]) => {
        const value = execution.args?.[key] ?? ''
        const message = !value ? '请填写此参数。'
          : param.kind === 'integer' && !/^-?[0-9]{1,18}$/.test(value) ? '请输入整数（最多 18 位数字）。'
          : param.kind === 'choice' && !param.choices.includes(value) ? '请选择可用选项。'
          : Array.from(value).length > 2048 || value.includes('\0') ? '参数格式无效或超过 2048 字符。' : ''
        return message ? [[key, message] as const] : []
      })
      setArgErrors(Object.fromEntries(invalid))
      if (invalid.length) {
        setSubmitError('')
        argRefs.current.get(invalid[0][0])?.focus()
        return
      }
    }
    setErrors({})
    setSubmitError('')
    setSaving(true)
    try {
      await api.upsertTaskSchedule({
        ...s, type, execution,
        prompt: actionMode ? '' : s.prompt,
        interval_minutes: Number.isNaN(s.interval_minutes) ? undefined : s.interval_minutes,
      })
      toast.success(initial.id ? '已更新定时任务' : '已创建定时任务')
      qc.invalidateQueries({ queryKey: queryKeys.tasks.schedules })
      onClose()
    } catch (e: any) {
      setSubmitError(extractErrorMessage(e, '保存失败'))
    } finally {
      setSaving(false)
    }
  }
  return (
    <ModalOverlay onClose={requestClose} closeOnBackdrop={false} labelledBy="task-dialog-title" panelClassName="p-6 w-[38rem] max-w-[92vw] max-h-[92vh] overflow-y-auto">
      <div className="flex items-center justify-between gap-3 border-b border-line/70 pb-3 mb-4">
        <h3 id="task-dialog-title" className="text-base font-semibold text-ink">{initial.id ? '编辑定时任务' : '新建定时任务'}</h3>
        <CloseIconButton label="关闭弹窗" variant="ghost" iconSize={16} disabled={saving} onClick={requestClose} />
      </div>
      <Field label="名称">
        <input
          ref={nameRef}
          value={s.name || ''}
          onChange={(e) => {
            setS({ ...s, name: e.target.value })
            if (errors.name) setErrors(prev => ({ ...prev, name: undefined }))
          }}
          aria-invalid={Boolean(errors.name) || undefined}
          aria-describedby={errors.name ? 'task-name-error' : undefined}
          className={inp}
          placeholder="每日早报"
        />
        {errors.name && <p id="task-name-error" role="alert" className="ga-field-error">{errors.name}</p>}
      </Field>
      <Field label="类型">
        <select
          value={s.type}
          onChange={(e) => {
            setS({ ...s, type: e.target.value as TaskScheduleType })
            setErrors(prev => ({ ...prev, cron: undefined, interval_minutes: undefined }))
          }}
          className={`${inp} ga-select`}
        >
          <option value="cron">定时 (Cron)</option>
          <option value="interval">周期 (Interval)</option>
        </select>
      </Field>
      {s.type === 'cron' && (
        <Field label="Cron 表达式">
          <input
            ref={cronRef}
            value={s.cron || ''}
            onChange={(e) => {
              setS({ ...s, cron: e.target.value })
              if (errors.cron) setErrors(prev => ({ ...prev, cron: undefined }))
            }}
            aria-invalid={Boolean(errors.cron) || undefined}
            aria-describedby={errors.cron ? 'task-cron-error' : undefined}
            className={inp + ' font-mono'}
            placeholder="分 时 日 月 周（本地时区）"
          />
          {errors.cron && <p id="task-cron-error" role="alert" className="ga-field-error">{errors.cron}</p>}
          <CronPreview expr={s.cron || ''} />
        </Field>
      )}
      {s.type === 'interval' && (
        <Field label="间隔分钟">
          <input
            ref={intervalRef}
            type="number"
            min={1}
            value={Number.isNaN(s.interval_minutes) ? '' : s.interval_minutes ?? 60}
            onChange={(e) => {
              setS({ ...s, interval_minutes: e.currentTarget.valueAsNumber })
              if (errors.interval_minutes) setErrors(prev => ({ ...prev, interval_minutes: undefined }))
            }}
            aria-invalid={Boolean(errors.interval_minutes) || undefined}
            aria-describedby={errors.interval_minutes ? 'task-interval-error' : undefined}
            className={inp}
          />
          {errors.interval_minutes && <p id="task-interval-error" role="alert" className="ga-field-error">{errors.interval_minutes}</p>}
        </Field>
      )}
      <Field label="执行方式">
        <select className={inp} value={execution.kind} onChange={e => {
          const kind = e.target.value === 'action' ? 'action' : 'agent'
          drafts.current[execution.kind] = execution
          setS({ ...s, execution: drafts.current[kind] ?? (kind === 'action' ? { kind, action_id: '', args: {} } : { kind }) })
          setArgErrors({})
          setSubmitError('')
        }}>
          <option value="agent">Agent（调用模型）</option>
          <option value="action">注册动作（不调用模型）</option>
        </select>
      </Field>
      {execution.kind === 'agent' && <Field label="模型">
        <select className={inp} value={execution.llm_key ?? ''} onChange={e => setS({ ...s, execution: { kind: 'agent', llm_key: e.target.value || null } })}>
          <option value="">沿用定时任务会话的模型</option>
          {execution.llm_key && !models.data?.llms.some(m => m.key === execution.llm_key) && <option value={execution.llm_key}>{execution.llm_key}（当前列表未找到）</option>}
          {models.data?.llms.map(m => <option key={m.key} value={m.key}>{m.name || m.key}</option>)}
        </select>
        {models.isError && <p className="ga-field-error">模型列表暂不可用。</p>}
      </Field>}
      {execution.kind === 'action' && <>
        <Field label="注册动作">
          <select className={inp} value={execution.action_id} onChange={e => { setArgErrors({}); setSubmitError(''); setS({ ...s, execution: { kind: 'action', action_id: e.target.value, args: {} } }) }}>
            <option value="">请选择</option>
            {execution.action_id && !selected && <option value={execution.action_id}>{execution.action_id}（不可用）</option>}
            {registered.map(a => <option key={a.id} value={a.id}>{a.label}</option>)}
          </select>
          <button type="button" className="ga-btn-xs mt-1" disabled={actions.isFetching}
            onClick={() => void actions.refetch()}>刷新动作列表</button>
          {actions.isError ? <p role="alert" className="ga-field-error">{extractErrorMessage(actions.error, '无法读取注册动作。')} 请检查 Gyra 数据目录中的 task_actions.json。</p>
            : !actions.isPending && !registered.length && <p className="ga-field-error">尚未配置注册动作。请在 Gyra 数据目录中维护 task_actions.json（不支持直接登记 .bat、.cmd 或 .ps1）。</p>}
        </Field>
        {Object.entries(selected?.parameters ?? {}).map(([key, param], index) => {
          const value = execution.args?.[key] ?? ''
          const error = Object.hasOwn(argErrors, key) ? argErrors[key] : undefined
          const errorId = `task-action-arg-${index}-error`
          const props = {
            className: inp, value, 'aria-label': param.label || key,
            'aria-invalid': Boolean(error) || undefined, 'aria-describedby': error ? errorId : undefined,
            ref: (element: HTMLInputElement | HTMLSelectElement | null) => {
              if (element) argRefs.current.set(key, element)
              else argRefs.current.delete(key)
            },
            onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
              setS({ ...s, execution: { ...execution, args: { ...execution.args, [key]: e.target.value } } })
              if (error) setArgErrors(prev => ({ ...prev, [key]: '' }))
            },
          }
          return <Field key={key} label={param.label || key}>
            {param.kind === 'choice'
              ? <select {...props}><option value="">请选择</option>{param.choices.map(choice => <option key={choice}>{choice}</option>)}</select>
              : <input {...props} inputMode={param.kind === 'integer' ? 'numeric' : undefined} />}
            {error && <p id={errorId} role="alert" className="ga-field-error">{error}</p>}
          </Field>
        })}
      </>}
      {!actionMode && <Field label="任务 Prompt">
        <textarea
          ref={promptRef}
          value={s.prompt || ''}
          onChange={(e) => {
            setS({ ...s, prompt: e.target.value })
            if (errors.prompt) setErrors(prev => ({ ...prev, prompt: undefined }))
          }}
          aria-invalid={Boolean(errors.prompt) || undefined}
          aria-describedby={errors.prompt ? 'task-prompt-error' : undefined}
          rows={5}
          className={inp + ' resize-none text-xs leading-relaxed'}
          placeholder="每天抓取 XXX 信息，总结成 5 条要点；如果有重要变化，请在结论里标出。"
        />
        {errors.prompt && <p id="task-prompt-error" role="alert" className="ga-field-error">{errors.prompt}</p>}
      </Field>}
      <Field label="启用">
        <label className="inline-flex items-center gap-2 text-sm">
          <input type="checkbox" checked={!!s.enabled} onChange={(e) => setS({ ...s, enabled: e.target.checked })} />
          <span className="text-ink">保存后立即生效</span>
        </label>
      </Field>
      {submitError && (
        <p role="alert" className="mt-2 rounded-lg border border-status-danger-line bg-status-danger-soft px-3 py-2 text-xs text-status-danger">
          {submitError}
        </p>
      )}
      <div className="flex justify-end gap-2 mt-4">
        <button type="button" onClick={requestClose} disabled={saving} className="ga-btn">取消</button>
        <button type="button" onClick={save} disabled={saving} className="ga-btn-primary">
          <Save className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{saving ? '保存中…' : '保存'}</span>
        </button>
      </div>
    </ModalOverlay>
  )
}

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

function taskReason(reason: string) {
  return TASK_REASONS.get(reason) ?? reason
}

function historyTaskOptions(schedules: TaskSchedule[], recent: TaskRun[], current: string) {
  const options = new Map(schedules.map(s => [s.id, s.name || s.id]))
  for (const run of recent) {
    if (!options.has(run.task_id)) options.set(run.task_id, run.task_name || run.task_id)
  }
  if (current && !options.has(current)) options.set(current, current)
  return options
}

function actionArgumentSummary(args: Record<string, string>) {
  const keys = Object.keys(args)
  if (!keys.length) return '无参数'
  const names = keys.slice(0, 3).map(k => k.length > 24 ? `${k.slice(0, 24)}…` : k)
  return `参数 ${keys.length} 项 · ${names.join('、')}${keys.length > names.length ? '…' : ''}`
}

function runElapsed(run: TaskRun) {
  if (!run.finished_at || run.status === 'skipped') return null
  const seconds = Math.max(0, run.finished_at - run.fired_at)
  const minutes = Math.floor(seconds / 60)
  return minutes ? `${minutes} 分 ${seconds % 60} 秒` : `${seconds} 秒`
}

function CancelActionButton({ run }: { run: TaskRun }) {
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
  return <button type="button" className="ga-btn-xs shrink-0" disabled={requested} onClick={() => void cancel()}>
    {requested ? '已请求取消' : '取消运行'}
  </button>
}

function runDiagnostics(run: TaskRun) {
  return [run.note ? taskReason(run.note) : '', run.exit_code == null ? '' : `退出码 ${run.exit_code}`].filter(Boolean).join(' · ')
}

function TaskResultDialog({ run, onClose }: { run: TaskRun; onClose: () => void }) {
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
        {!run.has_result ? <p className="text-ink-muted">未记录输出</p> : result.isPending ? (
          <p role="status">正在加载输出…</p>
        ) : result.isError ? (
          <div role="alert">
            无法加载完整输出。<button type="button" className="ga-btn-link ml-1" onClick={() => { void result.refetch() }}>重试</button>
          </div>
        ) : run.execution_kind === 'action' ? (
          <pre className="overflow-auto whitespace-pre-wrap break-words font-mono text-xs">{result.data.result_text}</pre>
        ) : <MarkdownView>{result.data.result_text}</MarkdownView>}
      </div>
    </ModalOverlay>
  )
}

const TASK_RUN_STATUS_LABELS: Record<string, string> = {
  done: '完成',
  running: '运行中',
  error: '失败',
  failed: '失败',
  cancelled: '已取消',
  skipped: '已跳过',
  timeout: '超时',
}

function StatusBadge({ status }: { status: string }) {
  const cls = status === 'done'
    ? 'bg-status-success-soft text-status-success'
    : status === 'running'
      ? 'bg-status-warning-soft text-status-warning'
      : status === 'skipped' || status === 'cancelled'
        ? 'bg-bg-soft text-ink-muted'
        : 'bg-status-danger-soft text-status-danger'
  return <span className={`inline-flex items-center rounded px-1.5 py-0.5 text-[10px] font-medium leading-none ${cls}`}>{TASK_RUN_STATUS_LABELS[status] ?? status}</span>
}

const inp = 'ga-input'

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="mb-3">
      <div className="text-xs text-ink-faint mb-1">{label}</div>
      {children}
    </div>
  )
}

