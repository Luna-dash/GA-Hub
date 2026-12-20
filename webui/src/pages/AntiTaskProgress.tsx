import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { ChevronRight } from 'lucide-react'
import clsx from 'clsx'
import { CollapseToLatestButton } from '@/components/CollapseToLatestButton'
import { useConversationCollapse } from '@/components/ConversationCollapse'
import { PathLink } from '@/components/FileCitation'
import { AntiDiffView } from '@/components/AntiDiffView'
import { AntiTaskChecklistDock } from '@/components/AntiTaskChecklistDock'
import { AntiThoughtModeControls, AntiThoughtView, AntiLiveThoughtTicker } from '@/components/AntiThoughtView'
import { useAgyEventStream, usePromotedWaitState } from '@/hooks/useAgyEventStream'
import {
  collectEventsIncremental,
  createEventsAccumulator,
  deriveCompactPhaseState,
  deriveLiveWaitState,
  isRedundantDetail,
  sameChecklist,
  sameCompactPhase,
  sameContextWindow,
  sameLiveWait,
  sameProcessMeta,
  splitDescriptionParagraphs,
  stepLabel,
  stepStatus,
  WAIT_BANNER_SLOW_START_DELAY_MS,
  WAIT_BANNER_TOOL_DELAY_MS,
  type AntiCompactPhaseState,
  type AntiContextWindowState,
  type AntiEvent,
  type AntiLiveWaitState,
  type AntiTaskChecklistState,
  type AntiTaskProgressMeta,
  type AntiTaskStep,
  type EventsAccumulator,
} from '@/utils/agyTaskProgressModel'

export {
  deriveCompactPhaseState,
  deriveLiveWaitState,
  usePromotedWaitState,
  WAIT_BANNER_SLOW_START_DELAY_MS,
  WAIT_BANNER_TOOL_DELAY_MS,
}
export type {
  AntiCompactPhaseState,
  AntiContextWindowState,
  AntiEvent,
  AntiLiveWaitState,
  AntiTaskChecklistState,
  AntiTaskProgressMeta,
  AntiTaskStep,
}

function TerminalOutputPre({ output, active }: { output: string; active: boolean }) {
  const preRef = useRef<HTMLPreElement>(null)
  useEffect(() => {
    if (active && preRef.current) {
      preRef.current.scrollTop = preRef.current.scrollHeight
    }
  }, [active, output])
  return (
    <pre
      ref={preRef}
      data-live-terminal-output={active ? 'streaming' : 'settled'}
      className="mt-1 max-h-40 overflow-auto rounded bg-bg-soft p-2 font-mono text-[11px] text-ink-muted whitespace-pre-wrap break-all"
    >
      {output}
    </pre>
  )
}

