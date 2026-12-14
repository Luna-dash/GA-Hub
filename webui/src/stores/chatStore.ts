import { belongsToRun, upsertRetryNotice, applySnapshot, historyToMessages, coalesceArchiveRuns, timestampsOverlap, removeArchivedSnapshotOverlap, pairsDescribeSameTurn, livePositionKey, mergeRunReply, mergeLive, orderConversationTurns, mergeSessionSnapshot, settleSnapshot, updateLogicalReply, applyEvent as applyMessageEvent, reduceEvent, ensureRetryStartNotice, anyStreaming, type ChatMsg, type ChatMsgRole } from '@/utils/messageModel'
export { historyToMessages, mergeSessionSnapshot, orderConversationTurns } from '@/utils/messageModel'
export type { ChatMsg, ChatMsgRole } from '@/utils/messageModel'
// chatStore — session-scoped live-chat state shared across page remounts.
//
// LiveChat starts the store for the selected Hub session. A session change
// snapshots the old projection and rebinds the cached target projection; its
// cursor socket resumes only missed events. Ordinary SPA navigation leaves the
// selected session connected so its in-memory stream can survive a page
// remount. The socket is receive-only: submit and abort use the session HTTP
// API, while first-load history hydration comes from GA's archive projection.
//
// State model:
//   - msgs is an ordered list of UI bubbles. Each assistant bubble carries
//     its `streamId` so successive {next} chunks can mutate the same
//     bubble. User bubbles do too (so we can disambiguate which user
//     prompt each assistant reply belongs to). webui-source bubbles are
//     pre-added on submit (with image previews) and adopt the streamId
//     when the matching `started` event arrives.

import { create } from 'zustand'
import { useDraftStore } from './draftStore'
import { subscribeWithSelector } from 'zustand/middleware'
import type {
  ChatEventCursor,
  ChatStreamSnapshot,
  ChatWSOut,
  ConversationMessage,
  SessionMessageProjection,
  TranscriptOutlineItem,
} from '@/api/types'
import { api, ChatSocket } from '@/api/client'
import type { PasteAttachment } from '@/api/types'
import { extractErrorMessage } from '@/utils/errors'
import { type ViewportResumePolicy } from '@/utils/conversationViewport'

interface SessionView {
  readingOlderHistory: boolean
  msgs: ChatMsg[]
  streaming: boolean
  /** Final landing policy for the next activation of this session. */
  resumePolicy: ViewportResumePolicy
  /** True only after the current history/snapshot/replay projection is complete. */
  projectionReady: boolean
  historyStatus: ChatState['historyStatus']
  historyError: string | null
  historyRevision: string | null
  historyHasMore: boolean
  historyBefore: number | null
  historyHasMoreAfter?: boolean
  historyAfter?: number | null
  historyOutline?: TranscriptOutlineItem[]
  historyTotal?: number
  olderHistoryStatus: ChatState['olderHistoryStatus']
  olderHistoryError: string | null
  lastAccessedAt: number
}

interface ChatState {
  msgs: ChatMsg[]
  conn: 'connecting' | 'open' | 'closed'
  streaming: boolean              // true if any stream still receiving
  /** Policy used when this session next becomes visible. */
  resumePolicy: ViewportResumePolicy
  /** Cached messages may render before reconnect replay is complete. */
  projectionReady: boolean
  retryPending: boolean           // true while a recoverable error retry is backing off (abortable, but coordinator reports idle)
  historyStatus: 'idle' | 'loading_history' | 'ready' | 'history_error'
  historyError: string | null
  historyRevision: string | null
  historyHasMore: boolean
  historyBefore: number | null
  historyHasMoreAfter: boolean
  historyAfter: number | null
  historyOutline: TranscriptOutlineItem[]
  historyTotal: number
  olderHistoryStatus: 'idle' | 'loading' | 'error'
  olderHistoryError: string | null
  newerHistoryStatus: 'idle' | 'loading' | 'error'
  loadingRange: boolean
  /** True while 「加载全部历史」 sweeps every remaining page in the background. */
  loadingAllHistory: boolean
  /** Approximate count of messages added by the full-history sweep. */
  allHistoryLoadedItems: number
  allHistoryNotice: string | null
  readingOlderHistory: boolean
  /** Monotonic counter bumped on rewind so view caches (e.g. process turns) invalidate. */
  rewindVersion: number
  setReadingOlderHistory: (sessionId: string, reading: boolean) => void
  sock: ChatSocket | null
  sessionId: string | null
  /** Per-session in-memory projections make switching instant; WS replay catches them up. */
  sessionViews: Record<string, SessionView>

  start: (sessionId: string, options?: { forceHistory?: boolean; replaceLiveOnHistory?: boolean }) => void
  retryHistory: () => void
  reloadAfterRewind: () => void
  loadOlderHistory: (beforePrepend?: () => void) => Promise<void>
  loadNewerHistory: () => Promise<void>
  loadLatestHistory: () => Promise<void>
  loadHistoryRange: (startOrdinal: number, turns?: number, beforePrepend?: () => void) => Promise<boolean>
  /** Page back from the newest edge until the whole archive is loaded. */
  loadAllHistory: (beforePrepend?: () => void) => Promise<void>
  dropSessionView: (sessionId: string) => void
  /** Clear streaming protection on a parked session once the backend reports it idle. */
  settleInactiveSessionView: (runtime: Extract<ChatWSOut, { type: 'session_runtime' }>) => void
  /**
   * Tear down the live connection and local projection state (session
   * unbind / app-level logout). This does NOT abort a running task —
   * task abort is the session HTTP API (api.abortSession), see LiveChat.
   */
  teardown: () => void

  /** Stage a local user bubble before LiveChat submits through session HTTP. */
  stageWebui: (text: string, atts: PasteAttachment[]) => string
  /** Remove that exact bubble if HTTP submission fails before server adoption. */
  rollbackWebui: (stageId: string) => void

  /** Wipe local view (used by /new). Doesn't talk to the server. */
  clearLocal: () => void
  /**
   * Push a system / banner bubble (e.g. /new ack, LLM switched, import ack).
   * With a key from {@link noticeKeys}, repeated pushes reuse one bubble
   * (id `sys:<key>`) instead of appending.
   */
  pushSystem: (content: string, stableKey?: NoticeKey) => void
  /** Replace the visible transcript after a native conversation restore.
   *
   * No production caller since the restore UI was retired (2026-09-15): an
   * archive now becomes a session of its own and the chat page hydrates it
   * through the ordinary history load. Kept because chatStore.test.ts pins its
   * atomic-replacement semantics. */
  restoreVisibleConversation: (messages: readonly ConversationMessage[], notice: string) => void
}

// LiveChat shows the user's own webui session + admin-side flows
// (autonomous evolution, reflect, /llm internal). Keep legacy IM messages
// out of this transcript so existing history stays scoped to its source.
/**
 * Reusable ("stable") system-notice bubbles: one key rewrites one bubble in
 * place (streamId `sys:<key>`) instead of appending, so repeating an action
 * never spams duplicates. Register every new key here to keep the full set
 * enumerable and call sites type-checked.
 */
