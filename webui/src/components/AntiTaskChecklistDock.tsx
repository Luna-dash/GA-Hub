import { memo, useEffect, useRef, useState } from 'react'
import { AlertCircle, CheckCircle2, ChevronDown, ChevronUp, Circle, ListChecks, Minimize2, MinusCircle } from 'lucide-react'
import clsx from 'clsx'
import type { AntiTaskStep } from '@/api/client'

export interface AntiTaskChecklistDockProps {
  steps: AntiTaskStep[]
  focus?: string | null
  running?: boolean
  sessionKey?: string
  embedded?: boolean
  onMinimize?: () => void
}

export function summarizeChecklist(steps: AntiTaskStep[], focus?: string | null) {
  const total = steps.length
  const doneCount = steps.filter(s => s.status === 'done').length
  const skippedCount = steps.filter(s => s.status === 'skipped').length
  const terminalCount = doneCount + skippedCount
  const failedStep = steps.find(s => s.status === 'failed')
  const activeStep = steps.find(s => s.status === 'in_progress')
  const allCompleted = total > 0 && terminalCount === total
  const pct = total > 0 ? Math.round((terminalCount / total) * 100) : 0
  const headline = failedStep
    ? `步骤失败：${failedStep.title}`
    : activeStep
      ? activeStep.title
      : allCompleted
        ? (skippedCount > 0
            ? `任务已结束（${doneCount} 完成 / ${skippedCount} 跳过）`
            : `已完成全部 ${doneCount}/${total} 项任务`)
        : (focus || '任务进度清单')
  const statusTag = allCompleted ? 'done' : failedStep ? 'failed' : activeStep ? 'in_progress' : 'pending'
  return { total, doneCount, skippedCount, terminalCount, failedStep, activeStep, allCompleted, pct, headline, statusTag }
}

