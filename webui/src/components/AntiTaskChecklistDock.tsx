import { memo, useEffect, useMemo, useRef, useState } from 'react'
import { AlertCircle, Check, ChevronDown, ChevronUp, Flag, ListChecks, Minus, X } from 'lucide-react'
import clsx from 'clsx'
import type { AntiTaskStep } from '@/api/client'
import {
  getProgressTranslation,
  needsProgressTranslation,
  useThoughtTranslationStore,
} from '@/stores/thoughtTranslationStore'

export interface TranslatedChecklistItem {
  originalTitle: string
  displayTitle: string
  status: AntiTaskStep['status']
  translated: boolean
}

export interface TranslatedChecklistResult {
  items: TranslatedChecklistItem[]
  displaySteps: AntiTaskStep[]
  originalFocus: string | null
  displayFocus: string | null
  focusTranslated: boolean
  hasAnyTranslation: boolean
}

export function useTranslatedChecklist(
  steps: ReadonlyArray<AntiTaskStep>,
  focus?: string | null,
  enabled = true,
): TranslatedChecklistResult {
  const progressTranslations = useThoughtTranslationStore((state) => state.progressTranslations)
  const ensureProgressTranslations = useThoughtTranslationStore((state) => state.ensureProgressTranslations)

  const textsPayload = useMemo(() => {
    if (!enabled) return ''
    const parts: string[] = []
    const seen = new Set<string>()
    const rawFocus = typeof focus === 'string' ? focus.trim() : ''
    if (rawFocus && needsProgressTranslation(rawFocus)) {
      seen.add(rawFocus)
      parts.push(rawFocus)
    }
    for (const step of steps) {
      const rawTitle = typeof step.title === 'string' ? step.title.trim() : ''
      if (rawTitle && !seen.has(rawTitle) && needsProgressTranslation(rawTitle)) {
        seen.add(rawTitle)
        parts.push(rawTitle)
      }
    }
    return parts.length > 0 ? JSON.stringify(parts) : ''
  }, [enabled, focus, steps])

  useEffect(() => {
    if (!enabled || !textsPayload) return
    try {
      const parsed = JSON.parse(textsPayload) as unknown
      if (Array.isArray(parsed) && parsed.length > 0) {
        void ensureProgressTranslations(parsed.filter((item): item is string => typeof item === 'string'))
      }
    } catch {
      // Ignore unexpected JSON payload issues.
    }
  }, [enabled, ensureProgressTranslations, textsPayload])

  return useMemo(() => {
    const originalFocus = typeof focus === 'string' && focus.trim() ? focus.trim() : null
    const translatedFocus = enabled && originalFocus
      ? getProgressTranslation(progressTranslations, originalFocus)
      : null
    const focusTranslated = Boolean(translatedFocus && originalFocus && translatedFocus !== originalFocus)
    let hasAnyTranslation = focusTranslated

    const items: TranslatedChecklistItem[] = steps.map((step) => {
      const originalTitle = step.title
      const translatedTitle = enabled
        ? getProgressTranslation(progressTranslations, originalTitle)
        : null
      const translated = Boolean(translatedTitle && translatedTitle !== originalTitle.trim())
      if (translated) hasAnyTranslation = true
      return {
        originalTitle,
        displayTitle: translatedTitle ?? originalTitle,
        status: step.status,
        translated,
      }
    })

    const displaySteps: AntiTaskStep[] = items.map((item) => (
      item.displayTitle === item.originalTitle
        ? { title: item.originalTitle, status: item.status }
        : { title: item.displayTitle, status: item.status }
    ))

    return {
      items,
      displaySteps,
      originalFocus,
      displayFocus: translatedFocus ?? originalFocus,
      focusTranslated,
      hasAnyTranslation,
    }
  }, [enabled, focus, progressTranslations, steps])
}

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
  const translated = useTranslatedChecklist(steps, focus)
  const [showOriginal, setShowOriginal] = useState(false)
  const effectiveSteps = showOriginal ? steps : translated.displaySteps
  const effectiveFocus = showOriginal ? translated.originalFocus : translated.displayFocus
  const { total, doneCount, failedStep, activeStep, allCompleted, statusTag } = summarizeChecklist(
    effectiveSteps,
    effectiveFocus,
  )

  const [collapsed, setCollapsed] = useState(allCompleted && !running)
  const [userToggled, setUserToggled] = useState(false)
  const prevHadStepsRef = useRef(total > 0)

  // Only reset manual toggle lock when switching session or starting a brand-new checklist from empty.
  useEffect(() => {
    setUserToggled(false)
    setShowOriginal(false)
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

  const headerTitle = failedStep ? '任务异常' : allCompleted ? '任务已完成' : '任务进度'
  const segWidthClass = total > 12 ? 'w-2' : total > 7 ? 'w-2.5' : 'w-3.5'

  return (
    <section
      role="region"
      aria-label="任务进度清单"
      data-anti-task-checklist={statusTag}
      className={clsx(
        'flex max-w-full flex-col border',
        embedded ? 'w-full rounded-lg' : 'mx-auto mb-1.5 w-fit rounded-xl shadow-[0_-4px_16px_rgba(45,34,22,0.06)]',
        failedStep
          ? 'border-status-danger-line/80 bg-status-danger-soft/25'
          : allCompleted
            ? 'border-status-success-line bg-status-success-soft/35'
            : embedded
              ? 'border-line/65 bg-bg-soft/65 shadow-[inset_0_1px_0_rgba(255,250,232,0.45)]'
              : 'border-accent/35 bg-bg-card',
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-x-3.5 gap-y-1 px-3 py-1.5 text-xs">
        <div className="flex min-w-0 flex-auto items-center gap-2">
          <span
            aria-hidden="true"
            className={clsx(
              'inline-flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-[5px]',
              failedStep
                ? 'bg-status-danger-soft text-status-danger'
                : allCompleted
                  ? 'bg-status-success-soft text-status-success'
                  : 'bg-accent-soft/75 text-accent',
            )}
          >
            {failedStep ? (
              <AlertCircle size={11} />
            ) : allCompleted ? (
              <Flag size={11} />
            ) : (
              <ListChecks size={11} />
            )}
          </span>
          <span className="shrink-0 font-semibold text-ink">{headerTitle}</span>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <div
            data-anti-checklist-bar
            aria-hidden="true"
            className="hidden items-center gap-[3px] sm:inline-flex"
          >
            {translated.items.map((step, idx) => {
              const isDone = step.status === 'done'
              const isInProgress = step.status === 'in_progress'
              const isFailed = step.status === 'failed'
              const isSkipped = step.status === 'skipped'
              return (
                <span
                  key={`${idx}-${step.originalTitle}`}
                  data-anti-checklist-seg={step.status}
                  className={clsx(
                    segWidthClass,
                    'h-[6px] rounded-[2px] transition-colors duration-200',
                    isDone && 'bg-status-success',
                    isFailed && 'bg-status-danger',
                    isSkipped && 'bg-ink-faint/35',
                    isInProgress && running && 'animate-pulse',
                    !isDone && !isFailed && !isSkipped && !isInProgress && 'bg-line/50',
                  )}
                  style={
                    isInProgress
                      ? {
                          backgroundColor: 'rgb(var(--c-accent-rgb) / 0.14)',
                          backgroundImage:
                            'repeating-linear-gradient(-45deg, rgb(var(--c-accent-rgb) / 0.56) 0px, rgb(var(--c-accent-rgb) / 0.56) 2px, transparent 2px, transparent 4.5px)',
                        }
                      : undefined
                  }
                />
              )
            })}
          </div>
          <span
            data-anti-checklist-counter
            className="shrink-0 text-[11px] font-semibold leading-none tabular-nums text-ink-muted"
          >
            {doneCount}/{total}
          </span>
          {translated.hasAnyTranslation && (
            <button
              type="button"
              data-anti-checklist-lang-toggle
              aria-pressed={showOriginal}
              title={showOriginal ? '切换为自动中文译文' : '查看英文原文'}
              onClick={() => setShowOriginal(prev => !prev)}
              className="ga-btn-link inline-flex shrink-0 items-center px-1 py-0.5 text-[11px] text-ink-faint hover:text-ink"
            >
              {showOriginal ? '译文' : '原文'}
            </button>
          )}
          <button
            type="button"
            data-anti-dock-minimize={onMinimize ? 'checklist' : undefined}
            className="ga-btn-link inline-flex shrink-0 items-center gap-0.5 px-1 py-0.5 text-[11px] text-ink-faint hover:text-ink"
            aria-expanded={isExpanded}
            aria-label={onMinimize ? '收起任务进度清单' : (collapsed ? '展开任务进度清单' : '收起任务进度清单')}
            title={onMinimize ? '收起任务进度清单' : undefined}
            onClick={handleToggle}
          >
            {onMinimize ? (
              <span>收起</span>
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
          className={clsx(
            'max-h-48 overflow-y-auto px-3 py-2 text-xs',
            allCompleted
              ? 'border-t border-status-success-line/55'
              : failedStep
                ? 'border-t border-status-danger-line/55'
                : 'border-t border-line/45',
          )}
        >
          {effectiveFocus && (
            <p
              data-anti-checklist-focus
              className="mb-1.5 truncate text-[11px] text-ink-muted"
              title={
                !showOriginal && translated.focusTranslated && translated.originalFocus
                  ? `${effectiveFocus}\n原文：${translated.originalFocus}`
                  : effectiveFocus
              }
            >
              当前焦点：{effectiveFocus}
            </p>
          )}
          <ol className="space-y-1.5" aria-label="任务步骤列表">
            {translated.items.map((step, idx) => {
              const isDone = step.status === 'done'
              const isInProgress = step.status === 'in_progress'
              const isFailed = step.status === 'failed'
              const isSkipped = step.status === 'skipped'
              const shownTitle = showOriginal ? step.originalTitle : step.displayTitle
              return (
                <li
                  key={`${idx}-${step.originalTitle}`}
                  data-anti-checklist-item={step.status}
                  className="flex items-start gap-2 leading-snug"
                >
                  {isDone ? (
                    <span
                      className="mt-0.5 inline-flex h-[15px] w-[15px] shrink-0 items-center justify-center rounded-full bg-status-success/70 text-bg-card"
                      aria-hidden="true"
                    >
                      <Check size={9.5} strokeWidth={2.75} />
                    </span>
                  ) : isInProgress ? (
                    <span
                      className="mt-0.5 inline-flex h-[15px] w-[15px] shrink-0 items-center justify-center rounded-full border-[1.5px] border-accent/80 bg-accent/15"
                      aria-hidden="true"
                    >
                      <span className={clsx('h-1.5 w-1.5 rounded-full bg-accent', running && 'animate-pulse')} />
                    </span>
                  ) : isFailed ? (
                    <span
                      className="mt-0.5 inline-flex h-[15px] w-[15px] shrink-0 items-center justify-center rounded-full bg-status-danger/80 text-bg-card"
                      aria-hidden="true"
                    >
                      <X size={9.5} strokeWidth={2.75} />
                    </span>
                  ) : isSkipped ? (
                    <span
                      className="mt-0.5 inline-flex h-[15px] w-[15px] shrink-0 items-center justify-center rounded-full border border-ink-faint/45 text-ink-faint"
                      aria-hidden="true"
                    >
                      <Minus size={9} strokeWidth={2.4} />
                    </span>
                  ) : (
                    <span
                      className="mt-0.5 inline-block h-[15px] w-[15px] shrink-0 rounded-full border-[1.5px] border-ink-faint/45"
                      aria-hidden="true"
                    />
                  )}
                  <span
                    title={!showOriginal && step.translated ? `原文：${step.originalTitle}` : undefined}
                    className={clsx(
                      'min-w-0 flex-auto break-words text-[12px]',
                      isDone && 'text-ink/80',
                      isInProgress && 'font-semibold text-ink',
                      isFailed && 'font-medium text-status-danger',
                      !isDone && !isInProgress && !isFailed && 'text-ink-faint',
                    )}
                  >
                    {shownTitle}
                  </span>
                </li>
              )
            })}
          </ol>
        </div>
      )}
    </section>
  )
})