export const noticeKeys = {
  llmSwitch: 'llm-switch',
  llmSwitchFail: 'llm-switch-fail',
  projectSwitchFail: 'project-switch-fail',
  sendBlocked: 'send-blocked',
  sessionCreateFail: 'session-create-fail',
  rollback: 'rollback',
  rollbackBlocked: 'rollback-blocked',
  stopNone: 'stop-none',
} as const

export type NoticeKey = (typeof noticeKeys)[keyof typeof noticeKeys]

/**
 * Insert or update recovery status inside the explicitly identified answer.
 * Status stays separate from model content and does not create a notice bubble.
 */
const runtime = {
  /** 递增使 start() 里旧的异步回调（历史加载等）失效 */
  historyGeneration: 0,
  historyAbort: null as AbortController | null,
  olderHistoryAbort: null as AbortController | null,
  newerHistoryAbort: null as AbortController | null,
  rangeHistoryAbort: null as AbortController | null,
  allHistoryOwner: null as symbol | null,
  /** 当前连接的节流清理器（flush 尾巴 + 定时器），start 切换时先结算 */
  liveCleanup: null as (() => void) | null,
  webuiStageSequence: 0,
  /** 手动停止的痕迹：aborted 时仍在流的 streamId → abort 时刻。压制 abort
   *  引发的 stream_error 余波误报，持续到该流的 done 到达为止（真错误发生
   *  在别的 stream 上不受影响）；teardown/dropSessionView 时清空。 */
  abortedStreams: new Map<string, number>(),
  /** 每会话 WS 游标：跨 teardown 保留，重连只补增量事件 */
  sessionCursors: new Map<string, ChatEventCursor>(),
  /** True while an authoritative post-rewind history reload is in flight. */
  reloadingAfterRewind: false,
}

function commitCursor(sessionId: string, event: ChatWSOut): void {
  if (typeof event.event_id !== 'number' || !event.epoch) return
  const current = runtime.sessionCursors.get(sessionId)
  if (!current || current.epoch !== event.epoch || event.event_id > current.event_id) {
    runtime.sessionCursors.set(sessionId, { event_id: event.event_id, epoch: event.epoch })
  }
}

function sessionSocketPath(sessionId: string): string {
  const base = `/ws/sessions/${encodeURIComponent(sessionId)}`
  const cursor = runtime.sessionCursors.get(sessionId)
  const query = new URLSearchParams({ delta: '1' })
  if (cursor) {
    query.set('after_event_id', String(cursor.event_id))
    query.set('epoch', cursor.epoch)
  }
  return `${base}?${query.toString()}`
}

/** Apply a single server event to the message list. */

export function applyEvent(prev: ChatMsg[], evt: ChatWSOut): ChatMsg[] {
  return applyMessageEvent(prev, evt, runtime.abortedStreams)
}
const HISTORY_PAGE_MAX_CHARS = 1_600_000
const HISTORY_SUMMARY_PAGE_TURNS = 60
const MAX_CACHED_SESSION_VIEWS = 2
const MAX_CACHED_SESSION_CHARS = 3_200_000
export const MAX_ACTIVE_SESSION_MSGS = 300
export const MAX_ACTIVE_SESSION_CHARS = 2_400_000
const MAX_LOAD_ALL_CHARS = 5_000_000

function messageCharCount(message: ChatMsg): number {
  let chars = message.content.length
  if (message.turnSegments) {
    let segChars = 0
    for (const seg of message.turnSegments) segChars += seg.length
    if (segChars > chars) chars = segChars
  }
  if (message.segments) {
    let partChars = 0
    for (const seg of message.segments) partChars += seg.content.length
    if (partChars > chars) chars = partChars
  }
  return chars
}

/**
 * Bound active-session `msgs` to prevent unbounded growth in long-running chats
 * while keeping `historyBefore`/`historyHasMore` pointed at the exact eviction
 * boundary so older turns remain re-fetchable via `loadOlderHistory`.
 */
export function pruneActiveMessagesWindow(
  msgs: ChatMsg[],
  historyHasMore: boolean,
  historyBefore: number | null,
  limits: { maxMsgs?: number; maxChars?: number } = {},
): { msgs: ChatMsg[]; historyHasMore: boolean; historyBefore: number | null } {
  const maxMsgs = limits.maxMsgs ?? MAX_ACTIVE_SESSION_MSGS
  const maxChars = limits.maxChars ?? MAX_ACTIVE_SESSION_CHARS
  let totalChars = msgs.reduce((sum, message) => sum + messageCharCount(message), 0)
  if (msgs.length <= maxMsgs && totalChars <= maxChars) {
    return { msgs, historyHasMore, historyBefore }
  }

  let dropCount = 0
  let lastEvictedHistoryOrdinal: number | null = null
  let droppedNonHistory = false
  while (
    dropCount < msgs.length
    && msgs[dropCount]?.source === 'history'
    && ((msgs.length - dropCount) > maxMsgs || totalChars > maxChars)
  ) {
    const evicted = msgs[dropCount]
    if (typeof evicted.ordinal === 'number') {
      lastEvictedHistoryOrdinal = evicted.ordinal
    }
    totalChars -= messageCharCount(evicted)
    dropCount += 1
  }

  // Also cap long single-session live conversations so Renderer RAM never grows unboundedly,
  // while always preserving at least the latest 2 messages and any actively streaming message.
  while (
    (msgs.length - dropCount) > 2
    && !msgs[dropCount]?.streaming
    && ((msgs.length - dropCount) > maxMsgs || totalChars > maxChars)
  ) {
    const evicted = msgs[dropCount]
    if (typeof evicted.ordinal === 'number') {
      lastEvictedHistoryOrdinal = evicted.ordinal
    }
    totalChars -= messageCharCount(evicted)
    dropCount += 1
    droppedNonHistory = true
  }

  if (dropCount === 0) {
    return { msgs, historyHasMore, historyBefore }
  }

  const kept = msgs.slice(dropCount)
  const firstRemainingHistory = kept.find((message) => message.source === 'history' && typeof message.ordinal === 'number')
  let nextBefore = historyBefore
  let nextHasMore = historyHasMore || droppedNonHistory
  if (typeof firstRemainingHistory?.ordinal === 'number') {
    nextBefore = historyBefore == null
      ? firstRemainingHistory.ordinal
      : Math.max(historyBefore, firstRemainingHistory.ordinal)
    nextHasMore = true
  } else if (lastEvictedHistoryOrdinal !== null) {
    const exclusiveBoundary = lastEvictedHistoryOrdinal + 1
    nextBefore = historyBefore == null ? exclusiveBoundary : Math.max(historyBefore, exclusiveBoundary)
    nextHasMore = true
  }
  return { msgs: kept, historyHasMore: nextHasMore, historyBefore: nextBefore }
}

function sessionViewChars(view: SessionView): number {
  return view.msgs.reduce((total, message) => total + messageCharCount(message), 0)
}