export const AntiTaskProgress = memo(function AntiTaskProgress({ active, runKey, loadEvents, streamUrl, fallbackChecklist, processOpen, onProcessOpenChange, hideProcessSummary = false, hideProcessChrome = false, loadEventsWhenClosed = false, checklistExpanded, onChecklistExpandedChange, onBeforeExpand, onProcessMetaChange, onEventsChanged, onApprovalRequested, onStreamEnded, onWaitStateChange, onChecklistChange, onContextChange, onCompactPhaseChange, inlineLiveThought = false, renderBeforeProcess, children }: {
  active: boolean
  runKey: string
  loadEvents: (signal: AbortSignal) => Promise<AntiEvent[]>
  streamUrl?: string
  fallbackChecklist?: AntiTaskChecklistState | null
  processOpen?: boolean
  onProcessOpenChange?: (open: boolean) => void
  hideProcessSummary?: boolean
  hideProcessChrome?: boolean
  loadEventsWhenClosed?: boolean
  checklistExpanded?: boolean
  onChecklistExpandedChange?: (open: boolean) => void
  onBeforeExpand?: () => void
  onProcessMetaChange?: (meta: AntiTaskProgressMeta) => void
  onEventsChanged: () => void
  onApprovalRequested?: () => void
  onStreamEnded?: () => void
  onWaitStateChange?: (wait: AntiLiveWaitState | null) => void
  onChecklistChange?: (checklist: AntiTaskChecklistState | null) => void
  onContextChange?: (ctx: AntiContextWindowState | null) => void
  onCompactPhaseChange?: (phase: AntiCompactPhaseState | null) => void
  inlineLiveThought?: boolean
  renderBeforeProcess?: (
    partial: string,
    progressMessages: string[],
    liveWait: AntiLiveWaitState | null,
    awaitingFirstActivity: boolean,
    hasVisibleSteps: boolean,
  ) => ReactNode
  children?: (
    partial: string,
    progressMessages: string[],
    liveWait: AntiLiveWaitState | null,
    awaitingFirstActivity: boolean,
    hasVisibleSteps: boolean,
    hasVisibleChecklist: boolean,
    liveThoughtTicker: ReactNode,
  ) => ReactNode
}) {
  const [internalOpen, setInternalOpen] = useState(false)
  const isControlledOpen = processOpen !== undefined
  const open = isControlledOpen ? processOpen : internalOpen
  const onProcessOpenChangeRef = useRef(onProcessOpenChange)
  onProcessOpenChangeRef.current = onProcessOpenChange
  const setOpen = useCallback((next: boolean) => {
    if (!isControlledOpen) setInternalOpen(next)
    onProcessOpenChangeRef.current?.(next)
  }, [isControlledOpen])
  const [collapseVersion, setCollapseVersion] = useState(0)
  const detailsRef = useRef<HTMLDetailsElement>(null)
  const latestRef = useRef<HTMLDivElement>(null)
  const collapseProcess = useCallback(() => {
    if (detailsRef.current) detailsRef.current.open = false
    setOpen(false)
    setCollapseVersion(value => value + 1)
  }, [setOpen])
  useEffect(() => {
    if (!hideProcessSummary && detailsRef.current && detailsRef.current.open !== open) {
      detailsRef.current.open = open
    }
  }, [hideProcessSummary, open])
  const conversationManaged = useConversationCollapse(open, collapseProcess)
  useLayoutEffect(() => {
    if (collapseVersion && !conversationManaged) {
      latestRef.current?.scrollIntoView?.({ block: 'nearest', behavior: 'instant' })
    }
  }, [collapseVersion, conversationManaged])
  const [startedLive] = useState(active)
  const [expandedCodeSteps, setExpandedCodeSteps] = useState<Record<number, boolean>>({})
  const [expandedDiffSteps, setExpandedDiffSteps] = useState<Record<number, boolean>>({})
  const prevRunKeyRef = useRef(runKey)
  const lastEventsRef = useRef<AntiEvent[] | undefined>(undefined)
  const lastEmittedChecklistRef = useRef<AntiTaskChecklistState | null>(null)
  const lastEmittedContextRef = useRef<AntiContextWindowState | null>(null)
  const lastEmittedWaitRef = useRef<AntiLiveWaitState | null>(null)
  const lastEmittedCompactPhaseRef = useRef<AntiCompactPhaseState | null>(null)
  const lastEmittedMetaRef = useRef<AntiTaskProgressMeta | null>(null)

  const { streamEvents, streamConnected, clearStreamEvents } = useAgyEventStream({
    active,
    runKey,
    streamUrl,
    onApprovalRequested,
    onStreamEnded,
  })

  useEffect(() => {
    setExpandedCodeSteps({})
    setExpandedDiffSteps({})
    if (prevRunKeyRef.current !== runKey) {
      prevRunKeyRef.current = runKey
      lastEventsRef.current = undefined
      lastEmittedChecklistRef.current = null
      lastEmittedContextRef.current = null
      lastEmittedWaitRef.current = null
      lastEmittedCompactPhaseRef.current = null
      lastEmittedMetaRef.current = null
    }
  }, [runKey])

  const toggleStepCode = useCallback((index: number) => {
    setExpandedCodeSteps(prev => {
      const opening = !prev[index]
      if (opening) onBeforeExpandRef.current?.()
      return { ...prev, [index]: opening }
    })
  }, [])
  const toggleStepDiff = useCallback((index: number) => {
    setExpandedDiffSteps(prev => {
      const opening = !prev[index]
      if (opening) onBeforeExpandRef.current?.()
      return { ...prev, [index]: opening }
    })
  }, [])

  const onEventsChangedRef = useRef(onEventsChanged)
  const onApprovalRequestedRef = useRef(onApprovalRequested)
  const onWaitStateChangeRef = useRef(onWaitStateChange)
  const onChecklistChangeRef = useRef(onChecklistChange)
  const onChecklistExpandedChangeRef = useRef(onChecklistExpandedChange)
  const onBeforeExpandRef = useRef(onBeforeExpand)
  const onContextChangeRef = useRef(onContextChange)
  const onCompactPhaseChangeRef = useRef(onCompactPhaseChange)
  const onProcessMetaChangeRef = useRef(onProcessMetaChange)
  onEventsChangedRef.current = onEventsChanged
  onApprovalRequestedRef.current = onApprovalRequested
  onWaitStateChangeRef.current = onWaitStateChange
  onChecklistChangeRef.current = onChecklistChange
  onChecklistExpandedChangeRef.current = onChecklistExpandedChange
  onBeforeExpandRef.current = onBeforeExpand
  onContextChangeRef.current = onContextChange
  onCompactPhaseChangeRef.current = onCompactPhaseChange
  onProcessMetaChangeRef.current = onProcessMetaChange

  const { data, isPending, isError, refetch } = useQuery({
    queryKey: ['anti-run-events', runKey, active ? 'active' : 'terminal'],
    queryFn: ({ signal }) => loadEvents(signal),
    enabled: active || startedLive || open || loadEventsWhenClosed,
    refetchInterval: active && !streamConnected ? 900 : false,
    staleTime: Infinity,
    placeholderData: keepPreviousData,
    retry: false,
  })
  // When SSE falls back to HTTP polling (which only reads persisted run_events),
  // keep polling approval/live state so pending approval prompts never go blind.
  useEffect(() => {
    if (!active || streamConnected) return
    const timer = window.setInterval(() => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      onApprovalRequestedRef.current?.()
    }, 2500)
    return () => window.clearInterval(timer)
  }, [active, streamConnected])
  if (data && data.length > 0) {
    lastEventsRef.current = data
  }
  // Release transient SSE streamEvents once the run completes and settled history has loaded
  // so completed live turns do not retain duplicate event arrays in JS heap permanently.
  useEffect(() => {
    if (!active && data && data.length > 0 && streamEvents.length > 0) {
      clearStreamEvents()
    }
  }, [active, data, streamEvents.length, clearStreamEvents])
  // Keep streamEvents or last settled events visible across active -> terminal queryKey swap
  // so the timeline never flashes "此轮没有步骤记录" while the final HTTP log is loading.
  const effectiveData = data ?? lastEventsRef.current
  const events = streamEvents.length >= (effectiveData?.length ?? 0) && streamEvents.length > 0
    ? streamEvents
    : effectiveData
  useEffect(() => {
    if (active) onEventsChangedRef.current()
  }, [events, active])
  const eventsAccRef = useRef<EventsAccumulator | null>(null)
  if (eventsAccRef.current === null) {
    eventsAccRef.current = createEventsAccumulator()
  }
  const { steps, partial, progressMessages, checklist, contextWindow } = useMemo(
    () => collectEventsIncremental(eventsAccRef.current!, events),
    [events],
  )
  const visibleSteps = useMemo(
    () => steps.filter(step => step.tool !== 'agy_wait' && step.tool !== 'compact_phase'),
    [steps],
  )
  const hasVisibleSteps = visibleSteps.length > 0
  const latest = visibleSteps.at(-1)
  const effectiveChecklist = checklist ?? ((!isPending && data !== undefined) ? null : (fallbackChecklist ?? null))
  const hasVisibleChecklist = Boolean(effectiveChecklist && effectiveChecklist.steps.length > 0)
  const isChecklistControlled = checklistExpanded !== undefined
  const showChecklistSection = hasVisibleChecklist && (!isChecklistControlled || Boolean(checklistExpanded))
  useEffect(() => {
    const next = hasVisibleChecklist && effectiveChecklist ? effectiveChecklist : null
    if (!sameChecklist(lastEmittedChecklistRef.current, next)) {
      lastEmittedChecklistRef.current = next
      onChecklistChangeRef.current?.(next)
    }
  }, [effectiveChecklist, hasVisibleChecklist])
  const stepsLoaded = Boolean(!isPending && (data !== undefined || lastEventsRef.current !== undefined))
  useEffect(() => {
    if (!active) {
      lastEmittedContextRef.current = null
      return
    }
    if (contextWindow && !sameContextWindow(lastEmittedContextRef.current, contextWindow)) {
      lastEmittedContextRef.current = contextWindow
      onContextChangeRef.current?.(contextWindow)
    }
  }, [active, contextWindow])
  const rawLiveWait = useMemo(() => (active ? deriveLiveWaitState(steps) : null), [active, steps])
  useEffect(() => {
    if (!sameLiveWait(lastEmittedWaitRef.current, rawLiveWait)) {
      lastEmittedWaitRef.current = rawLiveWait
      onWaitStateChangeRef.current?.(rawLiveWait)
    }
  }, [rawLiveWait])
  const compactPhase = useMemo(() => (active ? deriveCompactPhaseState(steps) : null), [active, steps])
  useEffect(() => {
    if (!sameCompactPhase(lastEmittedCompactPhaseRef.current, compactPhase)) {
      lastEmittedCompactPhaseRef.current = compactPhase
      onCompactPhaseChangeRef.current?.(compactPhase)
    }
  }, [compactPhase])
  const promotedLiveWait = usePromotedWaitState(rawLiveWait)
  const foregroundLiveWait = useMemo(
    () => (promotedLiveWait ? { ...promotedLiveWait, promoteAfterMs: 0 } : null),
    [promotedLiveWait],
  )
  const awaitingFirstActivity = Boolean(
    active
    && (!isPending || streamEvents.length > 0)
    && steps.length === 0
    && !partial.trim()
    && progressMessages.length === 0,
  )

  useEffect(() => {
    const nextMeta: AntiTaskProgressMeta = {
      stepCount: visibleSteps.length,
      loaded: stepsLoaded,
      isError,
      liveProgressCount: progressMessages.length,
    }
    if (!sameProcessMeta(lastEmittedMetaRef.current, nextMeta)) {
      lastEmittedMetaRef.current = nextMeta
      onProcessMetaChangeRef.current?.(nextMeta)
    }
  }, [visibleSteps.length, stepsLoaded, isError, progressMessages.length])

  const stepsBody = open ? (
    <>
      {isError && <p role="alert">执行记录加载失败。<button type="button" className="ga-btn-link ml-2" onClick={() => void refetch()}>重试</button></p>}
      {visibleSteps.length > 0 ? <ol className="space-y-2" aria-label="任务步骤">
        {visibleSteps.map(step => {
          const label = stepLabel(step)
          const isNotice = step.tool === 'runtime_notice'
          const isSteer = step.kind === 'user_steer'
          const isLiveOutput = step.state === 'ACTIVE' && Boolean(step.output)
          const hasCodeBlock = Boolean(step.command || step.output)
          const codeOpen = Boolean(expandedCodeSteps[step.index])
          const hasDiffPreview = Boolean(step.diff || step.diff_omitted)
          const diffOpen = Boolean(expandedDiffSteps[step.index])
          const showDetail = Boolean(
            step.detail
            && !(step.image_path && step.detail === step.image_path)
            && (isNotice || (!step.command && !isRedundantDetail(label, step.detail))),
          )
          const descriptionParagraphs = step.description ? splitDescriptionParagraphs(step.description) : []
          return <li
            key={step.index}
            data-step-kind={step.kind}
            className={clsx(
              'pl-2.5 [overflow-wrap:anywhere]',
              isSteer ? 'rounded-r-lg border-l-2 border-accent bg-accent-soft/25 py-1 pr-2' : 'border-l-2 border-accent/25',
            )}
          >
            <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
              {hasCodeBlock && (
                <button
                  type="button"
                  data-step-code-toggle
                  aria-expanded={codeOpen}
                  aria-label={codeOpen ? `收起${label}代码框` : `展开${label}代码框`}
                  title={codeOpen ? '收起代码框' : '展开代码框'}
                  onClick={() => toggleStepCode(step.index)}
                  className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded text-ink-faint transition-colors hover:bg-bg-soft hover:text-ink"
                >
                  <ChevronRight
                    size={12}
                    className={clsx('transition-transform duration-150', codeOpen && 'rotate-90')}
                    aria-hidden="true"
                  />
                </button>
              )}
              <span className="font-medium text-ink" title={step.command || step.detail || step.tool || undefined}>{label}</span>
              {step.state && <span>{stepStatus(step.state)}</span>}
              {isLiveOutput && (
                <span className="rounded bg-accent-soft px-1.5 py-0.5 text-[10px] font-medium text-accent">
                  实时输出
                </span>
              )}
              {hasDiffPreview && (
                <button
                  type="button"
                  data-step-diff-toggle
                  aria-expanded={diffOpen}
                  onClick={() => toggleStepDiff(step.index)}
                  className="rounded border border-line/70 bg-bg-soft px-1.5 py-0.5 text-[10px] font-medium text-ink-muted transition-colors hover:border-accent/45 hover:text-ink"
                >
                  {diffOpen ? '收起 Diff' : '查看 Diff'}
                </button>
              )}
              {typeof step.exit_code === 'number' && <span className={step.exit_code === 0 ? 'text-status-success' : 'text-status-danger'}>exit {step.exit_code}</span>}
              {typeof step.duration_seconds === 'number' && <span>{step.duration_seconds.toLocaleString(undefined, { maximumFractionDigits: 2 })} 秒</span>}
              {step.kind === 'thought' && step.description && <AntiThoughtModeControls text={step.description} />}
            </div>
            {codeOpen && step.command && (
              <div data-step-command className="mt-1 rounded bg-bg-soft px-2 py-1 font-mono text-[11px] text-ink">
                {step.cwd && (
                  <div data-step-cwd className="mb-0.5 truncate text-[10px] text-ink-faint" title={step.cwd}>
                    cwd: {step.cwd}
                  </div>
                )}
                <div>{step.command}</div>
              </div>
            )}
            {showDetail && !isSteer && (
              <div
                data-step-detail
                className={clsx('mt-0.5 text-[11px]', isNotice ? 'text-status-warning' : 'text-ink-muted')}
              >
                {step.detail}
              </div>
            )}
            {step.image_path && (
              <div
                data-step-image-path
                className="mt-0.5 font-mono text-[11px] text-ink-muted"
              >
                图片路径：<PathLink path={step.image_path} display={step.image_path} />
              </div>
            )}
            {step.kind === 'thought' ? (
              step.description && (
                <AntiThoughtView
                  description={step.description}
                  active={step.state === 'ACTIVE'}
                  summary={step.thought_summary}
                />
              )
            ) : descriptionParagraphs.length > 0 && (
              <div
                data-step-description
                className="mt-1 space-y-1 leading-relaxed text-ink"
              >
                {descriptionParagraphs.map((paragraph, idx) => (
                  <p key={idx} className="whitespace-pre-wrap">{paragraph}</p>
                ))}
              </div>
            )}
            {diffOpen && step.diff && (
              <div data-step-diff className="mt-1">
                <AntiDiffView diff={step.diff} maxHeightClass="max-h-56" />
              </div>
            )}
            {diffOpen && !step.diff && step.diff_omitted && (
              <p data-step-diff-omitted className="mt-1 text-[11px] italic text-ink-faint">
                修改内容过大或被截断，已省略 Diff 预览。
              </p>
            )}
            {codeOpen && step.output && (
              <TerminalOutputPre output={step.output} active={isLiveOutput} />
            )}
          </li>
        })}
      </ol> : !isError && <p>{isPending ? '正在加载执行记录…' : active ? '等待步骤事件…' : '此轮没有执行记录。'}</p>}
    </>
  ) : null

  const liveThoughtTicker = active ? <AntiLiveThoughtTicker steps={steps} active={active} /> : null
  const checklistNode = showChecklistSection && effectiveChecklist ? (
    <div className={active ? 'mt-2.5' : 'mb-2.5'}>
      <AntiTaskChecklistDock
        steps={effectiveChecklist.steps}
        focus={effectiveChecklist.focus}
        running={active}
        sessionKey={runKey}
        embedded
        onMinimize={isChecklistControlled ? () => onChecklistExpandedChangeRef.current?.(false) : undefined}
      />
    </div>
  ) : null

  if (hideProcessChrome) {
    return children
      ? <>{children(partial, progressMessages, foregroundLiveWait, awaitingFirstActivity, hasVisibleSteps, showChecklistSection, null)}</>
      : null
  }

  return <>
    {renderBeforeProcess?.(partial, progressMessages, foregroundLiveWait, awaitingFirstActivity, hasVisibleSteps)}
    {hideProcessSummary ? (
      open && (
        <section
          data-anti-process-panel
          aria-label="执行记录"
          className="mb-2.5 rounded-lg border border-line/65 bg-bg-soft/55 px-3 py-2 text-xs text-ink-muted shadow-[inset_0_1px_0_rgba(255,250,232,0.45)]"
        >
          <div className="mb-1.5 flex items-center justify-between gap-2 text-[11px] font-medium text-ink-faint">
            <span className="inline-flex items-center gap-1.5">
              <span>执行记录</span>
              {visibleSteps.length > 0 && <span className="tabular-nums">· 共 {visibleSteps.length} 步</span>}
            </span>
            <button
              type="button"
              onClick={collapseProcess}
              className="ga-btn-link text-[11px] text-ink-faint hover:text-ink"
            >
              收起
            </button>
          </div>
          <div className="space-y-2">{stepsBody}</div>
        </section>
      )
    ) : (
      <details
        ref={detailsRef}
        className="group mb-2.5 text-xs text-ink-muted"
        onToggle={event => {
          if (event.currentTarget.open) onBeforeExpandRef.current?.()
          setOpen(event.currentTarget.open)
        }}
      >
        <summary className="flex cursor-pointer list-none items-center gap-2 rounded-md border border-line bg-bg-soft px-3 py-2 text-left text-xs font-medium text-ink-muted transition-colors hover:bg-bg-card hover:text-ink [&::-webkit-details-marker]:hidden">
          <ChevronRight size={13} className="shrink-0 text-ink-faint transition-transform duration-150 group-open:rotate-90" aria-hidden="true" />
          <span className="shrink-0 whitespace-nowrap">{open ? '收起执行记录' : '查看执行记录'}</span>
          {active && <span className="min-w-0 truncate font-normal text-ink-faint">· {latest ? stepLabel(latest) : foregroundLiveWait ? foregroundLiveWait.title : '等待步骤事件…'}</span>}
          {visibleSteps.length > 0 && <span className="ml-auto shrink-0 whitespace-nowrap tabular-nums text-ink-faint">共 {visibleSteps.length} 步</span>}
          {active && <span aria-label="正在输出" className={clsx('h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-accent', visibleSteps.length === 0 && 'ml-auto')} />}
        </summary>
        {open && <div className="mt-1.5 space-y-2 px-1 py-1">{stepsBody}</div>}
      </details>
    )}
    {!conversationManaged && open && <CollapseToLatestButton onClick={collapseProcess} />}
    <div ref={latestRef} data-transcript-latest />
    {!active && checklistNode}
    {children?.(partial, progressMessages, foregroundLiveWait, awaitingFirstActivity, hasVisibleSteps, showChecklistSection, liveThoughtTicker)}
    {!inlineLiveThought && liveThoughtTicker}
    {active && checklistNode}
  </>
})
