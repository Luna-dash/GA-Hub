import { ChatUtilityDock, TranscriptUtilityRail, chatTranscriptClass } from './ChatLayout'
import type { FileTransferBoxProps } from './FileTransferBox'
import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from 'react'
import { ScheduleClockFace, scheduleClockButtonClass } from './ScheduleClockFace'
import { api } from '@/api/client'
import type { ScheduledChat } from '@/api/types'
import { useChatStore, type ChatMsg } from '@/stores/chatStore'
import type { AssistantTranscriptTurn } from '@/utils/assistantTranscript'
import { formatDateTime } from '@/utils/formatTime'
import { useTranscriptViewport } from '@/hooks/useTranscriptViewport'
import { focusChatScrollFromUtilityRail } from '@/utils/utilityRailFocus'
import { useChatPerformanceProbe } from '@/utils/useChatPerformanceProbe'
import { MessageBubble } from './MessageBubble'
import { ConversationCollapseProvider, ConversationCollapseControl } from './ConversationCollapse'
import { ConversationTurnMinimap } from './ConversationTurnMinimap'
import { TranscriptNavDock } from './TranscriptNavDock'
import { VirtualMessageList, type VirtualMessageListHandle } from './VirtualMessageList'
import { Z_LAYERS } from '@/config/zLayers'

// Degraded-landing escape for the projection barrier: if replay_done never
// arrives (e.g. the transport is down and the managed socket keeps retrying),
// declare the barrier failed after this grace period and land with the
// cached view instead of stranding the reader at the top.
const PROJECTION_FAILURE_GRACE_MS = 4000
const PROCESS_CACHE_LIMIT = 200
const sessionProcessCache = new Map<string, Promise<AssistantTranscriptTurn[]>>()

export function clearSessionProcessCache(sessionId?: string | null): void {
  if (!sessionId) {
    sessionProcessCache.clear()
    return
  }
  const prefix = `${sessionId}:`
  for (const key of Array.from(sessionProcessCache.keys())) {
    if (key.startsWith(prefix)) sessionProcessCache.delete(key)
  }
}

function loadSessionProcess(sessionId: string, ordinal: number): Promise<AssistantTranscriptTurn[]> {
  const key = `${sessionId}:${ordinal}`
  const existing = sessionProcessCache.get(key)
  if (existing) return existing
  const pending = api.getSessionMessageProcess(sessionId, ordinal)
    .then((res) => (res.turns ?? []).map((t) => ({
      turn: t.turn,
      summary: t.summary ?? '',
      content: t.content ?? '',
      rawContent: t.rawContent ?? undefined,
    })))
    .catch((err) => {
      sessionProcessCache.delete(key)
      throw err
    })
  if (sessionProcessCache.size >= PROCESS_CACHE_LIMIT) {
    const oldest = sessionProcessCache.keys().next().value
    if (oldest !== undefined) sessionProcessCache.delete(oldest)
  }
  sessionProcessCache.set(key, pending)
  return pending
}

export interface LiveChatTranscriptHandle {
  /** Preserve the existing send behavior: a local submission follows the tail. */
  pinToBottom: () => void
}

interface LiveChatTranscriptProps {
  sessionId: string | null
  sessionError: string
  fileTransfer?: FileTransferBoxProps
  scheduledChats: readonly ScheduledChat[]
  scheduleNow: number
  onCancelSchedule: (task: ScheduledChat) => void
  onRewind: (streamId: string) => void
}

/**
 * Owns the high-frequency live projection and its viewport state. Chat chunks
 * update this leaf without re-rendering LiveChat's composer or page chrome.
 */
