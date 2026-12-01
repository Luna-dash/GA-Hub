import { useEffect, useState } from 'react'
import { AlertCircle, CheckCircle2, ChevronDown, ChevronUp, Circle, ListChecks, MinusCircle } from 'lucide-react'
import clsx from 'clsx'
import type { AntiTaskStep } from '@/api/client'

export interface AntiTaskChecklistDockProps {
  steps: AntiTaskStep[]
  focus?: string | null
  running?: boolean
}

export function AntiTaskChecklistDock({
  steps,
  focus = null,
  running = false,
}: AntiTaskChecklistDockProps) {
  const total = steps.length
  const doneCount = steps.filter(s => s.status === 'done').length
  const terminalCount = steps.filter(s => s.status === 'done' || s.status === 'skipped').length
  const failedStep = steps.find(s => s.status === 'failed')
  const activeStep = steps.find(s => s.status === 'in_progress')
  const allCompleted = total > 0 && terminalCount === total

  const [collapsed, setCollapsed] = useState(allCompleted && !running)
  const [userToggled, setUserToggled] = useState(false)

  // Auto-collapse when a checklist finishes; auto-expand when a new in-progress checklist starts (unless user toggled).
  useEffect(() => {
    if (userToggled) return
    if (allCompleted && !running) {
      setCollapsed(true)
    } else if (activeStep || failedStep) {
      setCollapsed(false)
    }
  }, [allCompleted, running, activeStep, failedStep, userToggled])

  // Reset manual toggle lock when a fresh checklist begins.
  const checklistKey = steps.map(s => s.title).join('\n')
  useEffect(() => {
    setUserToggled(false)
  }, [checklistKey])

  if (total === 0) return null

  const pct = total > 0 ? Math.round((doneCount / total) * 100) : 0
  const headline = failedStep
    ? `步骤失败：${failedStep.title}`
    : activeStep
      ? activeStep.title
      : allCompleted
        ? `已完成全部 ${doneCount}/${total} 项任务`
        : (focus || '任务进度清单')

  return (
    <section
      role="region"
      aria-label="任务进度清单"
      data-anti-task-checklist={allCompleted ? 'done' : failedStep ? 'failed' : activeStep ? 'in_progress' : 'pending'}
      className={clsx(
        'mx-auto mb-1.5 flex w-full max-w-4xl flex-col rounded-xl border bg-bg-card shadow-[0_-4px_16px_rgba(45,34,22,0.06)]',
        failedStep
          ? 'border-status-danger-line/80'
          : allCompleted
            ? 'border-line/80'
            : 'border-accent/35',
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 text-xs">
        <button
          type="button"
          className="flex min-w-0 flex-1 items-center gap-2 text-left"
          aria-expanded={!collapsed}
          onClick={() => {
            setUserToggled(true)
            setCollapsed(prev => !prev)
          }}
        >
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
        </button>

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
            className="ga-btn-link inline-flex shrink-0 items-center gap-0.5 px-1 py-0.5 text-[11px] text-ink-muted hover:text-ink"
            aria-expanded={!collapsed}
            aria-label={collapsed ? '展开任务进度清单' : '收起任务进度清单'}
            onClick={() => {
              setUserToggled(true)
              setCollapsed(prev => !prev)
            }}
          >
            <span>{collapsed ? '展开' : '收起'}</span>
            {collapsed
              ? <ChevronUp size={13} aria-hidden="true" />
              : <ChevronDown size={13} aria-hidden="true" />}
          </button>
        </div>
      </div>

      {!collapsed && (
        <div
          data-anti-checklist-body
          className="max-h-52 overflow-y-auto border-t border-line/45 px-3 py-2 text-xs"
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
                      <span className="mt-0.5 block h-2.5 w-2.5 animate-pulse rounded-full bg-accent" />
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
}
