import { useEffect, useRef, useState, type RefObject } from 'react'
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  CircleHelp,
  Clock,
  FileText,
  ListChecks,
  PauseCircle,
  ShieldAlert,
  Users,
} from 'lucide-react'
import clsx from 'clsx'
import type {
  AntiApprovalPrompt,
  AntiArtifactItem,
  AntiQueuedPromptItem,
  AntiSubagentItem,
  AntiTaskStep,
} from '@/api/client'
import { AntiApprovalDock } from '@/components/AntiApprovalDock'
import { AntiArtifactBar } from '@/components/AntiArtifactBar'
import { AntiQueuedDock } from '@/components/AntiQueuedDock'
import { AntiSubagentStrip } from '@/components/AntiSubagentStrip'
import { AntiTaskChecklistDock, summarizeChecklist } from '@/components/AntiTaskChecklistDock'

export type AntiDockWidgetId = 'approval' | 'queue' | 'subagents' | 'checklist' | 'artifacts'

export interface AntiDockTrayProps {
  sessionId: string
  hasActiveRun: boolean
  onLayoutChange?: () => void

  // 1. Approval / Question
  approval: AntiApprovalPrompt | null
  approvalQueueCount: number
  approvalQueueIndex: number
  onSelectApprovalIndex: (index: number) => void
  approvalPending: boolean
  approvalCollapsed: boolean
  onToggleApprovalCollapsed: () => void
  onDecideApproval: (
    decision: 'allow' | 'allow_always' | 'reject' | 'cancel',
    optionId?: string,
    persist?: boolean,
  ) => void
  approvalDockRef?: RefObject<HTMLElement>
  /** Increment to force-expand the approval widget (e.g. from inline transcript jump button). */
  focusApprovalNonce?: number

  // 2. Queued prompts
  queueItems: AntiQueuedPromptItem[]
  queuePaused: boolean
  queuePauseReason: string | null
  canNativeSteer: boolean
  queueSubagentWaiting: { state: 'working' | 'blocked'; count: number } | null
  queueBusy: boolean
  steerPending: boolean
  dispatchPending: boolean
  pendingEditItem: AntiQueuedPromptItem | null
  onClearQueue: () => void
  onMoveQueueItem: (id: string, direction: 'up' | 'down' | 'top') => void
  onSteerQueueItem: (item: AntiQueuedPromptItem) => void
  onDispatchQueueItem: (item: AntiQueuedPromptItem) => void
  onEditQueueItem: (item: AntiQueuedPromptItem) => void
  onRemoveQueueItem: (id: string) => void
  onConfirmEditStashDraft: () => void
  onConfirmEditOverwriteDraft: () => void
  onCancelPendingEdit: () => void

  // 3. Task checklist
  checklistSteps: AntiTaskStep[]
  checklistFocus: string | null

  // 4. Subagents
  backgroundWatching: boolean
  subagentState: 'none' | 'working' | 'standby' | 'blocked' | null | undefined
  subagentCount: number
  subagentItems: AntiSubagentItem[]
  onGuideBlockedSubagent?: (item: AntiSubagentItem) => void

  // 5. Artifacts
  artifacts: AntiArtifactItem[]
}