export const LiveChatTranscript = forwardRef<LiveChatTranscriptHandle, LiveChatTranscriptProps>(
  function LiveChatTranscript({
    sessionId,
    sessionError,
    fileTransfer,
    scheduledChats,
    scheduleNow,
    onCancelSchedule,
    onRewind,
  }, forwardedRef) {
    const msgs = useChatStore((state) => state.msgs)
    const streaming = useChatStore((state) => state.streaming)
    const resumePolicy = useChatStore((state) => state.resumePolicy)
    const rewindVersion = useChatStore((state) => state.rewindVersion)
    const projectionReady = useChatStore((state) => state.projectionReady)
    const historyStatus = useChatStore((state) => state.historyStatus)
    const historyError = useChatStore((state) => state.historyError)
    const historyHasMore = useChatStore((state) => state.historyHasMore)
    const historyBefore = useChatStore((state) => state.historyBefore)
    const historyHasMoreAfter = useChatStore((state) => state.historyHasMoreAfter)
    const historyAfter = useChatStore((state) => state.historyAfter)
    const historyOutline = useChatStore((state) => state.historyOutline)
    const olderHistoryStatus = useChatStore((state) => state.olderHistoryStatus)
    const olderHistoryError = useChatStore((state) => state.olderHistoryError)
    const newerHistoryStatus = useChatStore((state) => state.newerHistoryStatus)
    const loadingRange = useChatStore((state) => state.loadingRange)
    const retryHistory = useChatStore((state) => state.retryHistory)
    const loadOlderHistory = useChatStore((state) => state.loadOlderHistory)
    const loadNewerHistory = useChatStore((state) => state.loadNewerHistory)
    const loadLatestHistory = useChatStore((state) => state.loadLatestHistory)
    const loadHistoryRange = useChatStore((state) => state.loadHistoryRange)
    const loadingAllHistory = useChatStore((state) => state.loadingAllHistory)
    const allHistoryLoadedItems = useChatStore((state) => state.allHistoryLoadedItems)
    const allHistoryNotice = useChatStore((state) => state.allHistoryNotice)
    const loadAllHistory = useChatStore((state) => state.loadAllHistory)

    // Smart auto-scroll state. Pin only while the user is already near the
    // bottom; otherwise retain their reading position and count new messages.
    const utilityRailRef = useRef<HTMLElement>(null)
    const scrollRef = useRef<HTMLDivElement>(null)
    const [hoveredSchedule, setHoveredSchedule] = useState<{
      task: ScheduledChat
      top: number
      right: number
    } | null>(null)
    const prependingHistoryRef = useRef(false)
    const autoPrefetchCursorRef = useRef<number | null>(null)
    const autoPrefetchAfterCursorRef = useRef<number | null>(null)
    const pendingJumpOrdinalRef = useRef<number | null>(null)
    const virtualListRef = useRef<VirtualMessageListHandle>(null)

    useEffect(() => {
      autoPrefetchCursorRef.current = null
      autoPrefetchAfterCursorRef.current = null
      pendingJumpOrdinalRef.current = null
    }, [sessionId])

    // Decouple user-turn navigation/minimap metadata from assistant streaming text
    // mutations so every live chunk keeps referential equality on nav arrays.
    const userTurnAnchorsRef = useRef<{ index: number; key: string; content: string; ordinal?: number }[]>([])
    const userTurnAnchors = useMemo(() => {
      const next: { index: number; key: string; content: string; ordinal?: number }[] = []
      for (let i = 0; i < msgs.length; i += 1) {
        const message = msgs[i]
        if (message.role !== 'user') continue
        next.push({
          index: i,
          key: chatMessageKey(message),
          content: message.content,
          ordinal: message.ordinal,
        })
      }
      const prev = userTurnAnchorsRef.current
      if (
        prev.length === next.length
        && prev.every((item, idx) =>
          item.index === next[idx].index
          && item.key === next[idx].key
          && item.content === next[idx].content
          && item.ordinal === next[idx].ordinal)
      ) {
        return prev
      }
      userTurnAnchorsRef.current = next
      return next
    }, [msgs])
    const turnMessageIndexes = useMemo(
      () => userTurnAnchors.map((item) => item.index),
      [userTurnAnchors],
    )
    const navEntries = useMemo(() => {
      const msgIdxByOrdinal = new Map<number, number>()
      const turnIdxByMsgIdx = new Map<number, number>()
      userTurnAnchors.forEach((anchor, tIdx) => {
        turnIdxByMsgIdx.set(anchor.index, tIdx)
        if (typeof anchor.ordinal === 'number') msgIdxByOrdinal.set(anchor.ordinal, anchor.index)
      })
      const entries: {
        id: string
        index: number
        label: string
        ordinal?: number
        loadedMsgIndex: number
        loadedTurnIndex: number
      }[] = []
      const maxOutlineOrd = historyOutline.length > 0 ? historyOutline[historyOutline.length - 1].ordinal : -1
      for (let i = 0; i < historyOutline.length; i += 1) {
        const item = historyOutline[i]
        const loadedMsgIndex = msgIdxByOrdinal.get(item.ordinal) ?? -1
        const loadedTurnIndex = loadedMsgIndex >= 0 ? (turnIdxByMsgIdx.get(loadedMsgIndex) ?? -1) : -1
        entries.push({
          id: `outline:${item.ordinal}`,
          index: i + 1,
          label: item.label || `第 ${i + 1} 轮`,
          ordinal: item.ordinal,
          loadedMsgIndex,
          loadedTurnIndex,
        })
      }
      userTurnAnchors.forEach((anchor, tIdx) => {
        if (historyOutline.length > 0 && typeof anchor.ordinal === 'number' && anchor.ordinal <= maxOutlineOrd) {
          return
        }
        const raw = (anchor.content || '').replace(/\s+/g, ' ').trim()
        const snippet = raw.length > 120 ? `${raw.slice(0, 119)}…` : raw
        const idx = entries.length + 1
        entries.push({
          id: anchor.key || `turn-${idx}`,
          index: idx,
          label: snippet || (msgs[anchor.index]?.attachments?.length ? '（图片或附件消息）' : `第 ${idx} 轮`),
          ordinal: anchor.ordinal,
          loadedMsgIndex: anchor.index,
          loadedTurnIndex: tIdx,
        })
      })
      return entries
    }, [historyOutline, userTurnAnchors]) // eslint-disable-line react-hooks/exhaustive-deps -- attachments only read when user text is empty
    const turnCount = navEntries.length
    const minimapTurns = useMemo(
      () => navEntries.map(({ id, index, label }) => ({ id, index, label })),
      [navEntries],
    )

    useChatPerformanceProbe({
      rootRef: scrollRef,
      sessionId,
      historyStatus,
      messages: msgs,
      streaming,
    })

    // Final landing is gated by the projection barrier: cached messages may
    // render, but a running session waits for replay before following latest.
    // Escape hatch: when the barrier never resolves within the grace period
    // (e.g. the transport is down), land with the cached view instead of
    // stranding the reader at the top; a late replay_done keeps that landing
    // (pinning follows live growth, restores keep their anchor).
    const [projectionFailed, setProjectionFailed] = useState(false)
    useEffect(() => {
      setProjectionFailed(false)
      if (!sessionId || projectionReady || historyStatus === 'loading_history') return
      const timer = window.setTimeout(() => setProjectionFailed(true), PROJECTION_FAILURE_GRACE_MS)
      return () => window.clearTimeout(timer)
    }, [sessionId, projectionReady, historyStatus])

    const hasUtilityRail = scheduledChats.length > 0 || turnCount > 0
    const {
      stuckBottom,
      unread,
      activeTurn,
      jumpToBottom,
      collapseToLatest,
      jumpToTurnIndex,
      jumpToTurn,
      followTail,
      invalidateLanding,
    } = useTranscriptViewport({
      sessionId,
      storageKey: 'liveChat.scrollPositions',
      scrollRef,
      utilityRailRef,
      hasUtilityRail,
      resumePolicy,
      hydration: projectionReady
        ? 'ready'
        : (historyStatus === 'loading_history'
          ? 'loading-history'
          : (projectionFailed ? 'failed' : 'replaying')),
      contentRevision: msgs,
      unreadTotalCount: msgs.length,
      unreadMode: 'increment',
      ignoreSavedOnFreshLaunch: true,
      suppressTailFollowRef: prependingHistoryRef,
      recomputeDeps: [turnCount, scheduledChats.length],
      adapter: {
        itemCount: msgs.length,
        getItemKey: (index) => (msgs[index] ? chatMessageKey(msgs[index]) : ''),
        findIndexByKey: (key) => msgs.findIndex((message) => chatMessageKey(message) === key),
        turnItemIndexes: turnMessageIndexes,
        openLatestItemIndex: turnMessageIndexes.at(-1),
        getFirstVisibleIndex: (offsetPx = 48) => virtualListRef.current?.getFirstVisibleIndex(offsetPx) ?? 0,
        getVisibleAnchor: (offsetPx = 48) => virtualListRef.current?.getVisibleAnchor?.(offsetPx) ?? null,
        scrollToItem: (index, options) => virtualListRef.current?.scrollToIndex(index, options),
        hasPrependAnchor: () => virtualListRef.current?.hasPrependAnchor() ?? false,
        releasePrependAnchor: () => virtualListRef.current?.releasePrependAnchor(),
        isSessionCurrent: () => Boolean(sessionId && useChatStore.getState().sessionId === sessionId),
        onReadingStateChange: (reading) => {
          if (sessionId) useChatStore.getState().setReadingOlderHistory(sessionId, reading)
        },
      },
    })

    useImperativeHandle(forwardedRef, () => ({
      pinToBottom: () => {
        if (useChatStore.getState().historyHasMoreAfter) {
          void loadLatestHistory().then(() => {
            requestAnimationFrame(() => followTail())
          })
          return
        }
        followTail()
      },
    }), [followTail, loadLatestHistory])

    const captureHistoryAnchor = useCallback(() => {
      prependingHistoryRef.current = true
      if (virtualListRef.current?.prepareForPrepend()) {
        // Do not let a pending initial landing override the reader’s anchor.
        invalidateLanding()
      }
    }, [invalidateLanding])

    const handleLoadOlderHistory = useCallback(() => loadOlderHistory(captureHistoryAnchor), [loadOlderHistory, captureHistoryAnchor])
    const handleLoadAllHistory = useCallback(() => loadAllHistory(captureHistoryAnchor), [loadAllHistory, captureHistoryAnchor])

    useEffect(() => {
      const targetOrd = pendingJumpOrdinalRef.current
      if (targetOrd === null) return
      const loadedIdx = navEntries.findIndex((entry) => entry.ordinal === targetOrd && entry.loadedTurnIndex >= 0)
      if (loadedIdx < 0) return
      pendingJumpOrdinalRef.current = null
      const loadedTurnIdx = navEntries[loadedIdx].loadedTurnIndex
      requestAnimationFrame(() => jumpToTurnIndex(loadedTurnIdx))
    }, [navEntries, jumpToTurnIndex])

    const handleMinimapSelect = useCallback((navIdx: number) => {
      const entry = navEntries[navIdx]
      if (!entry) return
      if (entry.loadedTurnIndex >= 0) {
        pendingJumpOrdinalRef.current = null
        jumpToTurnIndex(entry.loadedTurnIndex)
        return
      }
      if (typeof entry.ordinal === 'number') {
        pendingJumpOrdinalRef.current = entry.ordinal
        void loadHistoryRange(Math.max(0, entry.ordinal - 4), 60, captureHistoryAnchor)
      }
    }, [navEntries, jumpToTurnIndex, loadHistoryRange, captureHistoryAnchor])

    const activeNavIndex = useMemo(() => {
      if (turnMessageIndexes.length === 0 || navEntries.length === 0) return -1
      const loadedIdx = activeTurn >= 0 ? activeTurn : (stuckBottom ? turnMessageIndexes.length - 1 : 0)
      const matched = navEntries.findIndex((entry) => entry.loadedTurnIndex === loadedIdx)
      if (matched >= 0) return matched
      return stuckBottom ? navEntries.length - 1 : 0
    }, [activeTurn, stuckBottom, turnMessageIndexes.length, navEntries])

    const firstLoadedNavIndex = useMemo(
      () => navEntries.findIndex((entry) => entry.loadedTurnIndex >= 0),
      [navEntries],
    )
    const lastLoadedNavIndex = useMemo(() => {
      for (let i = navEntries.length - 1; i >= 0; i -= 1) {
        if (navEntries[i].loadedTurnIndex >= 0) return i
      }
      return -1
    }, [navEntries])

    const stepNav = useCallback((delta: -1 | 1) => {
      if (delta < 0) {
        if (firstLoadedNavIndex <= 0 || activeNavIndex > firstLoadedNavIndex) {
          jumpToTurn(-1)
        } else if (activeNavIndex > 0) {
          handleMinimapSelect(activeNavIndex - 1)
        }
        return
      }
      if (lastLoadedNavIndex < 0 || activeNavIndex < lastLoadedNavIndex) {
        jumpToTurn(1)
      } else if (activeNavIndex >= 0 && activeNavIndex < turnCount - 1) {
        handleMinimapSelect(activeNavIndex + 1)
      }
    }, [firstLoadedNavIndex, lastLoadedNavIndex, activeNavIndex, turnCount, jumpToTurn, handleMinimapSelect])

    const handleJumpToBottom = useCallback(() => {
      if (historyHasMoreAfter) {
        void loadLatestHistory().then(() => {
          requestAnimationFrame(() => jumpToBottom())
        })
        return
      }
      jumpToBottom()
    }, [historyHasMoreAfter, loadLatestHistory, jumpToBottom])

    const handleVisibleRangeChange = useCallback((range: { start: number; end: number }) => {
      if (historyStatus !== 'ready' || loadingAllHistory) return
      if (
        historyHasMore
        && historyBefore != null
        && olderHistoryStatus === 'idle'
        && range.start <= 6
        && autoPrefetchCursorRef.current !== historyBefore
      ) {
        autoPrefetchCursorRef.current = historyBefore
        void handleLoadOlderHistory()
      }
      if (
        historyHasMoreAfter
        && historyAfter != null
        && newerHistoryStatus === 'idle'
        && msgs.length > 0
        && range.end >= msgs.length - 6
        && autoPrefetchAfterCursorRef.current !== historyAfter
      ) {
        autoPrefetchAfterCursorRef.current = historyAfter
        void loadNewerHistory()
      }
    }, [
      historyStatus,
      loadingAllHistory,
      historyHasMore,
      historyBefore,
      olderHistoryStatus,
      handleLoadOlderHistory,
      historyHasMoreAfter,
      historyAfter,
      newerHistoryStatus,
      msgs.length,
      loadNewerHistory,
    ])

    useEffect(() => {
      if (sessionId && rewindVersion > 0) {
        clearSessionProcessCache(sessionId)
      }
    }, [sessionId, rewindVersion])

    const handleLoadProcess = useCallback(
      (ordinal?: number) => (sessionId && typeof ordinal === 'number'
        ? loadSessionProcess(sessionId, ordinal)
        : Promise.resolve([])),
      [sessionId],
    )

    const renderChatMessage = useCallback((message: ChatMsg, _index: number, meta: { isLast: boolean }) => {
      // system 消息（/btw 回答 role='system'；GA-Hub 通知 source='system'；
      // 自动重试状态 source='chat_error_retry_notice'）保留 system 角色：
      // 琥珀气泡 + "system" 头行，正文不再被塞来源前缀。
      const isSystemBubble = message.role === 'system'
        || message.source === 'system'
        || message.source === 'chat_error_retry_notice'
        || message.source === 'runtime_error_notice'
      const role = (isSystemBubble ? 'system' : message.role) as 'user' | 'assistant' | 'system'
      const tag = !isSystemBubble
        && message.source
        && message.source !== 'webui'
        && message.source !== 'user'
        && message.source !== 'history'
        ? sourceLabel(message.source)
        : undefined
      return (
        <div {...(message.role === 'user' ? { 'data-chat-turn': true } : {})}>
          <MessageBubble
            role={role}
            recoveryNotice={message.recoveryNotice}
            recoveryOffset={message.recoveryOffset}
            content={message.content}
            turnSegments={message.turnSegments}
            streaming={message.streaming}
            stopped={role === 'assistant' ? (message.stopped ?? false) : undefined}
            tagLabel={tag}
            timestamp={message.timestamp}
            startedAt={message.startedAt}
            finishedAt={message.finishedAt}
            attachments={message.attachments}
            streamId={role === 'assistant' ? message.streamId : undefined}
            onRewind={role === 'assistant' ? onRewind : undefined}
            askUserDraftKey={sessionId ? `liveChat:${sessionId}` : undefined}
            askUserInteractive={meta.isLast}
            summaryMode={message.summaryMode}
            summaryDangling={message.summaryDangling}
            finalAskUser={message.finalAskUser}
            processTurns={message.processTurns}
            processTurnCount={message.processTurnCount}
            processOrdinal={message.ordinal}
            onLoadProcess={message.summaryMode && role === 'assistant' && sessionId && typeof message.ordinal === 'number'
              ? handleLoadProcess
              : undefined}
          />
        </div>
      )
    }, [onRewind, sessionId, handleLoadProcess])

    return (
      <ConversationCollapseProvider key={sessionId} onAfterCollapse={collapseToLatest}>
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col">
        <div
          ref={scrollRef}
          data-live-chat-scroll
          data-chat-scope
          tabIndex={-1}
          className={chatTranscriptClass}
        >
          {historyStatus === 'history_error' && (
            <div className="sticky top-0 z-10 mx-auto flex w-fit max-w-full items-center gap-3 rounded-lg border border-status-danger-line bg-status-danger-soft px-3 py-2 text-sm text-status-danger shadow-sm">
              <span>历史消息加载失败：{historyError || '未知错误'}。实时消息仍可继续接收。</span>
              <button type="button" className="ga-btn shrink-0" onClick={retryHistory}>重试</button>
            </div>
          )}
          {historyStatus === 'ready' && (olderHistoryStatus === 'loading' || loadingRange || olderHistoryStatus === 'error' || (historyHasMore && allHistoryNotice)) && (
            <div className="flex flex-col items-center gap-1 pb-2">
              {(olderHistoryStatus === 'loading' || loadingRange) && (
                <div className="flex items-center gap-2 rounded-full border border-line bg-bg-soft px-3 py-1 text-xs text-ink-muted">
                  <div className="h-3 w-3 animate-spin rounded-full border-2 border-line border-t-accent" />
                  <span>{loadingRange ? '正在跳转到指定轮次…' : '正在自动加载更早历史…'}</span>
                </div>
              )}
              {olderHistoryStatus === 'error' && (
                <div className="flex items-center gap-2 text-xs text-status-danger">
                  <span>{olderHistoryError || '加载失败，请重试'}</span>
                  <button type="button" className="ga-btn px-2 py-0.5 text-[11px]" onClick={() => { void handleLoadOlderHistory() }}>
                    重试
                  </button>
                  <button
                    type="button"
                    className="ga-btn px-2 py-0.5 text-[11px]"
                    disabled={loadingAllHistory}
                    onClick={() => { void handleLoadAllHistory() }}
                  >
                    {loadingAllHistory ? `加载中 (${allHistoryLoadedItems})` : '加载全部'}
                  </button>
                </div>
              )}
              {allHistoryNotice && <span role="status" className="text-xs text-ink-muted">{allHistoryNotice}</span>}
            </div>
          )}
          {sessionError && msgs.length === 0 && (
            <div className="flex h-full items-center justify-center text-sm text-status-danger">会话初始化失败：{sessionError}</div>
          )}
          {!sessionError && historyStatus === 'loading_history' && msgs.length === 0 && (
            <div className="flex h-full flex-col items-center justify-center gap-3 text-sm text-ink-faint">
              <div className="h-6 w-6 animate-spin rounded-full border-2 border-line border-t-accent" />
              <div>正在恢复历史对话…</div>
            </div>
          )}
          {!sessionError && historyStatus !== 'loading_history' && historyStatus !== 'history_error' && msgs.length === 0 && (
            <div className="flex h-full items-center justify-center text-sm text-ink-faint">
              开始一段对话，或粘贴一张图问个问题。
            </div>
          )}
          <VirtualMessageList
            key={sessionId}
            ref={virtualListRef}
            items={msgs}
            scrollRef={scrollRef}
            pinnedToBottom={stuckBottom && !historyHasMoreAfter}
            cacheScope={sessionId ? `chat:${sessionId}` : undefined}
            itemKey={chatMessageKey}
            estimateSize={estimateChatMessageSize}
            renderItem={renderChatMessage}
            onVisibleRangeChange={handleVisibleRangeChange}
          />
          {historyStatus === 'ready' && (newerHistoryStatus === 'loading' || newerHistoryStatus === 'error') && (
            <div className="flex flex-col items-center gap-1 pt-2">
              {newerHistoryStatus === 'loading' && (
                <div className="flex items-center gap-2 rounded-full border border-line bg-bg-soft px-3 py-1 text-xs text-ink-muted">
                  <div className="h-3 w-3 animate-spin rounded-full border-2 border-line border-t-accent" />
                  <span>正在自动加载后续历史…</span>
                </div>
              )}
              {newerHistoryStatus === 'error' && (
                <div className="flex items-center gap-2 text-xs text-status-danger">
                  <span>后续历史加载失败</span>
                  <button type="button" className="ga-btn px-2 py-0.5 text-[11px]" onClick={() => { void loadNewerHistory() }}>
                    重试
                  </button>
                </div>
              )}
            </div>
          )}
        </div>

        <ConversationCollapseControl />
        <ChatUtilityDock fileTransfer={fileTransfer}>
          {(scheduledChats.length > 0 || turnCount > 0) && (
            <TranscriptUtilityRail
              railRef={utilityRailRef}
              onPointerDown={(event) => focusChatScrollFromUtilityRail(event, scrollRef.current)}
              topSlot={scheduledChats.length > 0 ? (
                <div data-chat-wheel-independent className="min-h-0 max-h-[42%] w-full space-y-1.5 overflow-y-auto overscroll-contain pr-0.5" aria-label="待发送定时消息">
                  {scheduledChats.map((task) => {
                    const countdown = formatCompactScheduleCountdown(task.scheduled_for, scheduleNow)
                    return (
                      <button
                        key={task.id}
                        type="button"
                        onClick={() => onCancelSchedule(task)}
                        onMouseEnter={(event) => {
                          const rect = event.currentTarget.getBoundingClientRect()
                          setHoveredSchedule({ task, top: rect.top, right: window.innerWidth - rect.left + 10 })
                        }}
                        onMouseLeave={() => setHoveredSchedule(null)}
                        onFocus={(event) => {
                          const rect = event.currentTarget.getBoundingClientRect()
                          setHoveredSchedule({ task, top: rect.top, right: window.innerWidth - rect.left + 10 })
                        }}
                        onBlur={() => setHoveredSchedule(null)}
                        className={`${scheduleClockButtonClass} block aspect-square w-full text-accent transition-[background-color,transform] hover:scale-[1.03]`}
                        aria-label={`${countdown}后发送；悬停查看消息；点击取消`}
                      >
                        <ScheduleClockFace pending />
                        <span aria-hidden="true" className="absolute inset-x-0 bottom-[17%] whitespace-nowrap text-center text-xs font-semibold leading-none tabular-nums text-ink">
                          {countdown}
                        </span>
                      </button>
                    )
                  })}
                </div>
              ) : undefined}
              minimap={turnCount > 1 ? (
                <ConversationTurnMinimap
                  items={minimapTurns}
                  activeIndex={activeNavIndex >= 0 ? activeNavIndex : (stuckBottom ? Math.max(0, turnCount - 1) : 0)}
                  onSelect={handleMinimapSelect}
                />
              ) : null}
              navDock={turnCount > 0 ? (
                <TranscriptNavDock
                  stuckBottom={stuckBottom && !historyHasMoreAfter}
                  canPrev={activeNavIndex > 0}
                  canNext={activeNavIndex >= 0 && activeNavIndex < turnCount - 1}
                  unread={unread}
                  onJumpToBottom={handleJumpToBottom}
                  onPrev={() => stepNav(-1)}
                  onNext={() => stepNav(1)}
                />
              ) : null}
            />
          )}
        </ChatUtilityDock>

        {hoveredSchedule && scheduledChats.some((task) => task.id === hoveredSchedule.task.id) && (
          <div
            data-schedule-tooltip
            role="tooltip"
            className="pointer-events-none fixed w-72 -translate-y-1 rounded-xl border border-line bg-bg-card/95 p-3 text-left shadow-xl backdrop-blur"
            style={{ top: Math.max(12, hoveredSchedule.top), right: hoveredSchedule.right, zIndex: Z_LAYERS.tooltip }}
          >
            <div className="mb-2 flex items-center justify-between gap-3 text-xs text-ink-muted">
              <span>{formatCompactScheduleCountdown(hoveredSchedule.task.scheduled_for, scheduleNow)}后发送</span>
              <time>{formatDateTime(hoveredSchedule.task.scheduled_for)}</time>
            </div>
            <p className="max-h-48 overflow-hidden whitespace-pre-wrap break-words text-sm leading-5 text-ink">
              {hoveredSchedule.task.text || '（仅附件）'}
            </p>
            {hoveredSchedule.task.images.length > 0 && (
              <div className="mt-2 text-xs text-ink-muted">附件 {hoveredSchedule.task.images.length} 个</div>
            )}
            <div className="mt-2 text-[11px] text-ink-faint">点击图标可取消定时发送</div>
          </div>
        )}
      </div>
      </ConversationCollapseProvider>
    )
  },
)

