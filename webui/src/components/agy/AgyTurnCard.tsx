import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import clsx from 'clsx'
import { AlertCircle, AlertTriangle, ArrowRight, Check, ChevronDown, Flag, ListChecks, ListTree, MessageSquareText, Minimize2, Play, RefreshCw, ShieldAlert, Snowflake } from 'lucide-react'
import { antiApi, type AntiApprovalPrompt, type AntiArtifactItem, type AntiQueuedPromptItem } from '@/api/client'
import { Square } from '@/components/ActionIcons'
import { chatFontPercent } from '@/utils/chatAppearance'
import { AntiTaskProgress, type AntiCompactPhaseState, type AntiContextWindowState, type AntiEvent, type AntiLiveWaitState, type AntiTaskChecklistState, type AntiTaskProgressMeta } from '@/pages/AntiTaskProgress'
import { FinalConclusionDivider } from '@/components/ChatLayout'
import { useConversationCollapse } from '@/components/ConversationCollapse'
import { bubbleTone } from '@/components/bubbleTone'
import { AntiArtifactBar } from '@/components/AntiArtifactBar'
import { AntiSubagentStrip, type AntiSubagentStripProps } from '@/components/AntiSubagentStrip'
import { summarizeChecklist, useTranslatedChecklist } from '@/components/AntiTaskChecklistDock'
import { AntiIcon } from '@/components/AntiMark'
import { MessageContent } from '@/components/MessageContent'
import { FileLinkContext, FileTransferConclusion } from '@/components/FileCitation'
import { UserAttachments } from '@/components/MessageBubble'
import { UserPromptContent } from '@/components/UserPromptContent'
import { ReplyActions } from '@/components/ReplyActions'
import { resolveApiUrl } from '@/runtime/runtimeConfig'
import { formatRunUsage, mergeAntiRunUsage } from '@/utils/antiUsage'
import {
  active,
  EMPTY_ARTIFACTS,
  extractCompactFocusInstruction,
  formatCompactContextDelta,
  formatDuration,
  formatRunStatusLabel,
  formatRunTime,
  isCancelledStatus,
  isManualCompactRun,
  isThresholdPreAutoCompactRun,
  parseIsoMs,
  permissionLabels,
  resolveBannerPlacement,
  toUserAttachments,
  type AutoCompactDraftHint,
  type Run,
} from '@/utils/agyChatModel'
import {
  AgyLiveWaitBanner,
  AgyPostCompactLiveStrip,
  CompactLiveStatusLine,
  LiveRunElapsed,
} from '@/components/agy/AgyStatusWidgets'

