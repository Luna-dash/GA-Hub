import { useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '@/api/client'
import type { TaskSchedule, TaskScheduleType } from '@/api/types'
import { Calendar, Clock, Pencil, Play, Power, Trash2 } from '@/components/ActionIcons'
import { CronCardLine } from '@/components/CronPreview'
import { actionArgumentSummary } from '@/components/TaskRunViews'
import { queryKeys } from '@/queries/queryKeys'
import { dialog } from '@/stores/dialogStore'
import { toast } from '@/stores/toastStore'
import { extractErrorMessage } from '@/utils/errors'
import { formatRelativeTime } from '@/utils/timeFormat'

export function TaskCard({
  s,
  actionLabel,
  onEdit,
  onFire,
}: {
  s: TaskSchedule
  actionLabel?: string
  onEdit: () => void
  onFire: () => Promise<void>
}) {
  const qc = useQueryClient()
  const [busyAction, setBusyAction] = useState<'fire' | 'toggle' | 'delete' | null>(null)
  const busyRef = useRef(false)
  const busy = busyAction !== null

  const runLockedAction = async (kind: 'fire' | 'toggle' | 'delete', fn: () => Promise<void>) => {
    if (busyRef.current) return
    busyRef.current = true
    setBusyAction(kind)
    try {
      await fn()
    } finally {
      busyRef.current = false
      setBusyAction(null)
    }
  }

  const fire = () => runLockedAction('fire', onFire)
  const toggle = () => runLockedAction('toggle', async () => {
    try {
      await api.upsertTaskSchedule({ ...s, type: s.type as TaskScheduleType, enabled: !s.enabled })
      toast.success(s.enabled ? '已禁用定时任务' : '已启用定时任务')
      void qc.invalidateQueries({ queryKey: queryKeys.tasks.schedules })
    } catch (e: unknown) {
      toast.error(extractErrorMessage(e, '切换失败'))
    }
  })
  const remove = () => runLockedAction('delete', async () => {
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
    }
  })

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
        {execution?.kind === 'action' && (
          <p className="truncate text-xs text-ink-faint">
            {actionArgumentSummary(execution.args ?? {})}
          </p>
        )}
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