function chatMessageKey(message: ChatMsg): string {
  const identity = message.streamId || message.pendingWebuiId
  if (identity) return `${message.runId || "legacy"}:${message.role}:${identity}`
  const source = `${message.role}|${message.source ?? ''}|${message.timestamp ?? ''}|${message.content.length}|${message.content.slice(0, 256)}|${message.content.slice(-256)}`
  let hash = 2_166_136_261
  for (let cursor = 0; cursor < source.length; cursor += 1) {
    hash ^= source.charCodeAt(cursor)
    hash = Math.imul(hash, 16_777_619)
  }
  return `${message.role}:local:${(hash >>> 0).toString(36)}`
}

function estimateChatMessageSize(message: ChatMsg): number {
  if (message.role === 'assistant' && message.summaryMode) {
    const sample = message.content.length > 4000 ? message.content.slice(-4000) : message.content
    const lineCount = sample.split('\n').length + Math.ceil(sample.length / 90)
    const processHeaderExtra = (message.processTurnCount ?? 0) > 0 ? 44 : 0
    return Math.min(640, 94 + processHeaderExtra + Math.min(22, lineCount) * 22 + 8)
  }
  const hasCollapsedTurns = message.role === 'assistant'
    && Array.isArray(message.turnSegments)
    && message.turnSegments.length > 1
  // Multi-turn assistant bubbles collapse earlier tool turns behind a fold bar;
  // estimate from the trailing visible conclusion segment instead of megabytes of raw logs.
  const visibleText = hasCollapsedTurns
    ? (message.turnSegments![message.turnSegments!.length - 1] || '')
    : (message.content || '')
  const sample = visibleText.length > 4000 ? visibleText.slice(-4000) : visibleText
  const lineCount = sample.split('\n').length + Math.ceil(sample.length / 90)
  const base = message.role === 'user' ? 52 : (hasCollapsedTurns ? 132 : 94)
  const lineHeight = message.role === 'user' ? 24 : 22
  const attachmentExtra = message.attachments?.length ? 120 : 0
  if (message.role === 'user') {
    return Math.min(248, base + Math.min(8, lineCount) * lineHeight + attachmentExtra + 8)
  }
  return Math.min(640, base + Math.min(22, lineCount) * lineHeight + attachmentExtra + 8)
}

function formatCompactScheduleCountdown(scheduledFor: number, now: number): string {
  const minutes = Math.max(0, Math.ceil((scheduledFor * 1000 - now) / 60_000))
  if (minutes < 60) return `${minutes}分`
  const hours = minutes / 60
  if (hours < 24) return `${Number(hours.toFixed(1))}时`
  const days = hours / 24
  return `${Number(days.toFixed(1))}天`
}

function sourceLabel(source: string): string {
  switch (source) {
    case 'autonomous':
    case 'reflect':
      return '🤖 [自主进化触发]'
    case 'feishu':
      return '🪽 [飞书]'
    case 'wechat':
      return '💬 [微信]'
    case 'task':
      return '📋 [任务模式]'
    case 'scheduled_task':
      return '⏰ [定时任务]'
    case 'auto_continue':
      return '🔁 [自动继续]'
    case 'chat_error_retry':
    case 'chat_error_retry_notice':
      return '[自动重试]'
    default:
      return `[${source}]`
  }
}