export function AntiDockTray({
  sessionId,
  hasActiveRun,
  onLayoutChange,
  approval,
  approvalQueueCount,
  approvalQueueIndex,
  onSelectApprovalIndex,
  approvalPending,
  approvalCollapsed,
  onToggleApprovalCollapsed,
  onDecideApproval,
  approvalDockRef,
  focusApprovalNonce = 0,
  queueItems,
  queuePaused,
  queuePauseReason,
  canNativeSteer,
  queueSubagentWaiting,
  queueBusy,
  steerPending,
  dispatchPending,
  pendingEditItem,
  onClearQueue,
  onMoveQueueItem,
  onSteerQueueItem,
  onDispatchQueueItem,
  onEditQueueItem,
  onRemoveQueueItem,
  onConfirmEditStashDraft,
  onConfirmEditOverwriteDraft,
  onCancelPendingEdit,
  checklistSteps,
  checklistFocus,
  backgroundWatching,
  subagentState,
  subagentCount,
  subagentItems,
  onGuideBlockedSubagent,
  artifacts,
}: AntiDockTrayProps) {
  const effectiveSubagentState = subagentState && subagentState !== 'none'
    ? subagentState
    : (backgroundWatching ? 'working' : 'none')
  const showApproval = Boolean(approval)
  const showQueue = queueItems.length > 0
  const showSubagents = backgroundWatching
    || effectiveSubagentState === 'working'
    || effectiveSubagentState === 'blocked'
    || (hasActiveRun && subagentItems.length > 0)
  const showChecklist = checklistSteps.length > 0
  const showArtifacts = artifacts.length > 0

  const subagentsBlocked = effectiveSubagentState === 'blocked'
  const checklistSummary = summarizeChecklist(checklistSteps, checklistFocus)

  const visibleWidgets: AntiDockWidgetId[] = []
  if (showApproval) visibleWidgets.push('approval')
  if (showQueue) visibleWidgets.push('queue')
  if (showSubagents) visibleWidgets.push('subagents')
  if (showChecklist) visibleWidgets.push('checklist')
  if (showArtifacts) visibleWidgets.push('artifacts')

  const pickDefaultExpanded = (): AntiDockWidgetId | null => {
    if (showApproval) return 'approval'
    if (showSubagents && subagentsBlocked) return 'subagents'
    if (showQueue) return 'queue'
    if (showChecklist && (!checklistSummary.allCompleted || hasActiveRun)) return 'checklist'
    return null
  }

  const [expandedWidget, setExpandedWidget] = useState<AntiDockWidgetId | null>(() => pickDefaultExpanded())
  const [userMinimized, setUserMinimized] = useState(false)
  const [externalArtifact, setExternalArtifact] = useState<AntiArtifactItem | null>(null)

  const prevSessionRef = useRef(sessionId)
  const prevApprovalIdRef = useRef<string | null>(approval?.id ?? null)
  const prevSubagentsBlockedRef = useRef(subagentsBlocked)
  const prevHadQueueRef = useRef(showQueue)
  const prevHadChecklistRef = useRef(showChecklist)
  const prevChecklistDoneRef = useRef(checklistSummary.allCompleted)
  const prevFocusNonceRef = useRef(focusApprovalNonce)
  const trayRef = useRef<HTMLDivElement | null>(null)
  const onLayoutChangeRef = useRef(onLayoutChange)
  onLayoutChangeRef.current = onLayoutChange

  // Reset per-session tray state when switching sessions.
  useEffect(() => {
    if (prevSessionRef.current !== sessionId) {
      prevSessionRef.current = sessionId
      setUserMinimized(false)
      setExpandedWidget(pickDefaultExpanded())
      prevApprovalIdRef.current = approval?.id ?? null
      prevSubagentsBlockedRef.current = subagentsBlocked
      prevHadQueueRef.current = showQueue
      prevHadChecklistRef.current = showChecklist
      prevChecklistDoneRef.current = checklistSummary.allCompleted
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId])

  // Clear expandedWidget if the widget disappears; auto-promote next high-priority widget unless user minimized.
  useEffect(() => {
    if (expandedWidget && !visibleWidgets.includes(expandedWidget)) {
      setExpandedWidget(userMinimized ? null : pickDefaultExpanded())
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expandedWidget, showApproval, showQueue, showSubagents, showChecklist, showArtifacts])

  // Auto-expand when a brand-new approval arrives.
  useEffect(() => {
    const nextId = approval?.id ?? null
    if (nextId && nextId !== prevApprovalIdRef.current) {
      setExpandedWidget('approval')
      setUserMinimized(false)
    }
    prevApprovalIdRef.current = nextId
  }, [approval?.id])

  // Imperative jump-to-approval from inline transcript hint.
  useEffect(() => {
    if (focusApprovalNonce !== prevFocusNonceRef.current) {
      prevFocusNonceRef.current = focusApprovalNonce
      if (showApproval) {
        setExpandedWidget('approval')
        setUserMinimized(false)
      }
    }
  }, [focusApprovalNonce, showApproval])

  // Auto-expand queue when a queue first appears or edit conflict requires resolution.
  useEffect(() => {
    if (pendingEditItem) {
      setExpandedWidget('queue')
      setUserMinimized(false)
    } else if (!prevHadQueueRef.current && showQueue && !showApproval && !subagentsBlocked && !userMinimized) {
      setExpandedWidget('queue')
    }
    prevHadQueueRef.current = showQueue
  }, [pendingEditItem, showQueue, showApproval, subagentsBlocked, userMinimized])

  // Auto-expand subagents when blocked (if no approval is open); auto-minimize once unblocked.
  useEffect(() => {
    if (subagentsBlocked && !prevSubagentsBlockedRef.current && !showApproval) {
      setExpandedWidget('subagents')
      setUserMinimized(false)
    } else if (!subagentsBlocked && prevSubagentsBlockedRef.current && expandedWidget === 'subagents') {
      setExpandedWidget(null)
    }
    prevSubagentsBlockedRef.current = subagentsBlocked
  }, [subagentsBlocked, showApproval, expandedWidget])

  // Auto-expand new active checklist; auto-minimize once all steps complete and run finishes.
  useEffect(() => {
    if (!prevHadChecklistRef.current && showChecklist && !showApproval && !showQueue && !subagentsBlocked && !userMinimized) {
      if (!checklistSummary.allCompleted || hasActiveRun) {
        setExpandedWidget('checklist')
      }
    } else if (
      checklistSummary.allCompleted
      && !prevChecklistDoneRef.current
      && !hasActiveRun
      && expandedWidget === 'checklist'
    ) {
      setExpandedWidget(null)
    }
    prevHadChecklistRef.current = showChecklist
    prevChecklistDoneRef.current = checklistSummary.allCompleted
  }, [showChecklist, showApproval, showQueue, subagentsBlocked, userMinimized, checklistSummary.allCompleted, hasActiveRun, expandedWidget])

  // Single ResizeObserver keeps transcript pinned to bottom whenever any dock widget opens/resizes.
  useEffect(() => {
    const el = trayRef.current
    if (!el) return
    onLayoutChangeRef.current?.()
    if (typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(() => {
      onLayoutChangeRef.current?.()
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [visibleWidgets.length])

  if (visibleWidgets.length === 0) {
    return (
      <AntiArtifactBar
        sessionId={sessionId}
        artifacts={artifacts}
        modalOnly
        externalOpenItem={externalArtifact}
        onExternalOpenHandled={() => setExternalArtifact(null)}
      />
    )
  }

  const activeExpanded = expandedWidget && visibleWidgets.includes(expandedWidget)
    ? expandedWidget
    : null

  const toggleWidget = (id: AntiDockWidgetId) => {
    if (activeExpanded === id) {
      setExpandedWidget(null)
      setUserMinimized(true)
    } else {
      setExpandedWidget(id)
      setUserMinimized(false)
    }
  }

  const minimizeActive = () => {
    setExpandedWidget(null)
    setUserMinimized(true)
  }

  const minimizedWidgets = visibleWidgets.filter(id => id !== activeExpanded)
  const displaySubagentCount = Math.max(subagentCount, subagentItems.length)
  const grandchildCount = subagentItems.filter(it => (it.depth ?? 1) > 1).length

  return (
    <div
      ref={trayRef}
      data-anti-dock-tray
      className="mx-3 mt-1.5 flex shrink-0 flex-col gap-1.5"
    >
      {/* Active expanded widget (single-active drawer to avoid vertical stacking) */}
      {activeExpanded === 'approval' && approval && (
        <AntiApprovalDock
          approval={approval}
          queueCount={approvalQueueCount}
          queueIndex={approvalQueueIndex}
          onSelectIndex={onSelectApprovalIndex}
          pending={approvalPending}
          collapsed={approvalCollapsed}
          onToggleCollapsed={onToggleApprovalCollapsed}
          onMinimize={minimizeActive}
          embedded
          onDecide={onDecideApproval}
          dockRef={approvalDockRef}
        />
      )}

      {activeExpanded === 'queue' && showQueue && (
        <AntiQueuedDock
          items={queueItems}
          paused={queuePaused}
          pauseReason={queuePauseReason}
          hasActiveRun={hasActiveRun}
          canNativeSteer={canNativeSteer}
          subagentWaiting={queueSubagentWaiting}
          collapsed={false}
          embedded
          onMinimize={minimizeActive}
          busy={queueBusy}
          steerPending={steerPending}
          dispatchPending={dispatchPending}
          pendingEditItem={pendingEditItem}
          onToggleCollapsed={minimizeActive}
          onClearAll={onClearQueue}
          onMoveItem={onMoveQueueItem}
          onSteerItem={onSteerQueueItem}
          onDispatchItem={onDispatchQueueItem}
          onEditItem={onEditQueueItem}
          onRemoveItem={onRemoveQueueItem}
          onConfirmEditStashDraft={onConfirmEditStashDraft}
          onConfirmEditOverwriteDraft={onConfirmEditOverwriteDraft}
          onCancelPendingEdit={onCancelPendingEdit}
        />
      )}

      {activeExpanded === 'subagents' && showSubagents && (
        <AntiSubagentStrip
          backgroundWatching={backgroundWatching}
          hasActiveRun={hasActiveRun}
          subagentState={subagentState}
          subagentCount={subagentCount}
          items={subagentItems}
          embedded
          onMinimize={minimizeActive}
          onGuideBlocked={onGuideBlockedSubagent}
        />
      )}

      {activeExpanded === 'checklist' && showChecklist && (
        <AntiTaskChecklistDock
          steps={checklistSteps}
          focus={checklistFocus}
          running={hasActiveRun}
          sessionKey={sessionId}
          embedded
          onMinimize={minimizeActive}
        />
      )}

      {activeExpanded === 'artifacts' && showArtifacts && (
        <AntiArtifactBar
          sessionId={sessionId}
          artifacts={artifacts}
          embedded
          onMinimize={minimizeActive}
          externalOpenItem={externalArtifact}
          onExternalOpenHandled={() => setExternalArtifact(null)}
        />
      )}

      {/* Keep artifact preview modal alive even while artifacts widget is minimized */}
      {activeExpanded !== 'artifacts' && (
        <AntiArtifactBar
          sessionId={sessionId}
          artifacts={artifacts}
          modalOnly
          externalOpenItem={externalArtifact}
          onExternalOpenHandled={() => setExternalArtifact(null)}
        />
      )}

      {/* Compact single-row minimized chip bar */}
      {minimizedWidgets.length > 0 && (
        <div
          data-anti-dock-tray-chips
          role="toolbar"
          aria-label="活跃状态小组件"
          className="flex flex-wrap items-center gap-1.5"
        >
          {minimizedWidgets.map((id) => {
            if (id === 'approval' && approval) {
              const isQuestion = approval.prompt_type === 'question'
              const Icon = isQuestion ? CircleHelp : ShieldAlert
              return (
                <button
                  key="approval"
                  type="button"
                  data-anti-dock-chip="approval"
                  data-anti-approval-dock-chip
                  onClick={() => toggleWidget('approval')}
                  className={clsx(
                    'inline-flex max-w-[260px] items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] font-medium shadow-xs transition-colors',
                    isQuestion
                      ? 'border-accent/55 bg-accent-soft/55 text-accent hover:bg-accent-soft/80'
                      : 'border-status-warning-line bg-status-warning-soft/80 text-status-warning hover:bg-status-warning-soft',
                  )}
                  title={`${approval.title}（点击展开处理）`}
                >
                  <span
                    aria-hidden="true"
                    className={clsx(
                      'h-1.5 w-1.5 shrink-0 animate-pulse rounded-full',
                      isQuestion ? 'bg-accent' : 'bg-status-warning',
                    )}
                  />
                  <Icon size={12} className="shrink-0" aria-hidden="true" />
                  <span className="shrink-0 font-semibold">
                    {isQuestion ? '待选择' : '待审批'}
                    {approvalQueueCount > 1 ? ` ${approvalQueueIndex + 1}/${approvalQueueCount}` : ''}
                  </span>
                  <span className="min-w-0 truncate opacity-85">{approval.title}</span>
                </button>
              )
            }

            if (id === 'queue' && showQueue) {
              return (
                <button
                  key="queue"
                  type="button"
                  data-anti-dock-chip="queue"
                  onClick={() => toggleWidget('queue')}
                  className={clsx(
                    'inline-flex max-w-[260px] items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] font-medium transition-colors',
                    queuePaused
                      ? 'border-status-warning-line/85 bg-status-warning-soft/60 text-status-warning hover:bg-status-warning-soft'
                      : 'border-accent/35 bg-bg-card text-ink hover:border-accent/60 hover:bg-accent-soft/25',
                  )}
                  title={queuePaused ? (queuePauseReason || '待发队列已暂停（点击展开）') : '点击展开待发队列'}
                >
                  {queuePaused
                    ? <PauseCircle size={12} className="shrink-0 text-status-warning" aria-hidden="true" />
                    : <Clock size={12} className="shrink-0 text-accent" aria-hidden="true" />}
                  <span className="shrink-0">队列 {queueItems.length}</span>
                  {queuePaused && <span className="shrink-0 text-[10px]">· 已暂停</span>}
                  {queueSubagentWaiting && (
                    <span
                      data-anti-queue-subagent-badge={queueSubagentWaiting.state}
                      className="shrink-0 rounded-full bg-bg-soft/80 px-1.5 py-0.5 text-[10px] leading-none"
                    >
                      {queueSubagentWaiting.state === 'blocked' ? '子代理阻塞' : '等待子代理'}
                      {queueSubagentWaiting.count > 0 ? ` · ${queueSubagentWaiting.count}` : ''}
                    </span>
                  )}
                </button>
              )
            }

            if (id === 'subagents' && showSubagents) {
              return (
                <div
                  key="subagents"
                  data-anti-dock-chip="subagents"
                  data-anti-bg-watch-bar={effectiveSubagentState}
                  data-anti-subagent-strip={effectiveSubagentState}
                  className={clsx(
                    'inline-flex max-w-[300px] items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] font-medium',
                    subagentsBlocked
                      ? 'border-status-warning-line bg-status-warning-soft/75 text-status-warning'
                      : 'border-accent/30 bg-bg-card text-ink',
                  )}
                >
                  <button
                    type="button"
                    aria-expanded={false}
                    onClick={() => toggleWidget('subagents')}
                    className="inline-flex min-w-0 items-center gap-1.5 text-left hover:opacity-85"
                    title="点击展开子代理详情"
                  >
                    <span
                      aria-hidden="true"
                      className={clsx(
                        'h-1.5 w-1.5 shrink-0 animate-pulse rounded-full',
                        subagentsBlocked ? 'bg-status-warning' : 'bg-accent',
                      )}
                    />
                    {subagentsBlocked
                      ? <AlertTriangle size={12} className="shrink-0 text-status-warning" aria-hidden="true" />
                      : <Users size={12} className="shrink-0 text-accent" aria-hidden="true" />}
                    <span className="shrink-0">
                      子代理{displaySubagentCount > 0 ? ` ${displaySubagentCount}` : ''}
                      {subagentsBlocked ? ' · 阻塞' : ''}
                    </span>
                    {grandchildCount > 0 && (
                      <span
                        data-anti-grandchild-summary
                        className="shrink-0 rounded-full border border-accent/30 bg-accent-soft/60 px-1.5 py-0.5 text-[10px] leading-none text-accent"
                      >
                        含 {grandchildCount} 个孙代理
                      </span>
                    )}
                    <span className="sr-only">展开详情</span>
                  </button>
                </div>
              )
            }

            if (id === 'checklist' && showChecklist) {
              return (
                <button
                  key="checklist"
                  type="button"
                  data-anti-dock-chip="checklist"
                  data-anti-task-checklist={checklistSummary.statusTag}
                  onClick={() => toggleWidget('checklist')}
                  className={clsx(
                    'inline-flex max-w-[260px] items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] font-medium transition-colors',
                    checklistSummary.failedStep
                      ? 'border-status-danger-line/80 bg-status-danger-soft/50 text-status-danger'
                      : checklistSummary.allCompleted
                        ? 'border-line/80 bg-bg-card text-ink-muted hover:text-ink'
                        : 'border-accent/35 bg-bg-card text-ink hover:border-accent/60',
                  )}
                  title={`${checklistSummary.headline}（点击展开任务进度清单）`}
                >
                  {checklistSummary.failedStep ? (
                    <AlertCircle size={12} className="shrink-0 text-status-danger" aria-hidden="true" />
                  ) : checklistSummary.allCompleted ? (
                    <CheckCircle2 size={12} className="shrink-0 text-status-success" aria-hidden="true" />
                  ) : (
                    <ListChecks size={12} className="shrink-0 text-accent" aria-hidden="true" />
                  )}
                  <span className="shrink-0">任务</span>
                  <span
                    data-anti-checklist-counter
                    className={clsx(
                      'shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-semibold leading-none tabular-nums',
                      checklistSummary.failedStep
                        ? 'bg-status-danger-soft text-status-danger'
                        : checklistSummary.allCompleted
                          ? 'bg-status-success-soft text-status-success'
                          : 'bg-accent-soft/80 text-accent',
                    )}
                  >
                    {checklistSummary.doneCount}/{checklistSummary.total}
                  </span>
                  {checklistSummary.activeStep && (
                    <span className="hidden min-w-0 truncate text-ink-muted sm:inline">
                      {checklistSummary.activeStep.title}
                    </span>
                  )}
                </button>
              )
            }

            if (id === 'artifacts' && showArtifacts) {
              const previewItems = artifacts.slice(0, 2)
              const extraCount = Math.max(0, artifacts.length - previewItems.length)
              return (
                <div
                  key="artifacts"
                  data-anti-dock-chip="artifacts"
                  data-anti-artifact-bar
                  className="inline-flex max-w-full flex-wrap items-center gap-1 rounded-lg border border-line/75 bg-bg-card px-2 py-0.5 text-[11px]"
                >
                  <button
                    type="button"
                    onClick={() => toggleWidget('artifacts')}
                    className="inline-flex shrink-0 items-center gap-1 py-0.5 text-ink-muted hover:text-ink"
                    title="点击展开全部会话产物"
                  >
                    <FileText size={12} className="text-accent" aria-hidden="true" />
                    <span>产物 {artifacts.length}</span>
                  </button>
                  {previewItems.map(item => (
                    <button
                      key={item.name}
                      type="button"
                      data-anti-artifact-pill={item.name}
                      onClick={() => setExternalArtifact(item)}
                      className="inline-flex max-w-[140px] items-center rounded border border-line/70 bg-bg-soft px-1.5 py-0.5 text-[10px] font-medium text-ink transition-colors hover:border-accent/45 hover:bg-accent-soft/35"
                      title={`预览 ${item.name}`}
                    >
                      <span className="truncate">{item.name}</span>
                    </button>
                  ))}
                  {extraCount > 0 && (
                    <button
                      type="button"
                      onClick={() => toggleWidget('artifacts')}
                      className="rounded px-1 py-0.5 text-[10px] text-ink-muted hover:text-ink"
                      title={`还有 ${extraCount} 个产物，点击展开`}
                    >
                      +{extraCount}
                    </button>
                  )}
                </div>
              )
            }

            return null
          })}
        </div>
      )}
    </div>
  )
}