export const AntiTaskChecklistDock = memo(function AntiTaskChecklistDock({
  steps,
  focus = null,
  running = false,
  sessionKey = '',
  embedded = false,
  onMinimize,
}: AntiTaskChecklistDockProps) {
  const { total, doneCount, failedStep, activeStep, allCompleted, pct, headline, statusTag } = summarizeChecklist(steps, focus)

  const [collapsed, setCollapsed] = useState(allCompleted && !running)
  const [userToggled, setUserToggled] = useState(false)
  const prevHadStepsRef = useRef(total > 0)

  // Only reset manual toggle lock when switching session or starting a brand-new checklist from empty.
  useEffect(() => {
    setUserToggled(false)
    setCollapsed(allCompleted && !running)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionKey])

  useEffect(() => {
    const hadSteps = prevHadStepsRef.current
    prevHadStepsRef.current = total > 0
    if (!hadSteps && total > 0) {
      setUserToggled(false)
      if (!allCompleted || running) setCollapsed(false)
    }
  }, [total, allCompleted, running])

  // Auto-collapse when a checklist finishes; auto-expand when active/failed (unless user manually toggled).
  useEffect(() => {
    if (userToggled || onMinimize) return
    if (allCompleted && !running) {
      setCollapsed(true)
    } else if (activeStep || failedStep) {
      setCollapsed(false)
    }
  }, [allCompleted, running, activeStep, failedStep, userToggled, onMinimize])

  if (total === 0) return null

  const isExpanded = onMinimize ? true : !collapsed

  const handleToggle = () => {
    if (onMinimize) {
      onMinimize()
      return
    }
    setUserToggled(true)
    setCollapsed(prev => !prev)
  }

  return (
    <section
      role="region"
      aria-label="任务进度清单"
      data-anti-task-checklist={statusTag}
      className={clsx(
        'flex w-full flex-col rounded-xl border bg-bg-card shadow-[0_-4px_16px_rgba(45,34,22,0.06)]',
        !embedded && 'mx-auto mb-1.5 max-w-4xl',
        failedStep
          ? 'border-status-danger-line/80'
          : allCompleted
            ? 'border-line/80'
            : 'border-accent/35',
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 text-xs">
        <div className="flex min-w-0 flex-1 items-center gap-2">
          {failedStep ? (
            <AlertCircle size={14} className="shrink-0 text-status-danger" aria-hidden="true" />
          ) : allCompleted ? (
            <CheckCircle2 size={14} className="shrink-0 text-status-success" aria-hidden="true" />
          ) : activeStep && running ? (
            <span
              aria-hidden="true"
              className="h-2.5 w-2.5 shrink-0 animate-pulse rounded-full bg-accent"
            />
          ) : (
            <ListChecks size={14} className="shrink-0 text-accent" aria-hidden="true" />
          )}
          <span className="shrink-0 font-semibold text-ink">任务进度</span>
          <span
            className={clsx(
              'min-w-0 truncate text-[11px]',
              failedStep ? 'text-status-danger' : allCompleted ? 'text-ink-muted' : 'text-ink',
            )}
            title={headline}
          >
            {headline}
          </span>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <div
            aria-hidden="true"
            className="hidden h-1.5 w-16 overflow-hidden rounded-full bg-bg-soft sm:block"
          >
            <div
              className={clsx(
                'h-full rounded-full transition-all duration-300',
                failedStep ? 'bg-status-danger' : allCompleted ? 'bg-status-success' : 'bg-accent',
              )}
              style={{ width: `${pct}%` }}
            />
          </div>
          <span
            data-anti-checklist-counter
            className={clsx(
              'shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-semibold leading-none tabular-nums',
              failedStep
                ? 'bg-status-danger-soft text-status-danger'
                : allCompleted
                  ? 'bg-status-success-soft text-status-success'
                  : 'bg-accent-soft/80 text-accent',
            )}
          >
            {doneCount}/{total}
          </span>
          <button
            type="button"
            data-anti-dock-minimize={onMinimize ? 'checklist' : undefined}
            className="ga-btn-link inline-flex shrink-0 items-center gap-0.5 px-1 py-0.5 text-[11px] text-ink-muted hover:text-ink"
            aria-expanded={isExpanded}
            aria-label={onMinimize ? '收起任务进度清单' : (collapsed ? '展开任务进度清单' : '收起任务进度清单')}
            title={onMinimize ? '最小化任务进度清单' : undefined}
            onClick={handleToggle}
          >
            {onMinimize ? (
              <Minimize2 size={12} aria-hidden="true" />
            ) : (
              <>
                <span>{collapsed ? '展开' : '收起'}</span>
                {collapsed
                  ? <ChevronUp size={13} aria-hidden="true" />
                  : <ChevronDown size={13} aria-hidden="true" />}
              </>
            )}
          </button>
        </div>
      </div>

      {isExpanded && (
        <div
          data-anti-checklist-body
          className="max-h-48 overflow-y-auto border-t border-line/45 px-3 py-2 text-xs"
        >
          {focus && (
            <p className="mb-1.5 truncate text-[11px] text-ink-muted" title={focus}>
              当前焦点：{focus}
            </p>
          )}
          <ol className="space-y-1.5" aria-label="任务步骤列表">
            {steps.map((step, idx) => {
              const isDone = step.status === 'done'
              const isInProgress = step.status === 'in_progress'
              const isFailed = step.status === 'failed'
              const isSkipped = step.status === 'skipped'
              return (
                <li
                  key={`${idx}-${step.title}`}
                  data-anti-checklist-item={step.status}
                  className="flex items-start gap-2 leading-snug"
                >
                  <span className="mt-0.5 shrink-0" aria-hidden="true">
                    {isDone ? (
                      <CheckCircle2 size={13} className="text-status-success" />
                    ) : isInProgress ? (
                      <span className={clsx('mt-0.5 block h-2.5 w-2.5 rounded-full bg-accent', running && 'animate-pulse')} />
                    ) : isFailed ? (
                      <AlertCircle size={13} className="text-status-danger" />
                    ) : isSkipped ? (
                      <MinusCircle size={13} className="text-ink-faint" />
                    ) : (
                      <Circle size={13} className="text-ink-faint" />
                    )}
                  </span>
                  <span
                    className={clsx(
                      'min-w-0 flex-1 break-words text-[12px]',
                      isDone && 'text-ink-muted line-through decoration-line',
                      isInProgress && 'font-medium text-ink',
                      isFailed && 'font-medium text-status-danger',
                      isSkipped && 'text-ink-faint line-through',
                      !isDone && !isInProgress && !isFailed && !isSkipped && 'text-ink-muted',
                    )}
                  >
                    {step.title}
                  </span>
                  {isInProgress && (
                    <span className="shrink-0 rounded-full bg-accent-soft/80 px-1.5 py-0.5 text-[10px] font-medium leading-none text-accent">
                      进行中
                    </span>
                  )}
                  {isFailed && (
                    <span className="shrink-0 rounded-full bg-status-danger-soft px-1.5 py-0.5 text-[10px] font-medium leading-none text-status-danger">
                      失败
                    </span>
                  )}
                  {isSkipped && (
                    <span className="shrink-0 rounded-full bg-bg-soft px-1.5 py-0.5 text-[10px] font-medium leading-none text-ink-faint">
                      已跳过
                    </span>
                  )}
                </li>
              )
            })}
          </ol>
        </div>
      )}
    </section>
  )
})