function pruneSessionViews(views: Record<string, SessionView>): Record<string, SessionView> {
  const entries = Object.entries(views)
  const prioritized = [
    ...entries.filter(([, view]) => view.streaming).sort(([, left], [, right]) => right.lastAccessedAt - left.lastAccessedAt),
    ...entries.filter(([, view]) => !view.streaming).sort(([, left], [, right]) => right.lastAccessedAt - left.lastAccessedAt),
  ]

  const kept = new Map<string, SessionView>()
  let retainedChars = 0
  for (const [sessionId, view] of prioritized) {
    if (kept.size >= MAX_CACHED_SESSION_VIEWS) break
    const chars = sessionViewChars(view)
    if (chars > MAX_CACHED_SESSION_CHARS || retainedChars + chars > MAX_CACHED_SESSION_CHARS) continue
    kept.set(sessionId, view)
    retainedChars += chars
  }
  return Object.fromEntries(kept)
}

export function prependUniqueHistory(older: ChatMsg[], current: ChatMsg[]): ChatMsg[] {
  const seen = new Set<string>()
  const archive = [...older, ...current.filter((m) => m.source === 'history')].filter((message) => {
    // Grouped runs may overlap but carry additional segments: dedup inside
    // coalesceArchiveRuns rather than throwing away the entire later group.
    if (message.runId || !message.streamId) return true
    const key = `${message.streamId}\u0000${message.role}`
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
  return mergeLive(coalesceArchiveRuns(archive), current.filter((m) => m.source !== 'history'))
}

function mergeHistoryWindow(fetched: ChatMsg[], current: ChatMsg[]): ChatMsg[] {
  const byIdentity = new Map<string, ChatMsg>()
  for (const msg of [...current.filter((m) => m.source === 'history'), ...fetched]) {
    const key = msg.ordinal !== undefined
      ? `ord:${msg.ordinal}:${msg.role}:${msg.streamId ?? ''}`
      : (msg.streamId ? `sid:${msg.streamId}:${msg.role}` : `raw:${byIdentity.size}`)
    if (!byIdentity.has(key)) byIdentity.set(key, msg)
  }
  const archive = Array.from(byIdentity.values()).sort((a, b) => (a.ordinal ?? 0) - (b.ordinal ?? 0))
  return mergeLive(coalesceArchiveRuns(archive), current.filter((m) => m.source !== 'history'))
}

function loadedOrdinalBounds(msgs: ChatMsg[]): { min: number; max: number } | null {
  let min: number | null = null
  let max: number | null = null
  for (const msg of msgs) {
    if (msg.source !== 'history' || typeof msg.ordinal !== 'number') continue
    if (min === null || msg.ordinal < min) min = msg.ordinal
    if (max === null || msg.ordinal > max) max = msg.ordinal
  }
  return min !== null && max !== null ? { min, max } : null
}

function pruneHistoryTailWindow(
  msgs: ChatMsg[],
  maxMessages = MAX_ACTIVE_SESSION_MSGS,
  maxChars = MAX_ACTIVE_SESSION_CHARS,
): { msgs: ChatMsg[]; trimmed: boolean } {
  const historyOnly = msgs.filter((m) => m.source === 'history')
  const liveOnly = msgs.filter((m) => m.source !== 'history')
  if (historyOnly.length <= maxMessages) {
    let chars = 0
    for (const m of historyOnly) chars += messageCharCount(m)
    if (chars <= maxChars) return { msgs, trimmed: false }
  }
  const kept: ChatMsg[] = []
  let chars = 0
  for (const m of historyOnly) {
    const c = messageCharCount(m)
    if (kept.length > 0 && (kept.length >= maxMessages || chars + c > maxChars)) break
    kept.push(m)
    chars += c
  }
  if (kept.length >= historyOnly.length) return { msgs, trimmed: false }
  return { msgs: [...kept, ...liveOnly], trimmed: true }
}

function windowAfterLiveUpdate(state: ChatState, msgs: ChatMsg[]) {
  if (state.readingOlderHistory || state.loadingAllHistory || state.olderHistoryStatus === 'loading' || state.historyHasMoreAfter) {
    return { msgs, historyHasMore: state.historyHasMore, historyBefore: state.historyBefore }
  }
  return pruneActiveMessagesWindow(msgs, state.historyHasMore, state.historyBefore)
}

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => { setTimeout(resolve, ms) })
}

