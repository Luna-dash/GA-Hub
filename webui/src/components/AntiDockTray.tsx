import { useEffect, useRef, useState, type RefObject } from 'react'
import {
  CircleHelp,
  Clock,
  PauseCircle,
  ShieldAlert,
} from 'lucide-react'
import clsx from 'clsx'
import type {
  AntiApprovalPrompt,
  AntiQueuedPromptItem,
} from '@/api/client'
import { AntiApprovalDock } from '@/components/AntiApprovalDock'
import { AntiQueuedDock } from '@/components/AntiQueuedDock'

export type AntiDockWidgetId = 'approval' | 'queue'

export interface AntiDockTrayProps {
  sessionId: string
  hasActiveRun: boolean
  onLayoutChange?: () => void
  className?: string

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
}

export function AntiDockTray({
  sessionId,
  hasActiveRun,
  onLayoutChange,
  className,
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
}: AntiDockTrayProps) {
  const showApproval = Boolean(approval)
  const showQueue = queueItems.length > 0

  const visibleWidgets: AntiDockWidgetId[] = []
  if (showApproval) visibleWidgets.push('approval')
  if (showQueue) visibleWidgets.push('queue')

  const pickDefaultExpanded = (): AntiDockWidgetId | null => {
    if (showApproval) return 'approval'
    if (showQueue) return 'queue'
    return null
  }

  const [expandedWidget, setExpandedWidget] = useState<AntiDockWidgetId | null>(() => pickDefaultExpanded())
  const [userMinimized, setUserMinimized] = useState(false)

  const prevSessionRef = useRef(sessionId)
  const prevApprovalIdRef = useRef<string | null>(approval?.id ?? null)
  const prevHadQueueRef = useRef(showQueue)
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
      prevHadQueueRef.current = showQueue
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId])

  // Clear expandedWidget if the widget disappears; auto-promote next high-priority widget unless user minimized.
  useEffect(() => {
    if (expandedWidget && !visibleWidgets.includes(expandedWidget)) {
      setExpandedWidget(userMinimized ? null : pickDefaultExpanded())
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expandedWidget, showApproval, showQueue])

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
    } else if (!prevHadQueueRef.current && showQueue && !showApproval && !userMinimized) {
      setExpandedWidget('queue')
    }
    prevHadQueueRef.current = showQueue
  }, [pendingEditItem, showQueue, showApproval, userMinimized])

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
    return null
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

  return (
    <div
      ref={trayRef}
      data-anti-dock-tray
      className={clsx('mx-3 mt-1.5 flex shrink-0 flex-col gap-1.5', className)}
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

            return null
          })}
        </div>
      )}
    </div>
  )
}