export const AgyTurnCard = memo(function AgyTurnCard({
  sid,
  project,
  run,
  preCompact,
  postCompact,
  hostedQueuedPrompt,
  autoCompactDraftHint,
  liveRun,
  livePostCompact,
  runIndex,
  runModelLabel,
  preCompactModelLabel,
  postCompactModelLabel,
  fontScale,
  messageFontStyle,
  antiFileLinkContext,
  antiTransferContext,
  fallbackChecklist,
  subagentPill,
  canRetryTurn,
  continuePending = false,
  cancelPending = false,
  contextUsedHint,
  onRetryTurn,
  onRetryCompactRun,
  onCancelCompactRun,
  onContinueAfterPreCompact,
  onRemoveHostedQueueItem,
  onEventsChanged,
  onTurnApprovalRequested,
  onTurnStreamEnded,
  onWaitStateChange,
  onContextChange,
  onBeforeExpand,
  onJumpToApproval,
}: {
  sid: string
  project: string
  run: Run
  preCompact?: Run
  postCompact?: Run
  hostedQueuedPrompt?: AntiQueuedPromptItem
  autoCompactDraftHint?: AutoCompactDraftHint | null
  liveRun?: Run
  livePostCompact?: Run
  runIndex: number
  runModelLabel: string | null
  preCompactModelLabel?: string | null
  postCompactModelLabel?: string | null
  fontScale: number
  messageFontStyle: CSSProperties
  antiFileLinkContext: { sessionId: string; projectPath: string; project: string; engine: 'anti' }
  antiTransferContext: { engine: 'anti'; sessionId: string; project: string }
  fallbackChecklist: AntiTaskChecklistState | null
  subagentPill?: AntiSubagentStripProps | null
  canRetryTurn: boolean
  continuePending?: boolean
  cancelPending?: boolean
  contextUsedHint?: number | null
  onRetryTurn: (displayRun: Run) => void
  onRetryCompactRun?: (displayRun: Run) => void
  onCancelCompactRun?: (rid: string) => void
  onContinueAfterPreCompact?: (queuedItem: AntiQueuedPromptItem) => void
  onRemoveHostedQueueItem?: (queuedItemId: string) => void
  onEventsChanged: () => void
  onTurnApprovalRequested: (rid: string) => void
  onTurnStreamEnded: (rid: string) => void
  onWaitStateChange?: (wait: AntiLiveWaitState | null) => void
  onContextChange?: (ctx: AntiContextWindowState | null) => void
  onBeforeExpand?: () => void
  onJumpToApproval: (approvalId: string) => void
}) {
  const displayRun = liveRun ?? run
  const isRunActive = active(displayRun)
  const isPreCompactOnly = Boolean(preCompact && preCompact.id === displayRun.id)
  const isPostCompactOnly = Boolean(postCompact && postCompact.id === displayRun.id)
  const isManualCompact = !isPreCompactOnly && !isPostCompactOnly && isManualCompactRun(displayRun)
  const isDedicatedCompactCard = isManualCompact || isPreCompactOnly || isPostCompactOnly
  const effectivePreCompact = isPreCompactOnly ? displayRun : preCompact
  const effectivePostCompact = isPostCompactOnly ? displayRun : (livePostCompact ?? postCompact)
  const isPostCompactActive = Boolean(effectivePostCompact && !isPostCompactOnly && active(effectivePostCompact))
  const [processOpen, setProcessOpen] = useState(false)
  const [processMeta, setProcessMeta] = useState<AntiTaskProgressMeta>({
    stepCount: 0,
    loaded: false,
    isError: false,
    liveProgressCount: 0,
  })
  const [progressExpanded, setProgressExpanded] = useState(isRunActive)
  const [checklistState, setChecklistState] = useState<AntiTaskChecklistState | null>(() => fallbackChecklist ?? null)
  const [checklistExpanded, setChecklistExpanded] = useState(isRunActive)
  const [compactInlineExpanded, setCompactInlineExpanded] = useState(false)
  const [compactSummaryOpen, setCompactSummaryOpen] = useState(false)
  const [compactPhase, setCompactPhase] = useState<AntiCompactPhaseState | null>(null)
  const userToggledProgressRef = useRef(false)
  const userToggledChecklistRef = useRef(false)
  useEffect(() => {
    if (isRunActive) {
      setProgressExpanded(true)
      setChecklistExpanded(true)
    } else {
      if (!userToggledProgressRef.current) setProgressExpanded(false)
      if (!userToggledChecklistRef.current) setChecklistExpanded(false)
    }
  }, [isRunActive])
  const collapseProgress = useCallback(() => {
    userToggledProgressRef.current = true
    setProgressExpanded(false)
  }, [])
  const collapseChecklist = useCallback(() => {
    userToggledChecklistRef.current = true
    setChecklistExpanded(false)
  }, [])
  const checklistSteps = checklistState?.steps ?? []
  const translatedChecklist = useTranslatedChecklist(checklistSteps, checklistState?.focus)
  const checklistSummary = useMemo(
    () => summarizeChecklist(translatedChecklist.displaySteps, translatedChecklist.displayFocus),
    [translatedChecklist.displayFocus, translatedChecklist.displaySteps],
  )
  const persistedProgressCount = displayRun.progress_messages?.length ?? 0
  const headerProgressCount = persistedProgressCount > 0 ? persistedProgressCount : processMeta.liveProgressCount
  const hasPersistedFinalAnswer = !isRunActive && displayRun.status === 'success' && Boolean((displayRun.answer ?? '').trim())
  const needsEventFallback = !isRunActive && displayRun.status !== 'success' && persistedProgressCount === 0 && !(displayRun.answer ?? '').trim()
  const showProcessPill = !isRunActive && (processOpen || !processMeta.loaded || processMeta.stepCount > 0 || processMeta.isError)
  const showChecklistPill = checklistSteps.length > 0
  const showProgressPill = hasPersistedFinalAnswer && headerProgressCount > 0
  const hasHeaderPills = Boolean(subagentPill || showProcessPill || showChecklistPill || showProgressPill)
  useConversationCollapse(showProgressPill && progressExpanded, collapseProgress)
  useConversationCollapse(showChecklistPill && checklistExpanded, collapseChecklist)
  const hintForThisPreCompact = isPreCompactOnly && autoCompactDraftHint?.runId === displayRun.id
    ? autoCompactDraftHint
    : null
  const displayUserPrompt = isPreCompactOnly
    ? (hostedQueuedPrompt?.prompt ?? hintForThisPreCompact?.prompt ?? '')
    : isPostCompactOnly
      ? ''
      : displayRun.prompt
  const rawAttachmentList = isPreCompactOnly
    ? (hostedQueuedPrompt?.attachments ?? hintForThisPreCompact?.attachments)
    : isPostCompactOnly
      ? undefined
      : (displayRun.attachments?.length ? displayRun.attachments : run.attachments)
  const rawReferenceList = isPreCompactOnly
    ? (hostedQueuedPrompt?.references ?? hintForThisPreCompact?.references)
    : isPostCompactOnly
      ? undefined
      : (displayRun.references?.length ? displayRun.references : run.references)
  const rawAttachmentSourceId = isPreCompactOnly
    ? (hostedQueuedPrompt?.id ?? run.id)
    : run.id
  const userAttachments = useMemo(
    () => toUserAttachments(rawAttachmentSourceId, rawAttachmentList, rawReferenceList),
    [rawAttachmentList, rawReferenceList, rawAttachmentSourceId],
  )
  const approval: AntiApprovalPrompt | null | undefined = liveRun?.approval ?? run.approval
  const startedMs = parseIsoMs(displayRun.started_at)
  const finishedMs = parseIsoMs(displayRun.finished_at)
  const preCompactStartedMs = effectivePreCompact ? parseIsoMs(effectivePreCompact.started_at) : null
  const preCompactFinishedMs = effectivePreCompact ? parseIsoMs(effectivePreCompact.finished_at) : null
  const preCompactDurationMs = (!isPreCompactOnly && preCompactStartedMs !== null && preCompactFinishedMs !== null)
    ? Math.max(0, preCompactFinishedMs - preCompactStartedMs)
    : 0
  const postCompactStartedMs = effectivePostCompact ? parseIsoMs(effectivePostCompact.started_at) : null
  const userStartMs = preCompactStartedMs ?? startedMs
  const userTimeLabel = formatRunTime(userStartMs)
  const assistantTimeLabel = formatRunTime(finishedMs ?? startedMs)
  const liveStartedMs = startedMs !== null ? startedMs - preCompactDurationMs : null
  const durationNode = startedMs !== null
    ? (isRunActive && liveStartedMs !== null
      ? <LiveRunElapsed startedMs={liveStartedMs} />
      : finishedMs !== null
        ? `用时 ${formatDuration(Math.max(0, finishedMs - startedMs) + preCompactDurationMs)}`
        : null)
    : null
  const policyLabel = displayRun.mode === 'accept-edits'
    ? (permissionLabels[displayRun.permission_mode] ?? displayRun.permission_mode)
    : 'Plan'
  const pairedCompletedPreCompact = effectivePreCompact && !isPreCompactOnly && !active(effectivePreCompact)
    ? effectivePreCompact
    : null
  const pairedCompletedPostCompact = effectivePostCompact && !isPostCompactOnly && !active(effectivePostCompact)
    ? effectivePostCompact
    : null
  const mergedUsage = useMemo(() => {
    if (!pairedCompletedPreCompact && !pairedCompletedPostCompact) return displayRun.usage
    return mergeAntiRunUsage([
      pairedCompletedPreCompact
        ? {
            usage: pairedCompletedPreCompact.usage,
            model: pairedCompletedPreCompact.effective_model || pairedCompletedPreCompact.model,
            displayName: preCompactModelLabel,
            role: 'compaction',
          }
        : null,
      {
        usage: displayRun.usage,
        model: displayRun.effective_model || displayRun.model,
        displayName: runModelLabel,
        role: 'model',
      },
      pairedCompletedPostCompact
        ? {
            usage: pairedCompletedPostCompact.usage,
            model: pairedCompletedPostCompact.effective_model || pairedCompletedPostCompact.model,
            displayName: postCompactModelLabel,
            role: 'compaction',
          }
        : null,
    ])
  }, [
    displayRun.effective_model,
    displayRun.model,
    displayRun.usage,
    pairedCompletedPostCompact,
    pairedCompletedPreCompact,
    postCompactModelLabel,
    preCompactModelLabel,
    runModelLabel,
  ])
  const usageInfo = formatRunUsage(mergedUsage)
  const completedCompactItems = useMemo(() => {
    const items: Array<{
      run: Run
      succeeded: boolean
      statusLabel: string
      inlineText: string
      usageTitle?: string
    }> = []
    const pushItem = (compactRun: Run, kind: 'pre' | 'post', modelLabel?: string | null) => {
      const succeeded = compactRun.status === 'success'
      const cancelled = isCancelledStatus(compactRun.status)
      const isThresholdPre = kind === 'pre' && isThresholdPreAutoCompactRun(compactRun)
      const baseLabel = kind === 'post'
        ? '后压缩'
        : isThresholdPre
          ? '阈值预压缩'
          : '预压缩'
      const statusLabel = succeeded
        ? baseLabel
        : kind === 'pre'
          ? `${baseLabel}未成功(已直发)`
          : cancelled
            ? `${baseLabel}已取消`
            : `${baseLabel}未成功`
      const sMs = parseIsoMs(compactRun.started_at)
      const fMs = parseIsoMs(compactRun.finished_at)
      const elapsedText = sMs !== null && fMs !== null ? formatDuration(Math.max(0, fMs - sMs)) : null
      const formattedUsage = formatRunUsage(compactRun.usage)
      const compactDelta = succeeded ? formatCompactContextDelta(compactRun.usage) : null
      const errSnippet = !succeeded && !cancelled
        ? (compactRun.error_detail || compactRun.error || '').trim()
        : ''
      const segments = [
        modelLabel ? `${statusLabel} ${modelLabel}` : statusLabel,
        compactDelta?.text ?? null,
        elapsedText,
        formattedUsage?.text ?? null,
        errSnippet || null,
      ].filter(Boolean)
      items.push({
        run: compactRun,
        succeeded,
        statusLabel,
        inlineText: segments.join(' · '),
        usageTitle: formattedUsage?.title,
      })
    }
    if (pairedCompletedPreCompact) pushItem(pairedCompletedPreCompact, 'pre', preCompactModelLabel)
    if (pairedCompletedPostCompact) pushItem(pairedCompletedPostCompact, 'post', postCompactModelLabel)
    return items
  }, [pairedCompletedPostCompact, pairedCompletedPreCompact, postCompactModelLabel, preCompactModelLabel])
  const anyCompactFailed = completedCompactItems.some(item => !item.succeeded)
  const compactToggleTitle = completedCompactItems.length > 0
    ? `${completedCompactItems.map(item => item.statusLabel).join(' / ')}（点击${compactInlineExpanded ? '收起' : '展开'}压缩消耗）`
    : ''
  const timeAndDurationNode = (assistantTimeLabel || durationNode)
    ? <>{assistantTimeLabel}{assistantTimeLabel && durationNode ? ' · ' : ''}{durationNode}</>
    : null
  const metaParts = [
    timeAndDurationNode,
    runModelLabel,
    policyLabel,
  ].filter(Boolean)
  const isSubagentWakeup = Boolean(displayRun.operation?.startsWith('subagent_wakeup'))
  const showUserRow = isPreCompactOnly
    ? (Boolean(displayUserPrompt) || userAttachments.length > 0)
    : isPostCompactOnly
      ? false
      : (!isSubagentWakeup || Boolean(displayUserPrompt) || userAttachments.length > 0)
  const loadEvents = useCallback(
    (signal: AbortSignal) => antiApi.runEvents<AntiEvent[]>(sid, run.id, signal),
    [sid, run.id],
  )
  const handleApprovalRequested = useCallback(
    () => onTurnApprovalRequested(run.id),
    [onTurnApprovalRequested, run.id],
  )
  const handleStreamEnded = useCallback(
    () => onTurnStreamEnded(run.id),
    [onTurnStreamEnded, run.id],
  )
  const artifacts = displayRun.artifacts && displayRun.artifacts.length > 0
    ? displayRun.artifacts
    : EMPTY_ARTIFACTS

  if (isDedicatedCompactCard) {
    const compactDelta = displayRun.status === 'success' ? formatCompactContextDelta(displayRun.usage) : null
    const compactUsage = formatRunUsage(displayRun.usage)
    const compactElapsedText = !isRunActive && startedMs !== null && finishedMs !== null
      ? `用时 ${formatDuration(Math.max(0, finishedMs - startedMs))}`
      : null
    const compactCancelled = isCancelledStatus(displayRun.status)
    const compactSucceeded = !isRunActive && displayRun.status === 'success'
    const compactFailed = !isRunActive && !compactSucceeded && !compactCancelled
    const compactAnswer = !isRunActive ? (displayRun.answer ?? '').trim() : ''
    const compactStateAttr = isRunActive ? 'active' : compactSucceeded ? 'success' : compactCancelled ? 'cancelled' : 'error'

    if (isManualCompact) {
      const focusInstruction = extractCompactFocusInstruction(displayRun.prompt)
      const sourceBadge = displayRun.operation === 'compact' || displayRun.operation?.startsWith('compact_')
        ? '手动按钮'
        : '/compact'
      const manualTitle = isRunActive
        ? '正在压缩上下文'
        : compactSucceeded
          ? '上下文已压缩'
          : compactCancelled
            ? '上下文压缩已取消'
            : displayRun.status === 'timeout'
              ? '上下文压缩超时'
              : '上下文压缩未完成'
      const footerBits = [assistantTimeLabel, compactElapsedText].filter(Boolean).join(' · ')
      return (
        <article className="space-y-1.5" data-anti-turn={runIndex}>
          <div
            data-anti-compact-card="manual"
            data-anti-compact-state={compactStateAttr}
            className={clsx(
              'w-full rounded-xl border px-3.5 py-2.5 text-xs transition-colors',
              isRunActive
                ? 'border-accent/35 bg-accent-soft/20 text-ink shadow-[0_1px_4px_rgba(45,34,22,0.06)]'
                : compactSucceeded
                  ? 'border-line/70 bg-bg-soft/65 text-ink'
                  : 'border-status-warning-line/70 bg-status-warning-soft/45 text-ink',
            )}
          >
            {isRunActive && (
              <AntiTaskProgress
                active
                hideProcessChrome
                loadEvents={loadEvents}
                streamUrl={resolveApiUrl(`/api/anti/sessions/${sid}/runs/${run.id}/events/stream`)}
                runKey={`${sid}/${run.id}`}
                onEventsChanged={onEventsChanged}
                onApprovalRequested={handleApprovalRequested}
                onStreamEnded={handleStreamEnded}
                onContextChange={onContextChange}
                onCompactPhaseChange={setCompactPhase}
              />
            )}
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="inline-flex items-center gap-1.5 font-medium">
                {isRunActive ? (
                  <Minimize2 size={13} className="shrink-0 animate-pulse text-accent" aria-hidden="true" />
                ) : compactSucceeded ? (
                  <Check size={13} className="shrink-0 text-status-success" aria-hidden="true" />
                ) : compactCancelled ? (
                  <Square size={10} className="shrink-0 fill-current text-status-warning" aria-hidden="true" />
                ) : (
                  <AlertTriangle size={13} className="shrink-0 text-status-warning" aria-hidden="true" />
                )}
                <span>{manualTitle}</span>
              </span>
              <span className="rounded bg-bg-panel/85 px-1.5 py-0.5 font-mono text-[10px] leading-none text-ink-faint">
                {sourceBadge}
              </span>
              {runModelLabel && (
                <span className="text-[11px] text-ink-muted">{runModelLabel}</span>
              )}
              {compactDelta && (
                <span
                  data-anti-compact-delta
                  className="rounded-full bg-status-success-soft/80 px-2 py-0.5 text-[11px] font-medium tabular-nums text-status-success"
                >
                  {compactDelta.text}
                </span>
              )}
              <div className="ml-auto flex shrink-0 flex-wrap items-center gap-x-2 gap-y-1 text-[11px] tabular-nums text-ink-faint">
                {isRunActive && startedMs !== null && (
                  <span className="font-mono text-[11px] text-ink-muted">
                    <LiveRunElapsed startedMs={startedMs} />
                  </span>
                )}
                {isRunActive && onCancelCompactRun && (
                  <button
                    type="button"
                    data-anti-compact-stop
                    disabled={cancelPending}
                    onClick={() => onCancelCompactRun(displayRun.id)}
                    className="ga-btn-sm rounded px-2 py-0.5 text-[11px] text-ink-muted hover:text-status-warning disabled:opacity-45"
                  >
                    停止压缩
                  </button>
                )}
                {!isRunActive && footerBits && <span>{footerBits}</span>}
                {!isRunActive && compactUsage && (
                  <span data-anti-run-usage title={compactUsage.title} className="cursor-help">
                    {compactUsage.text}
                  </span>
                )}
                {!isRunActive && !compactSucceeded && canRetryTurn && onRetryCompactRun && (
                  <button
                    type="button"
                    data-anti-compact-retry
                    onClick={() => onRetryCompactRun(displayRun)}
                    className="ga-btn-link inline-flex items-center gap-1 text-[11px] font-medium text-accent"
                  >
                    <RefreshCw size={11} aria-hidden="true" />
                    <span>重新压缩</span>
                  </button>
                )}
              </div>
            </div>
            {focusInstruction && (
              <p data-anti-compact-focus className="mt-1 text-[11px] text-ink-muted">
                聚焦要求：{focusInstruction}
              </p>
            )}
            {isRunActive && (
              <CompactLiveStatusLine
                phase={compactPhase}
                startedMs={startedMs}
                contextUsed={contextUsedHint}
              />
            )}
            {compactFailed && (displayRun.error || displayRun.error_detail) && (
              <p role="status" className="mt-1.5 text-[11px] text-status-warning">
                {displayRun.error || formatRunStatusLabel(displayRun.status)}
                {displayRun.error_detail && <span className="mt-0.5 block text-ink-muted">{displayRun.error_detail}</span>}
              </p>
            )}
            {displayRun.fallback_notice && (
              <p data-anti-fallback-notice role="status" className="mt-1.5 text-[11px] text-status-warning">
                {displayRun.fallback_notice}
              </p>
            )}
            {compactAnswer && (
              <div className="mt-1.5 border-t border-line/50 pt-1.5">
                <button
                  type="button"
                  data-anti-compact-summary-toggle
                  aria-expanded={compactSummaryOpen}
                  onClick={() => setCompactSummaryOpen(prev => !prev)}
                  className="ga-btn-link inline-flex items-center gap-1 text-[11px] text-ink-muted hover:text-ink"
                >
                  <ChevronDown
                    size={11}
                    aria-hidden="true"
                    className={clsx('transition-transform duration-150', compactSummaryOpen && 'rotate-180')}
                  />
                  <span>{compactSummaryOpen ? '收起压缩说明' : '查看压缩说明'}</span>
                </button>
                {compactSummaryOpen && (
                  <div className="mt-1.5 text-xs text-ink-muted" style={messageFontStyle}>
                    <MessageContent format="markdown" content={compactAnswer} cache />
                  </div>
                )}
              </div>
            )}
          </div>
        </article>
      )
    }

    if (isPreCompactOnly) {
      const isThresholdPre = isThresholdPreAutoCompactRun(displayRun)
      return (
        <article className="space-y-2" data-anti-turn={runIndex}>
          {showUserRow && (
            <div className="flex justify-start">
              <div className="max-w-[80%] flex items-end gap-1.5">
                <div className="min-w-0 flex flex-col items-start gap-2">
                  {userAttachments.length > 0 && <UserAttachments atts={userAttachments} />}
                  {displayUserPrompt && (
                    <div data-chat-box className={`min-w-0 max-w-full rounded-lg px-3.5 py-2.5 leading-7 shadow-[0_2px_6px_rgba(45,34,22,0.16)] ${bubbleTone('user').surfaceClass}`} style={messageFontStyle}>
                      <UserPromptContent content={displayUserPrompt} fontScalePercent={chatFontPercent(fontScale)} />
                    </div>
                  )}
                </div>
                {userTimeLabel && (
                  <span className="mb-1 shrink-0 select-none whitespace-nowrap text-[10px] leading-none text-ink-faint">
                    {userTimeLabel}
                  </span>
                )}
              </div>
            </div>
          )}
          <div
            data-anti-compact-card="pre"
            data-anti-compact-state={compactStateAttr}
            className={clsx(
              'w-full rounded-xl border px-3.5 py-2.5 text-xs',
              compactCancelled || compactFailed
                ? 'border-status-warning-line/70 bg-status-warning-soft/45 text-ink'
                : isRunActive
                  ? 'border-accent/35 bg-accent-soft/20 text-ink shadow-[0_1px_4px_rgba(45,34,22,0.06)]'
                  : 'border-line/70 bg-bg-soft/65 text-ink-muted',
            )}
          >
            {isRunActive && (
              <AntiTaskProgress
                active
                hideProcessChrome
                loadEvents={loadEvents}
                streamUrl={resolveApiUrl(`/api/anti/sessions/${sid}/runs/${run.id}/events/stream`)}
                runKey={`${sid}/${run.id}`}
                onEventsChanged={onEventsChanged}
                onApprovalRequested={handleApprovalRequested}
                onStreamEnded={handleStreamEnded}
                onContextChange={onContextChange}
                onCompactPhaseChange={setCompactPhase}
              />
            )}
            <div
              data-anti-precompact-stepper
              className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px]"
            >
              <span className="inline-flex items-center gap-1.5 font-medium">
                {isThresholdPre
                  ? <Minimize2 size={12} className={clsx('shrink-0', isRunActive ? 'animate-pulse text-accent' : '')} aria-hidden="true" />
                  : <Snowflake size={12} className={clsx('shrink-0', isRunActive ? 'animate-spin text-accent' : '')} aria-hidden="true" />}
                <span>
                  ① {isThresholdPre ? '超阈值自动压缩' : '冷启动预压缩'}{preCompactModelLabel ? ` (${preCompactModelLabel})` : ''}
                </span>
                <span className="rounded bg-bg-panel/85 px-1.5 py-0.5 text-[10px] leading-none text-ink-muted">
                  {isRunActive
                    ? '进行中'
                    : compactCancelled
                      ? '已取消'
                      : compactSucceeded
                        ? '已完成'
                        : '未成功'}
                </span>
              </span>
              <ArrowRight size={12} className="shrink-0 text-ink-faint" aria-hidden="true" />
              <span className="text-ink-faint">
                ② {hostedQueuedPrompt ? '回答原提问' : '原提问'}
              </span>
              <div className="ml-auto flex shrink-0 items-center gap-2 text-[11px] tabular-nums text-ink-faint">
                {isRunActive && startedMs !== null && (
                  <span className="font-mono text-[11px] text-ink-muted">
                    <LiveRunElapsed startedMs={startedMs} />
                  </span>
                )}
                {isRunActive && onCancelCompactRun && (
                  <button
                    type="button"
                    data-anti-compact-stop
                    disabled={cancelPending}
                    onClick={() => onCancelCompactRun(displayRun.id)}
                    title="停止预压缩，稍后可选择直接发送原提问"
                    className="ga-btn-sm rounded px-2 py-0.5 text-[11px] text-ink-muted hover:text-status-warning disabled:opacity-45"
                  >
                    停止压缩
                  </button>
                )}
              </div>
            </div>
            {isRunActive && (
              <CompactLiveStatusLine
                phase={compactPhase}
                startedMs={startedMs}
                contextUsed={contextUsedHint}
              />
            )}
            {!isRunActive && !hostedQueuedPrompt && compactFailed && (displayRun.error || displayRun.error_detail) && (
              <p role="status" className="mt-1.5 text-[11px] text-status-warning">
                {formatRunStatusLabel(displayRun.status)}{displayRun.error ? ` · ${displayRun.error}` : ''}
                {displayRun.error_detail && <span className="mt-0.5 block text-ink-muted">{displayRun.error_detail}</span>}
              </p>
            )}
            {displayRun.fallback_notice && (
              <p data-anti-fallback-notice role="status" className="mt-1.5 text-[11px] text-status-warning">
                {displayRun.fallback_notice}
              </p>
            )}
            {!isRunActive && hostedQueuedPrompt && (
              <div
                data-anti-precompact-paused-actions
                className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-status-warning-line/70 bg-bg-panel/60 px-3 py-2 text-xs text-ink"
              >
                <span className="text-[11px] text-ink-muted">
                  {compactCancelled
                    ? '预压缩已取消，原提问尚未发送。'
                    : '预压缩未完成，可直接发送原提问。'}
                </span>
                <div className="flex shrink-0 items-center gap-2">
                  {onRemoveHostedQueueItem && (
                    <button
                      type="button"
                      data-anti-precompact-discard
                      disabled={continuePending}
                      onClick={() => onRemoveHostedQueueItem(hostedQueuedPrompt.id)}
                      className="ga-btn-link text-[11px] text-ink-faint hover:text-ink disabled:opacity-50"
                    >
                      取消发送
                    </button>
                  )}
                  {onContinueAfterPreCompact && (
                    <button
                      type="button"
                      data-anti-precompact-continue
                      disabled={continuePending}
                      onClick={() => onContinueAfterPreCompact(hostedQueuedPrompt)}
                      className="ga-btn ga-btn-primary inline-flex items-center gap-1 rounded px-2.5 py-1 text-[11px] font-medium disabled:opacity-50"
                    >
                      <Play size={10} className="fill-current" aria-hidden="true" />
                      <span>继续发送</span>
                    </button>
                  )}
                </div>
              </div>
            )}
          </div>
        </article>
      )
    }

    // Standalone (unpaired) post-turn auto-compact card
    const postFooterBits = [assistantTimeLabel, compactElapsedText].filter(Boolean).join(' · ')
    return (
      <article className="space-y-1.5" data-anti-turn={runIndex}>
        <div
          data-anti-compact-card="post"
          data-anti-compact-state={compactStateAttr}
          data-anti-postcompact-status
          className={clsx(
            'w-full rounded-xl border px-3.5 py-2 text-xs',
            compactCancelled || compactFailed
              ? 'border-status-warning-line/70 bg-status-warning-soft/45 text-ink'
              : isRunActive
                ? 'border-accent/30 bg-accent-soft/20 text-ink'
                : 'border-line/70 bg-bg-soft/65 text-ink-muted',
          )}
        >
          {isRunActive && (
            <AntiTaskProgress
              active
              hideProcessChrome
              loadEvents={loadEvents}
              streamUrl={resolveApiUrl(`/api/anti/sessions/${sid}/runs/${run.id}/events/stream`)}
              runKey={`${sid}/${run.id}`}
              onEventsChanged={onEventsChanged}
              onApprovalRequested={handleApprovalRequested}
              onStreamEnded={handleStreamEnded}
              onContextChange={onContextChange}
              onCompactPhaseChange={setCompactPhase}
            />
          )}
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px]">
            <Minimize2 size={12} className={clsx('shrink-0', isRunActive ? 'animate-pulse text-accent' : '')} aria-hidden="true" />
            <span className="font-medium text-ink">
              超阈值自动压缩{postCompactModelLabel ? ` (${postCompactModelLabel})` : ''}
            </span>
            <span className="rounded bg-bg-panel/85 px-1.5 py-0.5 text-[10px] leading-none text-ink-muted">
              {isRunActive ? '进行中' : compactSucceeded ? '已完成' : compactCancelled ? '已取消' : '未成功'}
            </span>
            {compactDelta && (
              <span
                data-anti-compact-delta
                className="rounded-full bg-status-success-soft/80 px-2 py-0.5 text-[11px] font-medium tabular-nums text-status-success"
              >
                {compactDelta.text}
              </span>
            )}
            <div className="ml-auto flex shrink-0 items-center gap-2 text-[11px] tabular-nums text-ink-faint">
              {isRunActive && startedMs !== null && (
                <span className="font-mono text-ink-muted">
                  <LiveRunElapsed startedMs={startedMs} />
                </span>
              )}
              {isRunActive && onCancelCompactRun && (
                <button
                  type="button"
                  data-anti-postcompact-stop
                  disabled={cancelPending}
                  onClick={() => onCancelCompactRun(displayRun.id)}
                  className="ga-btn-link text-[11px] text-ink-faint hover:text-status-warning disabled:opacity-45"
                >
                  停止
                </button>
              )}
              {!isRunActive && postFooterBits && <span>{postFooterBits}</span>}
              {!isRunActive && compactUsage && (
                <span data-anti-run-usage title={compactUsage.title} className="cursor-help">
                  {compactUsage.text}
                </span>
              )}
            </div>
          </div>
          {isRunActive && (
            <CompactLiveStatusLine
              phase={compactPhase}
              startedMs={startedMs}
              contextUsed={contextUsedHint}
            />
          )}
          {compactFailed && (displayRun.error || displayRun.error_detail) && (
            <p role="status" className="mt-1 text-[11px] text-status-warning">
              {displayRun.error || formatRunStatusLabel(displayRun.status)}
            </p>
          )}
        </div>
      </article>
    )
  }

  return (
    <article
      className="space-y-2"
      data-anti-turn={runIndex}
      data-anti-subagent-wakeup={isSubagentWakeup ? 'true' : undefined}
    >
      {showUserRow && (
        <div className="flex justify-start">
          <div className="max-w-[80%] flex items-end gap-1.5">
            <div className="min-w-0 flex flex-col items-start gap-2">
              {userAttachments.length > 0 && <UserAttachments atts={userAttachments} />}
              {displayUserPrompt && (
                <div data-chat-box className={`min-w-0 max-w-full rounded-lg px-3.5 py-2.5 leading-7 shadow-[0_2px_6px_rgba(45,34,22,0.16)] ${bubbleTone('user').surfaceClass}`} style={messageFontStyle}>
                  <UserPromptContent content={displayUserPrompt} fontScalePercent={chatFontPercent(fontScale)} />
                </div>
              )}
            </div>
            {userTimeLabel && (
              <span className="mb-1 shrink-0 select-none whitespace-nowrap text-[10px] leading-none text-ink-faint">
                {userTimeLabel}
              </span>
            )}
          </div>
        </div>
      )}
      <div className="flex justify-start">
        <div className="w-full max-w-full min-w-0 flex flex-col items-start gap-1.5">
          <FileLinkContext.Provider value={antiFileLinkContext}>
            <div
              data-chat-box
              className={clsx(
                'group/msg w-full min-w-0 max-w-full relative rounded-lg px-3.5 py-3 shadow-[0_2px_6px_rgba(45,34,22,0.13)]',
                bubbleTone('assistant').surfaceClass,
              )}
            >
              <div data-chat-box-chrome className="mb-2 flex min-h-6 select-none flex-wrap items-center gap-x-2.5 gap-y-1.5 text-[11px] font-medium text-ink-muted">
                <span className="inline-flex shrink-0 items-center gap-1.5">
                  <span className="h-1.5 w-1.5 rounded-full bg-accent" />
                  <span>Agy Agent</span>
                  {isSubagentWakeup && (
                    <span
                      data-anti-subagent-wakeup-badge
                      className="rounded bg-accent-soft/60 px-1.5 py-0.5 text-[10px] font-medium leading-none text-accent"
                    >
                      子代理自动汇总
                    </span>
                  )}
                </span>
                {hasHeaderPills && (
                  <div
                    data-anti-header-pills
                    className="ml-2 inline-flex min-w-0 flex-wrap items-center gap-2 border-l border-line/65 pl-3.5"
                  >
                    {subagentPill && <AntiSubagentStrip {...subagentPill} />}
                    {showProcessPill && (
                      <button
                        type="button"
                        data-anti-process-toggle
                        aria-expanded={processOpen}
                        aria-label={processOpen ? '收起执行记录' : '展开执行记录'}
                        title={processOpen ? '收起执行记录' : '查看执行记录'}
                        onClick={() => {
                          if (!processOpen) onBeforeExpand?.()
                          setProcessOpen(prev => !prev)
                        }}
                        className={clsx(
                          'inline-flex h-[22px] shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] font-medium leading-none transition-colors',
                          processOpen
                            ? 'border-accent/45 bg-accent-soft/55 text-accent hover:bg-accent-soft/75'
                            : 'border-line/75 bg-bg-soft/85 text-ink-muted hover:border-accent/45 hover:bg-bg-card hover:text-ink',
                        )}
                      >
                        <ListTree size={11} className="shrink-0" aria-hidden="true" />
                        <span className="whitespace-nowrap">执行记录</span>
                        {processMeta.stepCount > 0 && (
                          <span className={clsx('tabular-nums text-[10px]', processOpen ? 'text-accent/85' : 'text-ink-faint')}>
                            {processMeta.stepCount}
                          </span>
                        )}
                        <ChevronDown
                          size={11}
                          aria-hidden="true"
                          className={clsx('shrink-0 opacity-75 transition-transform duration-150', processOpen && 'rotate-180')}
                        />
                      </button>
                    )}
                    {showChecklistPill && (
                      <button
                        type="button"
                        data-anti-checklist-toggle={checklistSummary.statusTag}
                        aria-expanded={checklistExpanded}
                        aria-label={checklistExpanded ? '收起任务进度清单' : '展开任务进度清单'}
                        title={checklistExpanded ? '收起任务进度清单' : checklistSummary.headline}
                        onClick={() => {
                          userToggledChecklistRef.current = true
                          if (!checklistExpanded) onBeforeExpand?.()
                          setChecklistExpanded(prev => !prev)
                        }}
                        className={clsx(
                          'inline-flex h-[22px] shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] font-medium leading-none transition-colors',
                          checklistSummary.failedStep
                            ? clsx(
                                'border-status-danger-line bg-status-danger-soft text-status-danger hover:border-status-danger',
                                checklistExpanded && 'ring-1 ring-status-danger/35',
                              )
                            : checklistSummary.allCompleted && !isRunActive
                              ? clsx(
                                  'border-status-success-line bg-status-success-soft text-status-success hover:border-status-success',
                                  checklistExpanded && 'ring-1 ring-status-success/35',
                                )
                              : checklistExpanded
                                ? 'border-accent/45 bg-accent-soft/55 text-accent hover:bg-accent-soft/75'
                                : 'border-line/75 bg-bg-soft/85 text-ink-muted hover:border-accent/45 hover:bg-bg-card hover:text-ink',
                        )}
                      >
                        {checklistSummary.failedStep ? (
                          <AlertCircle size={11} className="shrink-0 text-status-danger" aria-hidden="true" />
                        ) : checklistSummary.allCompleted && !isRunActive ? (
                          <Flag size={11} className="shrink-0 text-status-success" aria-hidden="true" />
                        ) : (
                          <ListChecks size={11} className="shrink-0" aria-hidden="true" />
                        )}
                        <span className="whitespace-nowrap">
                          {checklistSummary.failedStep
                            ? '任务异常'
                            : checklistSummary.allCompleted && !isRunActive
                              ? '任务已完成'
                              : '任务进度'}
                        </span>
                        <span
                          data-anti-checklist-counter
                          className={clsx(
                            'tabular-nums text-[10px]',
                            checklistSummary.failedStep
                              ? 'text-status-danger/85'
                              : checklistSummary.allCompleted && !isRunActive
                                ? 'text-status-success/85'
                                : checklistExpanded
                                  ? 'text-accent/85'
                                  : 'text-ink-faint',
                          )}
                        >
                          {checklistSummary.doneCount}/{checklistSummary.total}
                        </span>
                        <ChevronDown
                          size={11}
                          aria-hidden="true"
                          className={clsx('shrink-0 opacity-75 transition-transform duration-150', checklistExpanded && 'rotate-180')}
                        />
                      </button>
                    )}
                    {showProgressPill && (
                      <button
                        type="button"
                        data-anti-progress-toggle
                        aria-expanded={progressExpanded}
                        aria-label={progressExpanded ? '收起过程输出' : '展开过程输出'}
                        title={progressExpanded ? '收起过程输出' : `查看过程输出（${headerProgressCount} 条）`}
                        onClick={() => {
                          userToggledProgressRef.current = true
                          if (!progressExpanded) onBeforeExpand?.()
                          setProgressExpanded(prev => !prev)
                        }}
                        className={clsx(
                          'inline-flex h-[22px] shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] font-medium leading-none transition-colors',
                          progressExpanded
                            ? 'border-accent/45 bg-accent-soft/55 text-accent hover:bg-accent-soft/75'
                            : 'border-line/75 bg-bg-soft/85 text-ink-muted hover:border-accent/45 hover:bg-bg-card hover:text-ink',
                        )}
                      >
                        <MessageSquareText size={11} className="shrink-0" aria-hidden="true" />
                        <span className="whitespace-nowrap">过程输出</span>
                        <span className={clsx('tabular-nums text-[10px]', progressExpanded ? 'text-accent/85' : 'text-ink-faint')}>
                          {headerProgressCount}
                        </span>
                        <ChevronDown
                          size={11}
                          aria-hidden="true"
                          className={clsx('shrink-0 opacity-75 transition-transform duration-150', progressExpanded && 'rotate-180')}
                        />
                      </button>
                    )}
                  </div>
                )}
                {!isRunActive && !isPreCompactOnly && (displayRun.answer?.trim() || (displayRun.status !== 'success' && displayRun.status !== 'rate_limited' && canRetryTurn)) && (
                  <div className="ml-auto pointer-events-none flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover/msg:pointer-events-auto group-hover/msg:opacity-100 group-focus-within/msg:pointer-events-auto group-focus-within/msg:opacity-100 [@media(hover:none)]:pointer-events-auto [@media(hover:none)]:opacity-100">
                    {displayRun.status !== 'success' && displayRun.status !== 'rate_limited' && canRetryTurn && !isSubagentWakeup && (displayRun.prompt?.trim() || (displayRun.attachments?.length ?? 0) > 0 || (displayRun.references?.length ?? 0) > 0) && (
                      <button
                        type="button"
                        data-anti-retry-turn
                        className="ga-btn-link inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-ink-muted hover:text-accent"
                        title="使用相同输入重新发送本轮"
                        onClick={() => onRetryTurn(displayRun)}
                      >
                        <RefreshCw size={11} aria-hidden="true" />
                        <span>重试</span>
                      </button>
                    )}
                    {displayRun.answer?.trim() && (
                      <ReplyActions text={displayRun.answer} engine="anti" project={project} canSave={displayRun.status === 'success'} />
                    )}
                  </div>
                )}
              </div>
              {isPreCompactOnly && (() => {
                const isThresholdPre = isThresholdPreAutoCompactRun(displayRun)
                return (
                  <div
                    data-anti-precompact-stepper
                    className={clsx(
                      'mb-2.5 flex flex-wrap items-center gap-2 rounded-lg border px-2.5 py-1.5 text-[11px]',
                      isCancelledStatus(displayRun.status)
                        ? 'border-status-warning-line/70 bg-status-warning-soft/55 text-status-warning'
                        : isRunActive
                          ? 'border-accent/30 bg-accent-soft/35 text-ink'
                          : 'border-line/65 bg-bg-soft/65 text-ink-muted',
                    )}
                  >
                    <span className="inline-flex items-center gap-1.5 font-medium">
                      {isThresholdPre
                        ? <Minimize2 size={12} className={clsx('shrink-0', isRunActive ? 'animate-pulse text-accent' : '')} aria-hidden="true" />
                        : <Snowflake size={12} className={clsx('shrink-0', isRunActive ? 'animate-spin text-accent' : '')} aria-hidden="true" />}
                      <span>
                        ① {isThresholdPre ? '超阈值自动压缩' : '冷启动预压缩'}{preCompactModelLabel ? ` (${preCompactModelLabel})` : ''}
                      </span>
                      <span className="rounded bg-bg-panel/80 px-1.5 py-0.5 text-[10px] leading-none text-ink-muted">
                        {isRunActive
                          ? '进行中'
                          : isCancelledStatus(displayRun.status)
                            ? '已取消'
                            : '未成功'}
                      </span>
                    </span>
                    <ArrowRight size={12} className="shrink-0 text-ink-faint" aria-hidden="true" />
                    <span className="text-ink-faint">
                      ② {hostedQueuedPrompt ? '回答原提问' : '原提问'}
                    </span>
                  </div>
                )
              })()}
              {isPostCompactOnly && (
                <div
                  data-anti-postcompact-status
                  className={clsx(
                    'mb-2.5 flex flex-wrap items-center gap-2 rounded-lg border px-2.5 py-1.5 text-[11px]',
                    isCancelledStatus(displayRun.status) || (!isRunActive && displayRun.status !== 'success')
                      ? 'border-status-warning-line/70 bg-status-warning-soft/55 text-status-warning'
                      : isRunActive
                        ? 'border-accent/30 bg-accent-soft/35 text-ink'
                        : 'border-line/65 bg-bg-soft/65 text-ink-muted',
                  )}
                >
                  <Minimize2 size={12} className={clsx('shrink-0', isRunActive ? 'animate-pulse text-accent' : '')} aria-hidden="true" />
                  <span className="font-medium">
                    超阈值自动压缩{postCompactModelLabel ? ` (${postCompactModelLabel})` : ''}
                  </span>
                  <span className="rounded bg-bg-panel/80 px-1.5 py-0.5 text-[10px] leading-none text-ink-muted">
                    {isRunActive
                      ? '进行中'
                      : displayRun.status === 'success'
                        ? '已完成'
                        : isCancelledStatus(displayRun.status)
                          ? '已取消'
                          : '未成功'}
                  </span>
                </div>
              )}
              {(!isRunActive || Boolean(displayRun.error || displayRun.error_detail)) && displayRun.status !== 'success' && !isCancelledStatus(displayRun.status) && !(isPreCompactOnly && hostedQueuedPrompt) && (
                <p role="status" className="mb-2 text-xs text-ink-muted">
                  {formatRunStatusLabel(displayRun.status)}{displayRun.error ? ` · ${displayRun.error}` : ''}
                  {displayRun.error_detail && <span className="mt-1 block text-sm text-ink">{displayRun.error_detail}</span>}
                </p>
              )}
              {displayRun.fallback_notice && (
                <p data-anti-fallback-notice role="status" className="mb-2 rounded-md border border-status-warning-line/60 bg-status-warning-soft/60 px-2.5 py-1.5 text-[11px] text-status-warning">
                  {displayRun.fallback_notice}
                </p>
              )}
              <div style={messageFontStyle}>
                <FileTransferConclusion.Provider value={!isRunActive && !isPreCompactOnly && displayRun.status === 'success' ? antiTransferContext : null}>
                  <AntiTaskProgress
                    active={isRunActive}
                    loadEvents={loadEvents}
                    streamUrl={isRunActive ? resolveApiUrl(`/api/anti/sessions/${sid}/runs/${run.id}/events/stream`) : undefined}
                    runKey={`${sid}/${run.id}`}
                    fallbackChecklist={fallbackChecklist}
                    processOpen={processOpen}
                    onProcessOpenChange={setProcessOpen}
                    hideProcessSummary={!isRunActive}
                    loadEventsWhenClosed={needsEventFallback}
                    checklistExpanded={checklistExpanded}
                    onChecklistExpandedChange={(open) => {
                      userToggledChecklistRef.current = true
                      setChecklistExpanded(open)
                    }}
                    onBeforeExpand={onBeforeExpand}
                    onProcessMetaChange={setProcessMeta}
                    onChecklistChange={setChecklistState}
                    onEventsChanged={onEventsChanged}
                    onApprovalRequested={handleApprovalRequested}
                    onWaitStateChange={isRunActive ? onWaitStateChange : undefined}
                    onContextChange={isRunActive ? onContextChange : undefined}
                    onStreamEnded={handleStreamEnded}
                    inlineLiveThought
                    renderBeforeProcess={(partial, liveProgressMessages, liveWait, awaitingFirstActivity, hasVisibleSteps) => {
                      const persistedProgress = displayRun.progress_messages ?? []
                      const liveTrailing = isRunActive && partial.trim() ? partial : ''
                      const progressCount = isRunActive
                        ? liveProgressMessages.length + (liveTrailing ? 1 : 0)
                        : (persistedProgress.length > 0 ? persistedProgress.length : liveProgressMessages.length)
                      const { wait, placement } = resolveBannerPlacement({
                        isRunActive,
                        hasApproval: Boolean(approval),
                        runStatus: displayRun.status,
                        liveWait,
                        awaitingFirstActivity,
                        hasVisibleSteps,
                        hasProgress: progressCount > 0,
                        hasPartial: Boolean(partial.trim()),
                      })
                      return placement === 'before-process'
                        ? <AgyLiveWaitBanner wait={wait} startedMs={startedMs} className="mb-2.5" />
                        : null
                    }}
                  >
                    {(partial, liveProgressMessages, liveWait, awaitingFirstActivity, hasVisibleSteps, hasVisibleChecklist, liveThoughtTicker) => {
                      const persistedProgress = displayRun.progress_messages ?? []
                      const liveTrailing = isRunActive && partial.trim() ? partial : ''
                      const progressMessages = isRunActive
                        ? (liveTrailing ? [...liveProgressMessages, liveTrailing] : liveProgressMessages)
                        : (persistedProgress.length > 0 ? persistedProgress : liveProgressMessages)
                      const finalAnswer = isRunActive
                        ? ''
                        : ((displayRun.answer ?? '').trim() ? displayRun.answer! : partial)
                      const hasProgress = progressMessages.length > 0
                      const isSuccess = displayRun.status === 'success'
                      const showFinal = !isRunActive && Boolean(finalAnswer.trim())
                      const liveOutputActive = isRunActive && Boolean(liveTrailing) && !approval
                      const canCollapseProgress = hasPersistedFinalAnswer
                      const showProgressSection = hasProgress && (!canCollapseProgress || progressExpanded)
                      const hasVisibleProcessContent = showProgressSection || (!isRunActive && processOpen) || hasVisibleChecklist
                      const { wait: bannerWait, placement } = resolveBannerPlacement({
                        isRunActive,
                        hasApproval: Boolean(approval),
                        runStatus: displayRun.status,
                        liveWait,
                        awaitingFirstActivity,
                        hasVisibleSteps,
                        hasProgress,
                        hasPartial: Boolean(partial.trim()),
                      })
                      return <>
                        {showProgressSection && (
                          <section
                            data-anti-progress-outputs
                            aria-label="过程阶段输出"
                            className={clsx(
                              showFinal ? 'mb-3' : 'mb-1',
                              'rounded-lg border border-line/65 bg-bg-soft/65 px-3 py-2.5 shadow-[inset_0_1px_0_rgba(255,250,232,0.45)]',
                            )}
                          >
                            <div className="mb-1.5 flex items-center justify-between gap-2 text-[11px] font-medium text-ink-faint">
                              <span className="inline-flex items-center gap-1.5">
                                <span>过程输出</span>
                                {liveOutputActive && (
                                  <span className="inline-flex items-center gap-1 rounded-full bg-accent-soft/75 px-1.5 py-0.5 text-[10px] font-medium leading-none text-accent">
                                    <span aria-hidden="true" className="h-1.5 w-1.5 animate-pulse rounded-full bg-accent" />
                                    实时输出
                                  </span>
                                )}
                                {canCollapseProgress && (
                                  <span className="tabular-nums">· {progressMessages.length} 条</span>
                                )}
                              </span>
                              {canCollapseProgress ? (
                                <button
                                  type="button"
                                  onClick={collapseProgress}
                                  className="ga-btn-link text-[11px] text-ink-faint hover:text-ink"
                                >
                                  收起
                                </button>
                              ) : (
                                <span className="tabular-nums">{progressMessages.length} 条</span>
                              )}
                            </div>
                            <ul className="list-disc space-y-1.5 pl-4 text-ink-muted marker:text-accent/65">
                              {progressMessages.map((msg, idx) => {
                                const isLiveItem = isRunActive && Boolean(liveTrailing) && idx === progressMessages.length - 1
                                return (
                                  <li
                                    key={idx}
                                    data-anti-progress-live={isLiveItem ? 'true' : undefined}
                                    className={clsx(
                                      'anti-progress-item min-w-0',
                                      isLiveItem && 'anti-progress-item-live',
                                      isLiveItem && !approval && 'cursor-blink',
                                    )}
                                  >
                                    <MessageContent format="markdown" content={msg} cache={!isLiveItem} />
                                  </li>
                                )
                              })}
                            </ul>
                          </section>
                        )}
                        {showFinal && (
                          <div data-anti-final-answer className={clsx(hasVisibleProcessContent && 'pt-0.5')}>
                            {isSuccess && hasVisibleProcessContent && <FinalConclusionDivider />}
                            <MessageContent format="markdown" content={finalAnswer} cache />
                          </div>
                        )}
                        {liveThoughtTicker}
                        {placement === 'after-progress' && (
                          <AgyLiveWaitBanner wait={bannerWait} startedMs={startedMs} className="mt-2" />
                        )}
                      </>
                    }}
                  </AntiTaskProgress>
                </FileTransferConclusion.Provider>
              </div>
              <AntiArtifactBar sessionId={sid} artifacts={artifacts} />
              {isPreCompactOnly && !isRunActive && hostedQueuedPrompt && (
                <div
                  data-anti-precompact-paused-actions
                  className="mt-2.5 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-status-warning-line/70 bg-status-warning-soft/55 px-3 py-2 text-xs text-ink"
                >
                  <span className="text-[11px] text-ink-muted">
                    {isCancelledStatus(displayRun.status)
                      ? '预压缩已取消，原提问尚未发送。'
                      : '预压缩未完成，可直接发送原提问。'}
                  </span>
                  <div className="flex shrink-0 items-center gap-2">
                    {onRemoveHostedQueueItem && (
                      <button
                        type="button"
                        data-anti-precompact-discard
                        disabled={continuePending}
                        onClick={() => onRemoveHostedQueueItem(hostedQueuedPrompt.id)}
                        className="ga-btn-link text-[11px] text-ink-faint hover:text-ink disabled:opacity-50"
                      >
                        取消发送
                      </button>
                    )}
                    {onContinueAfterPreCompact && (
                      <button
                        type="button"
                        data-anti-precompact-continue
                        disabled={continuePending}
                        onClick={() => onContinueAfterPreCompact(hostedQueuedPrompt)}
                        className="ga-btn ga-btn-primary inline-flex items-center gap-1 rounded px-2.5 py-1 text-[11px] font-medium disabled:opacity-50"
                      >
                        <Play size={10} className="fill-current" aria-hidden="true" />
                        <span>继续发送</span>
                      </button>
                    )}
                  </div>
                </div>
              )}
              {isRunActive && approval && (
                <div
                  data-anti-approval-inline-hint
                  className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-accent/35 bg-bg-soft/75 px-3 py-2 text-xs text-ink-muted"
                >
                  <span className="inline-flex min-w-0 items-center gap-1.5">
                    <ShieldAlert size={14} className="shrink-0 text-accent" aria-hidden="true" />
                    <span className="truncate">
                      {approval.prompt_type === 'question' ? '等待你的选择：' : '等待审批确认：'}
                      <span className="font-medium text-ink">{approval.title}</span>
                    </span>
                  </span>
                  <button
                    type="button"
                    className="ga-btn-link shrink-0 text-[11px] font-medium text-accent"
                    onClick={() => onJumpToApproval(approval.id)}
                  >
                    查看下方操作栏
                  </button>
                </div>
              )}
              {isCancelledStatus(displayRun.status) && !(isPreCompactOnly && hostedQueuedPrompt) && (
                <p className="mt-2 flex items-center gap-1.5 text-xs italic leading-5 text-status-warning-muted">
                  <Square size={10} className="shrink-0 fill-current" aria-hidden="true" />
                  <span>任务中止</span>
                </p>
              )}
            </div>
          </FileLinkContext.Provider>
          {isPostCompactActive && effectivePostCompact && (
            <AgyPostCompactLiveStrip
              sid={sid}
              postCompactRun={effectivePostCompact}
              modelLabel={postCompactModelLabel}
              contextUsed={contextUsedHint}
              cancelPending={cancelPending}
              onEventsChanged={onEventsChanged}
              onTurnApprovalRequested={onTurnApprovalRequested}
              onTurnStreamEnded={onTurnStreamEnded}
              onContextChange={onContextChange}
              onCancelCompact={onCancelCompactRun}
            />
          )}
          {(metaParts.length > 0 || usageInfo || completedCompactItems.length > 0) && (
            <div className="flex select-none flex-wrap items-center gap-x-1.5 gap-y-0.5 px-0.5 text-[10px] leading-4 tabular-nums text-ink-faint">
              {metaParts.length > 0 && (
                <span>
                  {metaParts.map((part, idx) => (
                    <Fragment key={idx}>{idx > 0 ? ' · ' : null}{part}</Fragment>
                  ))}
                </span>
              )}
              {metaParts.length > 0 && usageInfo && <span aria-hidden="true">·</span>}
              {usageInfo && (
                <span data-anti-run-usage title={usageInfo.title} className="cursor-help">
                  {usageInfo.text}
                </span>
              )}
              {completedCompactItems.length > 0 && (
                <>
                  {(metaParts.length > 0 || usageInfo) && <span aria-hidden="true">·</span>}
                  <span data-anti-compact-inline className="inline-flex flex-wrap items-center gap-x-1 gap-y-0.5">
                    <button
                      type="button"
                      data-anti-compact-toggle
                      data-anti-compact-status={anyCompactFailed ? 'warning' : 'success'}
                      aria-expanded={compactInlineExpanded}
                      aria-label={compactToggleTitle}
                      title={compactToggleTitle}
                      onClick={() => setCompactInlineExpanded(prev => !prev)}
                      className={clsx(
                        'inline-flex items-center gap-0.5 rounded px-1 py-0.5 align-middle transition-colors',
                        anyCompactFailed
                          ? 'text-status-warning hover:bg-status-warning-soft/60'
                          : compactInlineExpanded
                            ? 'bg-accent-soft/50 text-accent'
                            : 'text-ink-faint hover:bg-bg-soft hover:text-ink',
                      )}
                    >
                      <Minimize2 size={11} aria-hidden="true" />
                    </button>
                    {compactInlineExpanded && (
                      <span
                        data-anti-compact-inline-details
                        className={clsx(
                          'inline-flex flex-wrap items-center gap-x-1.5 gap-y-0.5',
                          anyCompactFailed ? 'text-status-warning' : 'text-ink-muted',
                        )}
                      >
                        {completedCompactItems.map((item, idx) => (
                          <Fragment key={item.run.id}>
                            {idx > 0 && <span aria-hidden="true">;</span>}
                            <span title={item.usageTitle}>{item.inlineText}</span>
                          </Fragment>
                        ))}
                      </span>
                    )}
                  </span>
                </>
              )}
            </div>
          )}
        </div>
      </div>
    </article>
  )
})