export const useChatStore = create<ChatState>()(subscribeWithSelector((set, get) => ({
  msgs: [],
  conn: 'connecting',
  streaming: false,
  resumePolicy: 'open-latest',
  projectionReady: false,
  retryPending: false,
  historyStatus: 'idle',
  historyError: null,
  historyRevision: null,
  historyHasMore: false,
  historyBefore: null,
  historyHasMoreAfter: false,
  historyAfter: null,
  historyOutline: [],
  historyTotal: 0,
  olderHistoryStatus: 'idle',
  olderHistoryError: null,
  newerHistoryStatus: 'idle',
  loadingRange: false,
  loadingAllHistory: false,
  allHistoryLoadedItems: 0,
  allHistoryNotice: null,
  readingOlderHistory: false,
  rewindVersion: 0,
  sock: null,
  setReadingOlderHistory: (sessionId, reading) => set((st) => (
    st.sessionId === sessionId && st.readingOlderHistory !== reading ? { readingOlderHistory: reading } : st
  )),
  sessionId: null,
  sessionViews: {},

  start: (sessionId, options) => {
    const forceHistory = options?.forceHistory === true
    const replaceLiveOnHistory = options?.replaceLiveOnHistory === true
    let current = get()
    if (!forceHistory && current.sock && current.sessionId === sessionId && current.historyStatus !== 'history_error') return

    // Commit the previous connection's throttled tail while its session is
    // still current, then invalidate every delayed callback it owns.
    runtime.liveCleanup?.()
    runtime.liveCleanup = null
    current = get()
    current.sock?.close()
    runtime.olderHistoryAbort?.abort()
    runtime.olderHistoryAbort = null
    runtime.newerHistoryAbort?.abort()
    runtime.newerHistoryAbort = null
    runtime.rangeHistoryAbort?.abort()
    runtime.rangeHistoryAbort = null

    const switching = current.sessionId !== sessionId
    if (switching) {
      runtime.allHistoryOwner = null
    }
    const sessionViews = { ...current.sessionViews }
    if (current.sessionId && switching) {
      const previousView: SessionView = {
        readingOlderHistory: current.readingOlderHistory,
        msgs: current.msgs,
        streaming: current.streaming,
        resumePolicy: current.streaming ? 'follow-latest' : 'restore-position',
        projectionReady: current.projectionReady,
        historyStatus: current.historyStatus,
        historyError: current.historyError,
        historyRevision: current.historyRevision,
        historyHasMore: current.historyHasMore,
        historyBefore: current.historyBefore,
        historyHasMoreAfter: current.historyHasMoreAfter,
        historyAfter: current.historyAfter,
        historyOutline: current.historyOutline,
        historyTotal: current.historyTotal,
        olderHistoryStatus: current.olderHistoryStatus === 'loading' ? 'idle' : current.olderHistoryStatus,
        olderHistoryError: current.olderHistoryError,
        lastAccessedAt: Date.now(),
      }
      sessionViews[current.sessionId] = previousView
    }
    const cached = switching ? sessionViews[sessionId] : undefined
    if (switching) delete sessionViews[sessionId]
    const resumeCachedView = !forceHistory && switching && cached?.historyStatus === 'ready'
    set({
      msgs: orderConversationTurns(switching ? (cached?.msgs ?? []) : current.msgs),
      streaming: switching ? (cached?.streaming ?? false) : current.streaming,
      resumePolicy: switching
        ? (cached?.resumePolicy ?? (cached?.streaming ? 'follow-latest' : 'restore-position'))
        : current.resumePolicy,
      projectionReady: false,
      retryPending: false,
      historyStatus: resumeCachedView ? cached.historyStatus : 'loading_history',
      historyError: resumeCachedView ? cached.historyError : null,
      historyRevision: resumeCachedView ? cached.historyRevision : null,
      historyHasMore: resumeCachedView ? cached.historyHasMore : false,
      historyBefore: resumeCachedView ? cached.historyBefore : null,
      historyHasMoreAfter: resumeCachedView ? (cached.historyHasMoreAfter ?? false) : false,
      historyAfter: resumeCachedView ? (cached.historyAfter ?? null) : null,
      historyOutline: resumeCachedView ? (cached.historyOutline ?? []) : [],
      historyTotal: resumeCachedView ? (cached.historyTotal ?? 0) : 0,
      olderHistoryStatus: resumeCachedView ? cached.olderHistoryStatus : 'idle',
      olderHistoryError: resumeCachedView ? cached.olderHistoryError : null,
      newerHistoryStatus: 'idle',
      loadingRange: false,
      loadingAllHistory: runtime.allHistoryOwner !== null,
      allHistoryLoadedItems: switching || forceHistory ? 0 : current.allHistoryLoadedItems,
      allHistoryNotice: switching || forceHistory ? null : current.allHistoryNotice,
      readingOlderHistory: switching ? (cached?.readingOlderHistory ?? false) : current.readingOlderHistory,
      sessionViews: pruneSessionViews(sessionViews),
      // Like the Tauri desktop, switching only rebinds the already-live
      // per-session projection.  The cursor WebSocket catches up events that
      // arrived while this session was hidden; archive hydration is only for
      // a session whose projection has never been loaded.
    })

    const generation = ++runtime.historyGeneration
    runtime.reloadingAfterRewind = replaceLiveOnHistory
    runtime.historyAbort?.abort()
    const abort = new AbortController()
    runtime.historyAbort = abort
    let historyReady = resumeCachedView
    const bufferedEvents: ChatWSOut[] = []

    const devTrace = (source: 'hydrate' | 'snapshot' | 'replay' | 'live', eventType: string) => {
      if (import.meta.env.DEV) {
        console.debug(`[chat:${source}]`, { sessionId, eventType })
      }
    }

    const replayEvents = (base: ChatMsg[], events: ChatWSOut[]): ChatMsg[] => {
      devTrace('hydrate', 'history_replay')
      let msgs = base
      for (const event of events) {
        // A session snapshot describes live streams, not archived scrollback.
        msgs = event.type === 'snapshot'
          ? mergeSessionSnapshot(msgs, event)
          : applyEvent(msgs, event)
      }
      return msgs
    }

    // Coalesce chat:next bursts with an rAF-aligned adaptive window.
    //   First next of a quiet period applies immediately so streaming starts
    //   with zero lag. Subsequent chunks coalesce within an adaptive window
    //   (16 ms rAF for normal tails; 48/96 ms backoff only when an unsplit
    //   single stream grows very large, protecting WKWebView's GPU watchdog).
    //   Non-next events (snapshot/started/done/aborted/reset) flush pending
    //   nexts first then apply, ensuring 'done' always lands AFTER the latest
    //   visible content.
    const pendingNext: Map<string, ChatWSOut & { type: 'next' }> = new Map()
    const streamAccum = new Map<string, { content: string; turnSegs?: string[] }>()
    let deltaResyncPending = false
    let nextTimer: number | null = null
    let nextRafId: number | null = null
    let lastFlush = 0
    let active = true

    const clearPendingSchedule = () => {
      if (nextTimer != null) {
        window.clearTimeout(nextTimer)
        nextTimer = null
      }
      if (nextRafId != null && typeof window.cancelAnimationFrame === 'function') {
        window.cancelAnimationFrame(nextRafId)
        nextRafId = null
      }
    }

    const resolveFlushWindowMs = () => {
      let maxLen = 0
      for (const item of pendingNext.values()) {
        if (item.content.length > maxLen) maxLen = item.content.length
      }
      if (maxLen <= 2400) return 16
      if (maxLen <= 12000) return 48
      return 96
    }

    const flushNext = (force = false) => {
      clearPendingSchedule()
      if ((!active && !force) || pendingNext.size === 0) return
      const evts = Array.from(pendingNext.values())
      pendingNext.clear()
      lastFlush = Date.now()
      set((st) => {
        if (st.sessionId !== sessionId) return st
        let msgs = st.msgs
        for (const e of evts) msgs = applyEvent(msgs, e)
        const windowed = windowAfterLiveUpdate(st, msgs)
        return { ...windowed, streaming: anyStreaming(windowed.msgs) }
      })
      for (const e of evts) commitCursor(sessionId, e)
    }

    const scheduleFlush = (delayMs: number) => {
      if (nextTimer != null || nextRafId != null) return
      const visible = typeof document === 'undefined' || document.visibilityState !== 'hidden'
      if (delayMs <= 16 && visible && typeof window.requestAnimationFrame === 'function') {
        nextRafId = window.requestAnimationFrame(() => {
          nextRafId = null
          flushNext()
        })
      } else {
        nextTimer = window.setTimeout(flushNext, delayMs)
      }
    }

    runtime.liveCleanup = () => {
      flushNext(true)
      active = false
      clearPendingSchedule()
      pendingNext.clear()
    }

    const sock = new ChatSocket(() => sessionSocketPath(sessionId))
    sock.onState = (s) => {
      if (active && get().sessionId === sessionId) set({ conn: s })
    }
    const handleReadyMessage = (m: ChatWSOut, _deferSnapshot = true) => {
      if (!active || get().sessionId !== sessionId) return
      // Snapshot is large; defer past the next paint so the WebView
      // becomes interactive first (preserved from prior behaviour).
      if (m.type === 'snapshot') {
        devTrace('snapshot', m.type)
        // Drop any in-flight next throttle — the snapshot is the
        // authoritative state.
        deltaResyncPending = false
        pendingNext.clear()
        clearPendingSchedule()
        streamAccum.clear()
        for (const s of m.streams ?? []) {
          if (!s.done && typeof s.content === 'string') {
            streamAccum.set(s.stream_id, { content: s.content, turnSegs: s.turn_segs })
          }
        }
        if (
          m.active_message
          && !m.active_message.done
          && typeof m.active_message.content === 'string'
          && !streamAccum.has(m.active_message.stream_id)
        ) {
          streamAccum.set(m.active_message.stream_id, {
            content: m.active_message.content,
            turnSegs: m.active_message.turn_segs,
          })
        }
        const apply = () => {
          if (!active || get().sessionId !== sessionId) return
          set((st) => {
            if (st.sessionId !== sessionId) return st
            const msgs = mergeSessionSnapshot(st.msgs, m)
            const windowed = windowAfterLiveUpdate(st, msgs)
            return {
              ...windowed,
              streaming: anyStreaming(windowed.msgs),
            }
          })
          commitCursor(sessionId, m)
        }
        // Apply synchronously before replay_done or newer live frames. Deferring
        // the baseline can otherwise overwrite a next/done that arrived later.
        apply()
        return
      }

      if (m.type === 'next') {
        let normalized = m
        if (typeof m.delta === 'string') {
          const acc = streamAccum.get(m.stream_id)
          if (acc && (m.base_len === undefined || m.base_len === acc.content.length)) {
            const fullContent = acc.content + m.delta
            const turnSegs = m.turn_segs ?? acc.turnSegs
            streamAccum.set(m.stream_id, { content: fullContent, turnSegs })
            normalized = {
              ...m,
              content: fullContent,
              ...(turnSegs !== undefined ? { turn_segs: turnSegs } : {}),
            }
          } else if (typeof m.content === 'string') {
            streamAccum.set(m.stream_id, { content: m.content, turnSegs: m.turn_segs ?? acc?.turnSegs })
          } else {
            // Self-heal if a delta baseline ever drifts: reconnect so the
            // server sends a fresh authoritative snapshot and reseeds baselines
            // instead of silently freezing the live transcript until `done`.
            if (!deltaResyncPending && active && get().sessionId === sessionId) {
              deltaResyncPending = true
              streamAccum.clear()
              pendingNext.clear()
              clearPendingSchedule()
              sock.close()
              sock.open()
            }
            return
          }
        } else if (typeof m.content === 'string') {
          const prev = streamAccum.get(m.stream_id)
          streamAccum.set(m.stream_id, { content: m.content, turnSegs: m.turn_segs ?? prev?.turnSegs })
        }
        pendingNext.set(normalized.stream_id, normalized)
        const windowMs = resolveFlushWindowMs()
        const since = Date.now() - lastFlush
        if (since >= windowMs) {
          flushNext()
        } else {
          scheduleFlush(windowMs - since)
        }
        return
      }

      if (m.type === 'resync_required') {
        runtime.sessionCursors.delete(sessionId)
        pendingNext.clear()
        streamAccum.clear()
        clearPendingSchedule()
        historyReady = false
        sock.close()
        set({ sock: null, historyStatus: 'loading_history' })
        queueMicrotask(() => {
          if (generation === runtime.historyGeneration && get().sessionId === sessionId) get().start(sessionId)
        })
        return
      }

      // replay_done is the ordering barrier: all replayed events have been
      // applied before this frame is accepted as the reconnect boundary.
      if (m.type === 'replay_done') {
        devTrace('replay', m.type)
        if (pendingNext.size > 0) flushNext()
        commitCursor(sessionId, m)
        set((st) => st.sessionId === sessionId ? { projectionReady: true } : st)
        return
      }

      if (m.type === 'rewound') {
        // The event's stream ids can immediately remove live snapshots, but
        // archive-hydrated bubbles use independent `history:*` identities and
        // the rewritten archive invalidates prior run identities. Drop stale
        // live turns on reload so every tab converges cleanly on the archive.
        if (pendingNext.size > 0) flushNext()
        set((st) => {
          const msgs = applyEvent(st.msgs, m)
          return { msgs, streaming: anyStreaming(msgs), rewindVersion: st.rewindVersion + 1 }
        })
        commitCursor(sessionId, m)
        queueMicrotask(() => {
          if (active && get().sessionId === sessionId) get().reloadAfterRewind()
        })
        return
      }

      // Any other event (started / done / aborted / reset / error / pong):
      devTrace('live', m.type)
      if (m.type === 'done' && m.stream_id) {
        streamAccum.delete(m.stream_id)
      } else if (m.type === 'aborted' || m.type === 'reset') {
        streamAccum.clear()
      }
      // flush queued next first so done's final content lands AFTER the
      // most recent streaming chunk, not before.
      if (pendingNext.size > 0) flushNext()
      set((st) => {
        const msgs = applyEvent(st.msgs, m)
        const windowed = windowAfterLiveUpdate(st, msgs)
        // Track the server-side error-retry backoff so the UI can keep the
        // stop action available while the coordinator reports the run idle.
        let retryPending = st.retryPending
        if (m.type === 'retry_scheduled') retryPending = true
        else if (m.type === 'retry' || m.type === 'retry_exhausted' || m.type === 'done' || m.type === 'aborted' || m.type === 'started') retryPending = false
        return { ...windowed, streaming: anyStreaming(windowed.msgs), retryPending }
      })
      commitCursor(sessionId, m)
    }
    sock.onMessage = (message) => {
      if (!active || get().sessionId !== sessionId) return
      if (!historyReady) {
        bufferedEvents.push(message)
        return
      }
      handleReadyMessage(message)
    }
    sock.open()
    set({ sock, sessionId, conn: 'connecting' })

    if (!resumeCachedView) void api.getSessionMessages(sessionId, {
      view: 'summary',
      turns: HISTORY_SUMMARY_PAGE_TURNS,
      maxChars: HISTORY_PAGE_MAX_CHARS,
      includeOutline: true,
      signal: abort.signal,
    }).then((history) => {
      if (generation !== runtime.historyGeneration || get().sessionId !== sessionId) return
      runtime.reloadingAfterRewind = false
      historyReady = true
      const queued = bufferedEvents.splice(0)
      set((st) => {
        // After a rewind (only valid while idle), the rewritten archive is
        // authoritative: never re-merge pre-rewind live turns whose identities
        // or timestamps no longer match the rewritten archive.
        const retainedLive = replaceLiveOnHistory
          ? st.msgs.filter((m) => m.source === 'system')
          : st.msgs.filter((m) => m.source !== 'history')
        const msgs = mergeLive(historyToMessages(history.items), retainedLive)
        const windowed = pruneActiveMessagesWindow(msgs, history.has_more ?? false, history.next_before ?? null)
        return {
          ...windowed,
          streaming: anyStreaming(windowed.msgs),
          historyStatus: 'ready',
          historyError: null,
          historyRevision: history.revision ?? null,
          historyHasMoreAfter: false,
          historyAfter: null,
          historyOutline: history.outline ?? st.historyOutline,
          historyTotal: history.total ?? 0,
          olderHistoryStatus: 'idle',
          olderHistoryError: null,
          newerHistoryStatus: 'idle',
        }
      })
      for (const event of queued) handleReadyMessage(event, false)
    }).catch((error: unknown) => {
      if (abort.signal.aborted || generation !== runtime.historyGeneration || get().sessionId !== sessionId) return
      runtime.reloadingAfterRewind = false
      historyReady = true
      const queued = bufferedEvents.splice(0)
      set((st) => ({
        msgs: st.msgs,
        streaming: st.streaming,
        historyStatus: 'history_error',
        historyError: extractErrorMessage(error, '历史消息加载失败'),
        historyRevision: null,
        historyHasMore: false,
        historyBefore: null,
        historyOutline: [],
        historyTotal: 0,
        olderHistoryStatus: 'idle',
        olderHistoryError: null,
      }))
      for (const event of queued) handleReadyMessage(event, false)
    })
  },

  retryHistory: () => {
    const current = get()
    if (current.sessionId && current.historyStatus !== 'loading_history') {
      current.start(current.sessionId, { forceHistory: true })
    }
  },

  reloadAfterRewind: () => {
    const current = get()
    if (!current.sessionId) return
    if (current.historyStatus === 'loading_history' && runtime.reloadingAfterRewind) return
    set((st) => (st.sessionId === current.sessionId ? { rewindVersion: st.rewindVersion + 1 } : st))
    current.start(current.sessionId, { forceHistory: true, replaceLiveOnHistory: true })
  },

  loadOlderHistory: async (beforePrepend) => {
    const current = get()
    if (
      !current.sessionId
      || current.historyStatus !== 'ready'
      || !current.historyHasMore
      || current.historyBefore == null
      || current.olderHistoryStatus === 'loading'
    ) return

    const sessionId = current.sessionId
    const before = current.historyBefore
    runtime.olderHistoryAbort?.abort()
    const abort = new AbortController()
    runtime.olderHistoryAbort = abort
    set({ olderHistoryStatus: 'loading', olderHistoryError: null })

    try {
      const history = await api.getSessionMessages(sessionId, {
        before,
        view: 'summary',
        maxChars: HISTORY_PAGE_MAX_CHARS,
        turns: HISTORY_SUMMARY_PAGE_TURNS,
        signal: abort.signal,
      })
      if (abort.signal.aborted || get().sessionId !== sessionId) return

      const revision = history.revision ?? null
      const nextTotal = history.total ?? get().historyTotal
      const tailOnlyAppend = get().historyRevision !== revision && nextTotal >= get().historyTotal
      if (get().historyRevision !== revision && !tailOnlyAppend) {
        set({ olderHistoryStatus: 'idle', olderHistoryError: null })
        queueMicrotask(() => {
          if (!abort.signal.aborted && get().sessionId === sessionId) get().start(sessionId, { forceHistory: true })
        })
        return
      }

      const older = historyToMessages(history.items)
      set((state) => {
        if (state.sessionId !== sessionId) return state
        let msgs = prependUniqueHistory(older, state.msgs)
        let historyHasMoreAfter = state.historyHasMoreAfter
        let historyAfter = state.historyAfter
        if (!state.loadingAllHistory) {
          const pruned = pruneHistoryTailWindow(msgs)
          if (pruned.trimmed) {
            msgs = pruned.msgs
            const bounds = loadedOrdinalBounds(msgs)
            if (bounds && (nextTotal === 0 || bounds.max + 1 < nextTotal)) {
              historyAfter = bounds.max + 1
              historyHasMoreAfter = true
            }
          }
        }
        // The reader may have moved while the network request was in flight.
        beforePrepend?.()
        return {
          msgs,
          historyRevision: revision,
          historyTotal: nextTotal,
          historyHasMore: history.has_more ?? false,
          historyBefore: history.next_before ?? null,
          historyHasMoreAfter,
          historyAfter,
          olderHistoryStatus: 'idle',
          olderHistoryError: null,
        }
      })
    } catch (error: unknown) {
      if (abort.signal.aborted || get().sessionId !== sessionId) return
      set({
        olderHistoryStatus: 'error',
        olderHistoryError: extractErrorMessage(error, '更早的历史消息加载失败'),
      })
    } finally {
      if (runtime.olderHistoryAbort === abort) runtime.olderHistoryAbort = null
    }
  },

  loadNewerHistory: async () => {
    const current = get()
    if (
      !current.sessionId
      || current.historyStatus !== 'ready'
      || !current.historyHasMoreAfter
      || current.historyAfter == null
      || current.newerHistoryStatus === 'loading'
    ) return

    const sessionId = current.sessionId
    const startOrd = current.historyAfter
    runtime.newerHistoryAbort?.abort()
    const abort = new AbortController()
    runtime.newerHistoryAbort = abort
    set({ newerHistoryStatus: 'loading' })

    try {
      const history = await api.getSessionMessages(sessionId, {
        start: Math.max(0, startOrd),
        view: 'summary',
        turns: HISTORY_SUMMARY_PAGE_TURNS,
        maxChars: HISTORY_PAGE_MAX_CHARS,
        signal: abort.signal,
      })
      if (abort.signal.aborted || get().sessionId !== sessionId) return
      const fetched = historyToMessages(history.items)
      set((state) => {
        if (state.sessionId !== sessionId) return state
        const merged = mergeHistoryWindow(fetched, state.msgs)
        const pruned = pruneActiveMessagesWindow(merged, state.historyHasMore, state.historyBefore)
        const bounds = loadedOrdinalBounds(pruned.msgs)
        const nextTotal = Math.max(history.total ?? 0, state.historyTotal)
        const nextAfter = history.next_after ?? (bounds && nextTotal > 0 && bounds.max + 1 < nextTotal ? bounds.max + 1 : null)
        const hasMoreAfter = nextAfter !== null && (nextTotal === 0 || nextAfter < nextTotal)
        return {
          msgs: pruned.msgs,
          historyRevision: history.revision ?? state.historyRevision,
          historyTotal: nextTotal,
          historyHasMore: pruned.historyHasMore,
          historyBefore: pruned.historyBefore,
          historyAfter: hasMoreAfter ? nextAfter : null,
          historyHasMoreAfter: hasMoreAfter,
          newerHistoryStatus: 'idle',
        }
      })
    } catch {
      if (!abort.signal.aborted && get().sessionId === sessionId) {
        set({ newerHistoryStatus: 'error' })
      }
    } finally {
      if (runtime.newerHistoryAbort === abort) runtime.newerHistoryAbort = null
    }
  },

  loadLatestHistory: async () => {
    const current = get()
    if (!current.sessionId || current.historyStatus !== 'ready') return
    const sessionId = current.sessionId
    runtime.rangeHistoryAbort?.abort()
    runtime.newerHistoryAbort?.abort()
    const abort = new AbortController()
    runtime.rangeHistoryAbort = abort
    set({ loadingRange: true })
    try {
      const history = await api.getSessionMessages(sessionId, {
        view: 'summary',
        turns: HISTORY_SUMMARY_PAGE_TURNS,
        maxChars: HISTORY_PAGE_MAX_CHARS,
        includeOutline: true,
        signal: abort.signal,
      })
      if (abort.signal.aborted || get().sessionId !== sessionId) return
      set((state) => {
        if (state.sessionId !== sessionId) return state
        const msgs = mergeLive(historyToMessages(history.items), state.msgs.filter((m) => m.source !== 'history'))
        const windowed = pruneActiveMessagesWindow(msgs, history.has_more ?? false, history.next_before ?? null)
        return {
          ...windowed,
          historyRevision: history.revision ?? state.historyRevision,
          historyOutline: history.outline ?? state.historyOutline,
          historyTotal: history.total ?? state.historyTotal,
          historyHasMoreAfter: false,
          historyAfter: null,
          newerHistoryStatus: 'idle',
          loadingRange: false,
        }
      })
    } catch {
      if (!abort.signal.aborted && get().sessionId === sessionId) {
        set({ loadingRange: false })
      }
    } finally {
      if (runtime.rangeHistoryAbort === abort) runtime.rangeHistoryAbort = null
    }
  },

  loadHistoryRange: async (startOrdinal, turns = HISTORY_SUMMARY_PAGE_TURNS, beforePrepend) => {
    const current = get()
    if (!current.sessionId || current.historyStatus !== 'ready') return false
    if (current.msgs.some((msg) => msg.source === 'history' && msg.ordinal === startOrdinal)) return false

    const sessionId = current.sessionId
    runtime.rangeHistoryAbort?.abort()
    const abort = new AbortController()
    runtime.rangeHistoryAbort = abort
    set({ loadingRange: true, olderHistoryError: null })

    try {
      const history = await api.getSessionMessages(sessionId, {
        start: Math.max(0, startOrdinal),
        view: 'summary',
        turns,
        maxChars: HISTORY_PAGE_MAX_CHARS,
        signal: abort.signal,
      })
      if (abort.signal.aborted || get().sessionId !== sessionId) return false
      const fetched = historyToMessages(history.items)
      set((state) => {
        if (state.sessionId !== sessionId) return state
        const existingBounds = loadedOrdinalBounds(state.msgs)
        const fetchedBounds = loadedOrdinalBounds(fetched)
        const contiguous = existingBounds !== null
          && fetchedBounds !== null
          && !(fetchedBounds.max + 1 < existingBounds.min || fetchedBounds.min > existingBounds.max + 1)

        let msgs: ChatMsg[]
        if (contiguous) {
          msgs = mergeHistoryWindow(fetched, state.msgs)
          if (startOrdinal <= existingBounds.min) {
            msgs = pruneHistoryTailWindow(msgs).msgs
            beforePrepend?.()
          } else {
            msgs = pruneActiveMessagesWindow(msgs, state.historyHasMore, state.historyBefore).msgs
          }
        } else {
          // Disjoint jump: replace the archive slice with a single contiguous window
          // to prevent unbounded memory growth and hidden gaps between disconnected pages.
          const live = state.streaming ? state.msgs.filter((m) => m.source !== 'history') : []
          msgs = mergeLive(fetched, live)
        }

        const bounds = loadedOrdinalBounds(msgs)
        const nextTotal = Math.max(history.total ?? 0, state.historyTotal)
        const historyBefore = bounds !== null && bounds.min > 0 ? bounds.min : null
        const historyHasMore = historyBefore !== null
        const computedAfter = bounds !== null && nextTotal > 0 && bounds.max + 1 < nextTotal
          ? bounds.max + 1
          : null
        const historyAfter = contiguous
          ? computedAfter
          : (history.next_after ?? computedAfter)
        const historyHasMoreAfter = historyAfter !== null && (nextTotal === 0 || historyAfter < nextTotal)
        return {
          msgs,
          historyRevision: history.revision ?? state.historyRevision,
          historyTotal: nextTotal,
          historyBefore,
          historyHasMore,
          historyAfter: historyHasMoreAfter ? historyAfter : null,
          historyHasMoreAfter,
          newerHistoryStatus: 'idle',
          loadingRange: false,
        }
      })
      return true
    } catch {
      if (!abort.signal.aborted && get().sessionId === sessionId) {
        set({ loadingRange: false })
      }
      return false
    } finally {
      if (runtime.rangeHistoryAbort === abort) runtime.rangeHistoryAbort = null
    }
  },

  /**
   * Walk the turn-based pages back to the very start of the archive.
   * Pages keep their bounded turn groups; this loop only chains them so a
   * long session needs one click instead of dozens. Stops on session switch,
   * fatal errors, or when the cursor reaches the beginning.
   */
  loadAllHistory: async (beforePrepend) => {
    const current = get()
    if (
      !current.sessionId
      || current.historyStatus !== 'ready'
      || !current.historyHasMore
      || current.historyBefore == null
      || current.olderHistoryStatus === 'loading'
      || current.loadingAllHistory
    ) return

    const sessionId = current.sessionId
    const owner = Symbol()
    runtime.allHistoryOwner = owner
    const ownsLoad = () => runtime.allHistoryOwner === owner && get().sessionId === sessionId
    const deadline = Date.now() + 5 * 60_000
    let stalled = 0
    set({ loadingAllHistory: true, allHistoryLoadedItems: 0, allHistoryNotice: null, olderHistoryError: null })
    const reportPartial = () => {
      const state = get()
      if (ownsLoad() && state.historyHasMore) {
        set({ allHistoryNotice: '本次未加载全部历史，仍可点击「加载更早消息」继续查看。' })
      }
    }

    try {
      for (let step = 0; step < 600; step += 1) {
        const state = get()
        if (!ownsLoad()) return
        if (Date.now() > deadline) { reportPartial(); return }
        if (state.historyStatus === 'history_error') return
        if (state.historyStatus !== 'ready') {
          // A newer revision raced a page and restarted hydration — wait it out.
          await delay(250)
          continue
        }
        if (!state.historyHasMore || state.historyBefore == null) return
        const totalChars = state.msgs.reduce((sum, message) => sum + message.content.length, 0)
        if (state.msgs.length >= MAX_ACTIVE_SESSION_MSGS * 2 || totalChars >= MAX_LOAD_ALL_CHARS) {
          reportPartial()
          return
        }

        const beforeCount = state.msgs.length
        const revisionBefore = state.historyRevision
        await get().loadOlderHistory(beforePrepend)

        const after = get()
        if (!ownsLoad()) return
        if (after.olderHistoryStatus === 'error' || after.historyStatus === 'history_error') {
          stalled += 1
          if (stalled >= 3) { reportPartial(); return }
          await delay(750)
          continue
        }
        if (after.historyRevision !== revisionBefore && after.msgs.length <= beforeCount) {
          stalled += 1
          if (stalled >= 3) { reportPartial(); return }
          await delay(900)
          continue
        }
        const added = Math.max(0, after.msgs.length - beforeCount)
        if (added === 0 && after.historyHasMore && after.historyBefore != null) {
          stalled += 1
          if (stalled >= 3) { reportPartial(); return }
          await delay(400)
          continue
        }
        stalled = 0
        set((st) => (
          st.sessionId === sessionId
            ? { allHistoryLoadedItems: st.allHistoryLoadedItems + added }
            : {}
        ))
      }
      reportPartial()
    } finally {
      if (ownsLoad()) {
        runtime.allHistoryOwner = null
        set({ loadingAllHistory: false })
      }
    }
  },

  dropSessionView: (sessionId) => {
    runtime.sessionCursors.delete(sessionId)
    const current = get()
    const sessionViews = { ...current.sessionViews }
    delete sessionViews[sessionId]
    if (current.sessionId !== sessionId) {
      set({ sessionViews })
      return
    }

    runtime.historyGeneration++
    runtime.reloadingAfterRewind = false
    runtime.historyAbort?.abort()
    runtime.olderHistoryAbort?.abort()
    runtime.olderHistoryAbort = null
    runtime.newerHistoryAbort?.abort()
    runtime.newerHistoryAbort = null
    runtime.rangeHistoryAbort?.abort()
    runtime.rangeHistoryAbort = null
    runtime.allHistoryOwner = null
    runtime.liveCleanup?.()
    runtime.liveCleanup = null
    runtime.abortedStreams.clear()
    current.sock?.close()
    set({
      msgs: [],
      conn: 'closed',
      streaming: false,
      historyStatus: 'idle',
      historyError: null,
      historyRevision: null,
      historyHasMore: false,
      historyBefore: null,
      historyHasMoreAfter: false,
      historyAfter: null,
      historyOutline: [],
      historyTotal: 0,
      olderHistoryStatus: 'idle',
      olderHistoryError: null,
      newerHistoryStatus: 'idle',
      loadingRange: false,
      loadingAllHistory: false,
      allHistoryLoadedItems: 0,
      allHistoryNotice: null,
      readingOlderHistory: false,
      sock: null,
      sessionId: null,
      sessionViews,
    })
  },

  settleInactiveSessionView: (runtime) => set((st) => {
    const sessionId = runtime.session_id
    if (st.sessionId === sessionId || runtime.status !== 'idle' || !runtime.completed_run_id || !runtime.outcome) return st
    const view = st.sessionViews[sessionId]
    if (!view || !view.msgs.some((message) => message.runId === runtime.completed_run_id && message.role === 'assistant')) return st
    // Clear streaming protection for LRU eviction without stamping `outcome`:
    // this parked view has not received the run's terminal `chat:done` yet,
    // and marking `outcome` early causes `updateLogicalReply`/`mergeLive` to
    // drop the replayed `chat:done` conclusion when the user switches back.
    const finishedAt = Date.now()
    const messages = view.msgs.map((message) => (
      message.role === 'assistant' && message.runId === runtime.completed_run_id
        ? {
            ...message,
            streaming: false,
            recoveryNotice: undefined,
            recoveryOffset: undefined,
            recoveryStreamId: undefined,
            stopped: message.stopped || runtime.outcome === 'cancelled',
            finishedAt: message.finishedAt ?? finishedAt,
          }
        : message
    ))
    return {
      sessionViews: pruneSessionViews({
        ...st.sessionViews,
        [sessionId]: { ...view, msgs: messages, streaming: anyStreaming(messages) },
      }),
    }
  }),

  /**
   * Tear down the live connection and local projection state (session
   * unbind / app-level logout). This does NOT abort a running task —
   * task abort is the session HTTP API (api.abortSession), see LiveChat.
   */
  teardown: () => {
    runtime.historyGeneration++
    runtime.reloadingAfterRewind = false
    runtime.historyAbort?.abort()
    runtime.olderHistoryAbort?.abort()
    runtime.olderHistoryAbort = null
    runtime.newerHistoryAbort?.abort()
    runtime.newerHistoryAbort = null
    runtime.rangeHistoryAbort?.abort()
    runtime.rangeHistoryAbort = null
    runtime.allHistoryOwner = null
    runtime.liveCleanup?.()
    runtime.liveCleanup = null
    runtime.abortedStreams.clear()
    get().sock?.close()
    set({
      sock: null,
      sessionId: null,
      conn: 'closed',
      historyStatus: 'idle',
      historyError: null,
      historyRevision: null,
      historyHasMore: false,
      historyBefore: null,
      historyHasMoreAfter: false,
      historyAfter: null,
      historyOutline: [],
      historyTotal: 0,
      olderHistoryStatus: 'idle',
      olderHistoryError: null,
      newerHistoryStatus: 'idle',
      loadingRange: false,
      loadingAllHistory: false,
      allHistoryLoadedItems: 0,
      allHistoryNotice: null,
      readingOlderHistory: false,
    })
  },

  stageWebui: (text, atts) => {
    const stageId = `webui-stage-${++runtime.webuiStageSequence}`
    const userBubble: ChatMsg = {
      role: 'user', content: text, source: 'webui',
      attachments: atts.length ? atts : undefined,
      timestamp: Date.now(),
      pendingWebui: true,
      pendingWebuiId: stageId,
    }
    set((st) => ({ msgs: [...st.msgs, userBubble], streaming: true }))
    return stageId
  },

  rollbackWebui: (stageId) => set((st) => {
    const removePending = (msgs: ChatMsg[]) => msgs.filter((msg) => !(msg.pendingWebui && msg.pendingWebuiId === stageId))
    const msgs = removePending(st.msgs)
    let changed = msgs.length !== st.msgs.length
    const sessionViews = { ...st.sessionViews }
    for (const [key, view] of Object.entries(sessionViews)) {
      const cachedMsgs = removePending(view.msgs)
      if (cachedMsgs.length !== view.msgs.length) {
        changed = true
        sessionViews[key] = { ...view, msgs: cachedMsgs, streaming: cachedMsgs.some((msg) => msg.streaming || msg.pendingWebui) }
      }
    }
    if (!changed) return st
    return { msgs, sessionViews, streaming: msgs.some((msg) => msg.streaming || msg.pendingWebui) }
  }),

  clearLocal: () => set({
    msgs: [],
    streaming: false,
    historyRevision: null,
    historyHasMore: false,
    historyBefore: null,
    olderHistoryStatus: 'idle',
    olderHistoryError: null,
    loadingAllHistory: false,
    allHistoryLoadedItems: 0,
    allHistoryNotice: null,
    readingOlderHistory: false,
  }),
  pushSystem: (content, stableKey) =>
    set((st) => {
      if (!stableKey) {
        return { msgs: [...st.msgs, { role: 'assistant', content, source: 'system', timestamp: Date.now() }] }
      }
      // Reusable notice: same category of action rewrites one bubble in place.
      const streamId = `sys:${stableKey}`
      const idx = st.msgs.findIndex((m) => m.streamId === streamId)
      if (idx === -1) {
        return { msgs: [...st.msgs, { role: 'assistant', content, streamId, source: 'system', timestamp: Date.now() }] }
      }
      const next = st.msgs.slice()
      next[idx] = { ...next[idx], content, timestamp: Date.now() }
      return { msgs: next }
    }),
  restoreVisibleConversation: (messages, notice) => set({
    msgs: [
      ...messages
        .filter((message) => message.role === 'user' || message.role === 'assistant')
        .map((message) => ({ role: message.role, content: message.content })),
      { role: 'assistant', content: notice, source: 'system', timestamp: Date.now() },
    ],
    streaming: false,
    historyRevision: null,
    historyHasMore: false,
    historyBefore: null,
    olderHistoryStatus: 'idle',
    olderHistoryError: null,
    loadingAllHistory: false,
    allHistoryLoadedItems: 0,
    allHistoryNotice: null,
    readingOlderHistory: false,
  }),
})))

// A receipt can arrive after the HTTP timeout or after the page unmounts.
// Resolve the retained snapshot in the shared store, not a page-local effect.
useChatStore.subscribe((state) => {
  if (!Object.values(useDraftStore.getState().submissions).some((item) => item.stageId)) return
  for (const message of state.msgs) {
    if (message.pendingWebuiId && !message.pendingWebui && message.streamId) {
      useDraftStore.getState().acceptSubmissionStage(message.pendingWebuiId)
    }
  }
})
