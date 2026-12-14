// MessageBubble — single chat bubble (user / assistant).
//
// Responsibilities:
//   • Render attachment thumbnails inside *user* bubbles (image preview +
//     non-image chips). Snapshot-restored bubbles have no `attachments`,
//     so we additionally strip `[用户发送文件: ...]` / `[FILE:...]` /
//     hint preamble lines from the visible text — those tokens are
//     prompt-engineering for the LLM, not for the human reader.
//   • Fold long assistant streams via foldTurns(). The last segment shows
//     a blinking caret while streaming.
//   • Fold / tool-trace segments render MarkdownView mode=plain (no math/hljs).
//   • Hover-revealed "复制" button on assistant messages.

import { memo, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type CSSProperties } from 'react'
import clsx from 'clsx'
import { messagePresentation } from '@/utils/messagePresentation'
import {
  hasAssistantExecutionTrace,
  renderAskUserPayload,
  type AssistantTranscript,
  type AssistantTranscriptTurn,
} from '@/utils/assistantTranscript'
import { foldTurns } from '@/utils/foldTurns'
import { runningTurnTitle } from '@/utils/runningTranscript'
import { ReplyActions } from './ReplyActions'
import { CHAT_FONT_SCALE_EVENT, chatFontPercent, getChatFontScale } from '@/utils/chatAppearance'
import { UI_SETTINGS_HYDRATED_EVENT } from '@/stores/uiSettingsStore'
import { FILE_HINT } from '@/utils/sessionPrompt'
import { MessageContent } from './MessageContent'
import { UserPromptContent } from './UserPromptContent'
import { FileLinkContext, FileTransferConclusion } from './FileCitation'
import { TranscriptRecordContent } from './TranscriptRecordContent'
import { AskUserCard } from './AskUserCard'
import { RunningTranscript } from './RunningTranscript'
import { CollapseToLatestButton } from './CollapseToLatestButton'
import { FinalConclusionDivider } from './ChatLayout'
import { useConversationCollapse } from './ConversationCollapse'
import { bubbleTone } from './bubbleTone'
import { ChevronDisclosureIcon, Paperclip, RewindIcon, Square } from './ActionIcons'
import type { PasteAttachment } from '@/api/types'
import { api } from '@/api/client'
import { canReferenceLocalFiles } from '@/utils/desktop'
import { toast } from '@/stores/toastStore'
import { errorMessageFromError } from '@/utils/sessionUi'
import { AttachmentImage, isImageAttachment } from './AttachmentImage'

const StableMessageContent = memo(MessageContent)

interface Props {
  role: 'user' | 'assistant' | string
  content: string
  turnSegments?: string[]
  streaming?: boolean
  /** 事实标志：这条流被用户手动停止（来自 aborted 事件，客户端内存态）。
   *  与投影层的悬空尾启发式（transcript.stopped）相互独立。 */
  stopped?: boolean
  /** 来源标签（自动继续/定时任务等）：渲染为头部小字，不混入 content。 */
  recoveryNotice?: string
  recoveryOffset?: number
  tagLabel?: string
  timestamp?: number | null
  startedAt?: number | null
  finishedAt?: number | null
  attachments?: PasteAttachment[]
  /** Stream id of this turn — required to enable the rewind chip. */
  streamId?: string
  /** Rewind callback. When provided + streamId set, a "回退" chip appears. */
  onRewind?: (sid: string) => void
  /** Compact mode: hide role labels and reduce padding (rail/compact surfaces) */
  compact?: boolean
  /** Draft-store key (e.g. `liveChat:<id>`) that AskUserCard fills on pick. */
  askUserDraftKey?: string
  /** false = 该消息不是会话末条：卡片降级为归档展示（不可点选）。 */
  askUserInteractive?: boolean
  /** Summary-first projection fields (view=summary): render conclusion directly and load turns lazily. */
  summaryMode?: boolean
  /** Dangling-tool-tail heuristic from view=summary (independent of manual abort `stopped`). */
  summaryDangling?: boolean
  finalAskUser?: { question: string; candidates?: string[] } | null
  processTurns?: readonly { turn: number; summary: string; content?: string | null; rawContent?: string | null }[]
  processTurnCount?: number
  processOrdinal?: number
  onLoadProcess?: (ordinal?: number) => Promise<AssistantTranscriptTurn[]>
}

const LONG_HISTORY_THRESHOLD = 60_000
const LONG_HISTORY_PREVIEW_CHARS = 20_000

/** 最后一条有效 summary（空白视为无效）。 */
function lastValidSummary(turns: AssistantTranscriptTurn[]): string {
  for (let i = turns.length - 1; i >= 0; i -= 1) {
    const text = (turns[i].summary || '').trim()
    if (text) return text
  }
  return ''
}

/** 结论区正文（渲染与复制共用）。尾部为悬空工具轮（被停止截断/轮询任务/进程重启同形）
 *  时不再回落"上一轮的完整正文"（实测 34/41 条拿到的都是工具转储），改用最后一条
 *  有效 summary；一条都没有则正文留空。带交互卡片的结论不回落摘要（问题由卡片承载）。 */
function projectConclusionBody(transcript: AssistantTranscript): string {
  const summaryBody = transcript.finalAskUser ? '' : lastValidSummary(transcript.turns)
  return transcript.stopped ? summaryBody : transcript.finalBody || summaryBody
}

/** 复制专用：剥离摘要标签块（含中断留下的未闭合尾巴）。
 *  闭合序列用拼接书写，避免被补丁/传输链吞掉。 */
function stripSummaryBlocks(text: string): string {
  const closeToken = '<' + '/summary>'
  let out = text
  for (let guard = 0; guard < 50; guard += 1) {
    const openIdx = out.indexOf('<summary')
    if (openIdx < 0) break
    const gtIdx = out.indexOf('>', openIdx)
    if (gtIdx < 0) {
      out = out.slice(0, openIdx)
      break
    }
    const closeIdx = out.indexOf(closeToken, gtIdx)
    if (closeIdx < 0) {
      out = out.slice(0, openIdx)
      break
    }
    out = out.slice(0, openIdx) + out.slice(closeIdx + closeToken.length)
  }
  return out.trim()
}

/** Strip prompt-engineering tokens from a user message before showing it. */
function cleanUserContent(s: string): string {
  if (!s) return ''
  let out = s
  // FILE_HINT preamble — plain string, drop it from the head if present
  if (out.startsWith(FILE_HINT)) {
    out = out.slice(FILE_HINT.length).replace(/^\s*\n+/, '')
  }
  return out
    .replace(/^\[?用户发送文件:[^\]\n]*\]?\s*$/gm, '')
    .replace(/\[FILE:[^\]\n]+\]/g, '')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
}

function formatMessageTime(timestamp: number | null | undefined): string | null {
  if (timestamp === undefined) return null
  if (timestamp === null || !Number.isFinite(timestamp)) return '时间未知'
  const date = new Date(timestamp)
  const now = new Date()
  const time = date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  if (date.toDateString() === now.toDateString()) return time
  const day = date.toLocaleDateString([], { year: 'numeric', month: '2-digit', day: '2-digit' })
  return `${day} ${time}`
}

function formatDuration(milliseconds: number): string {
  const seconds = Math.floor(milliseconds / 1000)
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  const rest = seconds % 60
  return hours > 0
    ? `${hours}:${String(minutes).padStart(2, '0')}:${String(rest).padStart(2, '0')}`
    : `${minutes}:${String(rest).padStart(2, '0')}`
}

const fontScaleListeners = new Set<() => void>()
let cachedFontScale = getChatFontScale()
let fontScaleEventsBound = false

function notifyFontScaleListeners(next?: number) {
  cachedFontScale = next || getChatFontScale()
  for (const listener of fontScaleListeners) listener()
}

function subscribeFontScale(listener: () => void): () => void {
  fontScaleListeners.add(listener)
  if (!fontScaleEventsBound && typeof window !== 'undefined') {
    fontScaleEventsBound = true
    window.addEventListener(CHAT_FONT_SCALE_EVENT, (event: Event) => {
      notifyFontScaleListeners((event as CustomEvent<number>).detail)
    })
    window.addEventListener(UI_SETTINGS_HYDRATED_EVENT, () => {
      notifyFontScaleListeners()
    })
  }
  return () => {
    fontScaleListeners.delete(listener)
  }
}

function getFontScaleSnapshot(): number {
  const current = getChatFontScale()
  if (current !== cachedFontScale) cachedFontScale = current
  return cachedFontScale
}

const MessageDuration = memo(function MessageDuration({
  streaming,
  startedAt,
  finishedAt,
  timestamp,
}: {
  streaming?: boolean
  startedAt: number
  finishedAt?: number | null
  timestamp?: number | null
}) {
  const [clock, setClock] = useState(Date.now)

  useEffect(() => {
    if (!streaming) return
    let timer: number | null = null
    const start = () => {
      if (timer !== null) return
      setClock(Date.now())
      timer = window.setInterval(() => setClock(Date.now()), 1000)
    }
    const stop = () => {
      if (timer !== null) {
        window.clearInterval(timer)
        timer = null
      }
    }
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') stop()
      else start()
    }
    if (typeof document === 'undefined' || document.visibilityState !== 'hidden') start()
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility)
    return () => {
      stop()
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [streaming, startedAt])

  return (
    <>
      {`${streaming ? '已运行' : '用时'} ${formatDuration(Math.max(0, (streaming ? clock : (finishedAt ?? timestamp ?? clock)) - startedAt))}`}
    </>
  )
})

export const MessageBubble = memo(function MessageBubble({
  role,
  content,
  turnSegments,
  streaming,
  stopped,
  recoveryNotice,
  recoveryOffset,
  tagLabel,
  timestamp,
  startedAt,
  finishedAt,
  attachments,
  streamId,
  onRewind,
  compact,
  askUserDraftKey,
  askUserInteractive = true,
  summaryMode,
  summaryDangling,
  finalAskUser,
  processTurns,
  processTurnCount,
  processOrdinal,
  onLoadProcess,
}: Props) {
  const { project } = useContext(FileLinkContext)
  const fontScale = useSyncExternalStore(subscribeFontScale, getFontScaleSnapshot, getFontScaleSnapshot)
  const [longFinalExpanded, setLongFinalExpanded] = useState(false)
  const triggerLoadProcess = useCallback(
    () => (onLoadProcess ? onLoadProcess(processOrdinal) : Promise.resolve([])),
    [onLoadProcess, processOrdinal],
  )

  // fontSize 缩放普通文本；--chat-scale 供 CSS 里 rem 字号规则（标题/表格/
  // 代码块/折叠头）做 calc 同步缩放，见 index.css 的 prose-chat 区块注释。
  const messageFontStyle = compact
    ? undefined
    : { fontSize: `${chatFontPercent(fontScale)}%`, '--chat-scale': chatFontPercent(fontScale) / 100 } as CSSProperties
  const isUser = role === 'user'
  const isSystem = role === 'system'
  const tone = bubbleTone(role)
  const timeLabel = formatMessageTime(timestamp)
  const runningTranscript = useMemo(() => role === 'assistant' && !compact && streaming && !stopped
    ? messagePresentation(content, true, turnSegments) : null, [role, compact, streaming, stopped, content, turnSegments])
  const runningTask = Boolean(runningTranscript && (runningTranscript.turns.length > 0 || hasAssistantExecutionTrace(content)))
  const summaryTranscript = useMemo<AssistantTranscript | null>(() => {
    if (!summaryMode || role !== 'assistant' || compact || streaming || recoveryNotice) return null
    return {
      leading: '',
      turns: (processTurns ?? []).map((t) => ({
        turn: t.turn,
        summary: t.summary,
        content: t.content ?? '',
        rawContent: t.rawContent ?? undefined,
      })),
      finalBody: content,
      finalAskUser: finalAskUser
        ? { question: finalAskUser.question, candidates: finalAskUser.candidates ?? [] }
        : null,
      finalTurnIndex: null,
      stopped: Boolean(stopped || summaryDangling),
    }
  }, [summaryMode, summaryDangling, role, compact, streaming, recoveryNotice, processTurns, content, finalAskUser, stopped])
  const shouldProjectTranscript = Boolean(
    role === 'assistant'
    && !compact
    && !streaming
    && !recoveryNotice
    && !summaryMode,
  )
  const parsedHistoryTranscript = useMemo(
    () => shouldProjectTranscript ? messagePresentation(content, false, turnSegments) : null,
    [content, turnSegments, shouldProjectTranscript],
  )
  const historyTranscript = summaryTranscript ?? parsedHistoryTranscript
  const useHistoryProjection = Boolean(
    historyTranscript
    && (summaryMode || content.length > LONG_HISTORY_THRESHOLD || historyTranscript.turns.length > 0),
  )
  // 复制按钮只带结论段：正常任务=最终结论；中断任务=最后一条有效摘要（结论缺失时的兜底）。
  // 两者都取不到 → 空串（chip 自隐），绝不回退原始转储/带摘要标记的全文。
  const copySource = useMemo(() => {
    if (role !== 'assistant') return content
    if (useHistoryProjection && historyTranscript) {
      if (historyTranscript.finalAskUser) return renderAskUserPayload(historyTranscript.finalAskUser)
      return stripSummaryBlocks(projectConclusionBody(historyTranscript))
    }
    const answerSeg = [...foldTurns(content, turnSegments)].reverse().find((seg) => seg.type === 'text')
    return stripSummaryBlocks(answerSeg?.content || '')
  }, [role, content, turnSegments, useHistoryProjection, historyTranscript])

  if (isUser) {
    const cleaned = cleanUserContent(content)
    return (
      <div className="flex justify-start">
        <div className="max-w-[80%] flex items-end gap-1.5">
          <div className="min-w-0 flex flex-col items-start gap-2">
            {attachments && attachments.length > 0 && (
              <UserAttachments atts={attachments} />
            )}
            {cleaned && (
              <div
                data-chat-box
                className={clsx(
                  "min-w-0 max-w-full rounded-lg shadow-[0_2px_6px_rgba(45,34,22,0.16)]",
                  tone.surfaceClass,
                  compact ? "px-3 py-2 leading-6" : "px-3.5 py-2.5 leading-7"
                )}
                style={messageFontStyle}
              >
                <UserPromptContent
                  content={cleaned}
                  compact={compact}
                  fontScalePercent={compact ? 100 : chatFontPercent(fontScale)}
                />
              </div>
            )}
          </div>
          {timeLabel && (
            <span className="mb-1 shrink-0 select-none whitespace-nowrap text-[10px] leading-none text-ink-faint">
              {timeLabel}
            </span>
          )}
        </div>
      </div>
    )
  }

  const recoveryActive = Boolean(role === 'assistant' && recoveryNotice && !compact)
  const boundary = Math.max(0, Math.min(content.length, recoveryOffset ?? content.length))
  const { beforeRecovery, segs } = useMemo(() => {
    if (useHistoryProjection) {
      return { beforeRecovery: [] as ReturnType<typeof foldTurns>, segs: [] as ReturnType<typeof foldTurns> }
    }
    if (!recoveryActive) {
      return { beforeRecovery: [] as ReturnType<typeof foldTurns>, segs: foldTurns(content, turnSegments) }
    }
    const prefix = foldTurns(content.slice(0, boundary))
    return { beforeRecovery: prefix, segs: [...prefix, ...foldTurns(content.slice(boundary))] }
  }, [useHistoryProjection, recoveryActive, content, boundary, turnSegments])
  const recoveryBeforeTurn = useMemo(
    () => (recoveryActive ? messagePresentation(content.slice(0, boundary), true).turns.length : undefined),
    [recoveryActive, content, boundary],
  )
  const recoveryIndex = beforeRecovery.length
  const recoveryStatus = recoveryActive ? (
    <div role="status" data-recovery-notice className="my-2 flex items-center gap-2 text-xs leading-5 text-status-warning-muted">
      <span className="shrink-0 rounded border border-current px-1 text-[10px]">系统</span>
      <span>{recoveryNotice}</span>
    </div>
  ) : null
  const hasHeader = !compact && !isSystem
  const toolbar = (
    <div data-chat-box-chrome className="pointer-events-none flex select-none shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover/msg:pointer-events-auto group-hover/msg:opacity-100 group-focus-within/msg:pointer-events-auto group-focus-within/msg:opacity-100 [@media(hover:none)]:pointer-events-auto [@media(hover:none)]:opacity-100">
      {streamId && onRewind && !streaming && (
        <RewindChip onClick={() => onRewind(streamId)} />
      )}
      <ReplyActions text={copySource} engine="chat"
        canSave={role === 'assistant' && !streaming && !stopped && !historyTranscript?.stopped && !historyTranscript?.finalAskUser} />
    </div>
  )
  const body = (
    <div className={clsx("min-w-0 max-w-full", !hasHeader && "flex-1")} style={messageFontStyle}>
      {runningTask && runningTranscript ? (
        <RunningTranscript transcript={runningTranscript} recoveryTitle={recoveryNotice && /max_tokens|上限|续接|截断/i.test(recoveryNotice) ? '输出达到上限 · 自动续接' : recoveryNotice && /重试|retry/i.test(recoveryNotice) ? '自动重试' : '自动重连'} recoveryStatus={recoveryStatus} recoveryBeforeTurn={recoveryBeforeTurn} askUserDraftKey={askUserDraftKey} askUserInteractive={askUserInteractive} />
      ) : useHistoryProjection && historyTranscript ? (
        <HistoryTranscriptReply
          transcript={historyTranscript}
          rawContent={content}
          manualStop={Boolean(stopped)}
          finalExpanded={longFinalExpanded}
          onExpandFinal={() => setLongFinalExpanded(true)}
          askUserDraftKey={askUserDraftKey}
          askUserInteractive={askUserInteractive}
          processTurnCount={summaryMode ? processTurnCount : undefined}
          onLoadProcess={summaryMode && onLoadProcess ? triggerLoadProcess : undefined}
        />
      ) : <>
        {segs.map((seg, i) => <div key={i}>
        {i === recoveryIndex && recoveryStatus}
        {seg.type === 'fold' ? (
          <LazyMarkdownFold
            key={i}
            title={seg.title || '中间步骤'}
            content={seg.content}
            cache={!streaming}
          />
        ) : (
          <div key={i} className={clsx(streaming && i === segs.length - 1 && 'cursor-blink')}>
            {/* Final segment: auto-detect tool-only tails vs real prose. */}
            {!streaming && !stopped && i === segs.length - 1 && segs.some(s => s.type === 'fold') && (
              <FinalConclusionDivider />
            )}
            <FileTransferConclusion.Provider value={!streaming && !stopped && i === segs.length - 1 ? { engine: 'chat', ...(project ? { project } : {}) } : null}>
              <MessageContent content={seg.content} format="markdown" cache={!streaming} />
            </FileTransferConclusion.Provider>
          </div>
        )}
        </div>)}
        {recoveryIndex === segs.length && recoveryStatus}
      </>}
    </div>
  )
  return (
    <div className="flex justify-start">
      <div className={clsx("max-w-full min-w-0 flex flex-col items-start gap-1.5", runningTask && "w-full")}>
        <div
          data-chat-box
          className={clsx(
            runningTask && "w-full",
            "group/msg min-w-0 max-w-full relative rounded-lg shadow-[0_2px_6px_rgba(45,34,22,0.13)]",
            compact ? "px-3 py-2 text-xs" : "px-3.5 py-3",
            tone.surfaceClass
          )}
        >
          {/* 2026-09 user ruling: the concentric dot straddling the left border
              is the sole system marker — the in-bubble "• system" header row
              duplicated it and was removed. Pure CSS discs (no emoji) so the
              circles stay concentric. */}
          {isSystem && (
            <div
              data-system-dot
              className="absolute top-1/2 -left-2.5 flex h-5 w-5 -translate-y-1/2 items-center justify-center rounded-full bg-status-warning shadow"
            >
              <span className="block h-2.5 w-2.5 rounded-full bg-status-warning-soft" />
            </div>
          )}
          {hasHeader && (
            <div data-chat-box-chrome className="mb-2 flex min-h-6 select-none items-center justify-between gap-3 text-[11px] font-medium text-ink-muted">
              <span className="inline-flex shrink-0 items-center gap-2">
                <span className="h-1.5 w-1.5 rounded-full bg-accent" />
                GA Agent
              </span>
              {toolbar}
            </div>
          )}
          {tagLabel && (
            <div data-chat-box-chrome className="mb-1.5 select-none text-[11px] font-medium leading-4 text-ink-faint">{tagLabel}</div>
          )}
          {hasHeader ? body : (
            <div className="flex min-w-0 items-start justify-between gap-2">
              {body}
              {toolbar}
            </div>
          )}
          {stopped && !useHistoryProjection && (
            <p className="mt-2 flex items-center gap-1.5 text-xs italic leading-5 text-status-warning-muted">
              <Square size={10} className="shrink-0 fill-current" aria-hidden="true" />
              <span>任务中止</span>
            </p>
          )}
        </div>
        {(timeLabel || startedAt) && (
          <span className={clsx("shrink-0 select-none whitespace-nowrap px-0.5 text-[10px] leading-4 tabular-nums", isSystem ? "text-status-warning-muted" : "text-ink-faint")}>
            {timeLabel}
            {timeLabel && startedAt && ' · '}
            {startedAt && <MessageDuration streaming={streaming} startedAt={startedAt} finishedAt={finishedAt} timestamp={timestamp} />}
          </span>
        )}
      </div>
    </div>
  )
})

function HistoryTranscriptReply({
  transcript,
  rawContent,
  manualStop,
  finalExpanded,
  onExpandFinal,
  askUserDraftKey,
  askUserInteractive,
  processTurnCount,
  onLoadProcess,
}: {
  transcript: AssistantTranscript
  rawContent: string
  manualStop: boolean
  finalExpanded: boolean
  onExpandFinal: () => void
  askUserDraftKey?: string
  askUserInteractive: boolean
  processTurnCount?: number
  onLoadProcess?: () => Promise<AssistantTranscriptTurn[]>
}) {
  const { project } = useContext(FileLinkContext)
  const [collapseVersion, setCollapseVersion] = useState(0)
  const [detailsExpanded, setDetailsExpanded] = useState(false)
  const latestRef = useRef<HTMLDivElement>(null)
  const collapseProcess = () => {
    setDetailsExpanded(false)
    setCollapseVersion(value => value + 1)
  }
  const conversationManaged = useConversationCollapse(detailsExpanded, collapseProcess)
  useLayoutEffect(() => {
    if (collapseVersion && !conversationManaged) latestRef.current?.scrollIntoView?.({ block: 'nearest', behavior: 'instant' })
  }, [collapseVersion, conversationManaged])
  // Only an authoritative abort marks a task stopped. An unfinished transcript
  // can be a paused worker, a reconnect baseline, or a retry in the same run.
  const stoppedState = manualStop
  const finalBody = projectConclusionBody(transcript)
  const finalDeferred = finalBody.length > LONG_HISTORY_THRESHOLD && !finalExpanded
  const visibleFinal = finalDeferred
    ? `${finalBody.slice(0, LONG_HISTORY_PREVIEW_CHARS)}…`
    : finalBody
  const processTurns = transcript.turns
    .filter((_, index) => index !== transcript.finalTurnIndex)
  const visibleProcessTurns = processTurns.length > 0
    ? processTurns
    : finalBody || transcript.finalAskUser || (processTurnCount ?? 0) > 0
      ? []
      : [{ turn: 1, summary: '原始执行记录', content: rawContent }]
  // 停止的两个来源——manualStop（abort 事实）与 transcript.stopped（悬空尾启发式）——
  // 共用同一条提示行；呈现与"是否还能拿到停止事实"无关，当场与事后一致。

  const effectiveTurnCount = Math.max(visibleProcessTurns.length, processTurnCount ?? 0)
  const hasProcessFold = effectiveTurnCount > 0
  const showFinalDivider = hasProcessFold && !stoppedState

  return (
    <>
      {hasProcessFold && (
        <LazyProcessFold
          key={collapseVersion}
          turns={visibleProcessTurns}
          turnCount={effectiveTurnCount}
          onLoadProcess={onLoadProcess}
          onDetailsChange={setDetailsExpanded}
        />
      )}
      {visibleFinal ? (
        <div data-chat-final-answer className={clsx(hasProcessFold && 'pt-0.5')}>
          {showFinalDivider && <FinalConclusionDivider />}
          <FileTransferConclusion.Provider value={stoppedState ? null : { engine: 'chat', ...(project ? { project } : {}) }}>
            <StableMessageContent content={visibleFinal} format="markdown" cache />
          </FileTransferConclusion.Provider>
        </div>
      ) : stoppedState || transcript.finalAskUser ? null : (
        <p className="text-sm leading-6 text-ink-muted">该条历史回复未包含可提取的最终回答。</p>
      )}
      {transcript.finalAskUser && (
        <AskUserCard
          question={transcript.finalAskUser.question}
          candidates={transcript.finalAskUser.candidates}
          draftKey={askUserDraftKey}
          interactive={askUserInteractive}
        />
      )}
      {finalDeferred && (
        <button
          type="button"
          onClick={onExpandFinal}
          className="mt-3 rounded-md border border-line bg-bg-soft px-3 py-1.5 text-xs text-ink-muted transition-colors hover:bg-bg-card hover:text-ink"
        >
          最终回答较长，展开完整内容
        </button>
      )}
      {!conversationManaged && visibleProcessTurns.length > 0 && detailsExpanded && <CollapseToLatestButton onClick={collapseProcess} />}
      <div ref={latestRef} data-transcript-latest />
      {stoppedState && (
        <p className="mt-2 flex items-center gap-1.5 text-xs italic leading-5 text-status-warning-muted">
          <Square size={10} className="shrink-0 fill-current" aria-hidden="true" />
          <span>任务中止</span>
        </p>
      )}

    </>
  )
}

export function LazyProcessFold({
  turns,
  turnCount,
  onLoadProcess,
  onDetailsChange,
}: {
  turns: AssistantTranscriptTurn[]
  turnCount?: number
  onLoadProcess?: () => Promise<AssistantTranscriptTurn[]>
  onDetailsChange: (open: boolean) => void
}) {
  const [open, setOpen] = useState(false)
  const [loadedTurns, setLoadedTurns] = useState<AssistantTranscriptTurn[] | null>(null)
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const expandedTurns = useRef(new Set<number>())
  const onTurnOpenChange = (index: number, expanded: boolean) => {
    if (expanded) expandedTurns.current.add(index)
    else expandedTurns.current.delete(index)
    onDetailsChange(expandedTurns.current.size > 0)
  }
  const activeTurns = loadedTurns ?? turns
  const displayCount = Math.max(activeTurns.length, turnCount ?? 0)
  const needsRemoteLoad = Boolean(
    onLoadProcess
    && loadedTurns === null
    && (activeTurns.length === 0 || activeTurns.some((t) => !(t.rawContent ?? t.content ?? '').trim())),
  )
  const fetchProcess = () => {
    if (!onLoadProcess || loading) return
    setLoading(true)
    setLoadError(null)
    void onLoadProcess()
      .then((resolved) => {
        setLoadedTurns(resolved)
        setLoading(false)
      })
      .catch((error: unknown) => {
        setLoadError(errorMessageFromError(error, '执行过程加载失败'))
        setLoading(false)
      })
  }
  return (
    <div className="mb-2.5">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => {
          const next = !open
          setOpen(next)
          if (next) {
            if (needsRemoteLoad) fetchProcess()
          } else {
            expandedTurns.current.clear()
            onDetailsChange(false)
          }
        }}
        className="flex w-full items-center gap-2 rounded-md border border-line bg-bg-soft px-3 py-2 text-left text-xs font-medium text-ink-muted transition-colors hover:bg-bg-card hover:text-ink"
      >
        <ChevronDisclosureIcon open={open} size={13} />
        <span>{open ? '收起执行过程' : '查看执行过程'}</span>
        <span className="ml-auto shrink-0 tabular-nums text-ink-faint">共 {displayCount} 个 Turn</span>
      </button>
      {open && (
        <div className="mt-1 divide-y divide-line/70 border-t border-line/70">
          {loading && activeTurns.length === 0 && (
            <div className="py-2.5 text-xs text-ink-faint">正在加载执行过程…</div>
          )}
          {loadError && (
            <div className="flex items-center gap-2 py-2 text-xs text-status-danger">
              <span>{loadError}</span>
              <button type="button" className="ga-btn px-2 py-0.5 text-[11px]" onClick={fetchProcess}>
                重试
              </button>
            </div>
          )}
          {activeTurns.map((turn, index) => (
            <LazyTranscriptTurn key={`${turn.turn}:${index}`} turn={turn} onOpenChange={expanded => onTurnOpenChange(index, expanded)} />
          ))}
        </div>
      )}
    </div>
  )
}

function LazyTranscriptTurn({ turn, onOpenChange }: { turn: AssistantTranscriptTurn; onOpenChange: (open: boolean) => void }) {
  const [open, setOpen] = useState(false)
  const turnContent = turn.rawContent ?? turn.content ?? ''
  const title = runningTurnTitle(turn.summary, turnContent)
  if (!turnContent.trim()) {
    return (
      <div className="flex min-w-0 gap-2 py-2 text-xs leading-5 text-ink-muted">
        <span className="shrink-0 font-medium text-ink-faint">Turn {turn.turn}</span>
        <span className="min-w-0 break-words">{title}</span>
      </div>
    )
  }
  return (
    <details onToggle={(event) => {
      const expanded = event.currentTarget.open
      setOpen(expanded)
      onOpenChange(expanded)
    }}>
      <summary className="flex cursor-pointer list-none items-start gap-2 py-2 text-xs leading-5 text-ink-muted hover:text-ink [&::-webkit-details-marker]:hidden">
        <ChevronDisclosureIcon open={open} size={13} className="mt-1" />
        <span className="shrink-0 font-medium text-ink-faint">Turn {turn.turn}</span>
        <span className="min-w-0 break-words">{title}</span>
      </summary>
      {open && (
        <div className="pb-3 pl-5">
          <TranscriptRecordContent content={turnContent} />
        </div>
      )}
    </details>
  )
}

function LazyMarkdownFold({ title, content, cache }: { title: string; content: string; cache: boolean }) {
  const [open, setOpen] = useState(false)
  return (
    <details className="turn-fold" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>{title}</summary>
      {open && <div><MessageContent content={content} format="markdown" markdownMode="plain" cache={cache} /></div>}
    </details>
  )
}

export function UserAttachments({ atts }: { atts: PasteAttachment[] }) {
  return (
    <div className="flex flex-wrap gap-2 justify-start">
      {atts.map((a) => {
        if (isImageAttachment(a)) {
          return (
            <AttachmentImage
              key={a.file_id}
              attachment={a}
              linked
              className="max-h-44 max-w-[14rem] rounded-md border border-line object-cover shadow-sm"
            />
          )
        }
        const chipClass = 'px-3 py-2 rounded-md border border-line bg-bg-card text-xs text-ink hover:bg-bg-soft inline-flex items-center gap-2 max-w-[16rem]'
        const chip = (
          <>
            <Paperclip size={13} strokeWidth={1.85} className="shrink-0 text-ink-muted" aria-hidden="true" />
            <span className="truncate">{a.name}</span>
            {!!a.size && <span className="text-ink-faint shrink-0">{fmtSize(a.size)}</span>}
          </>
        )
        if (a.source === 'local_ref' && a.path && canReferenceLocalFiles()) {
          return (
            <button
              key={a.file_id}
              type="button"
              title={a.name}
              className={chipClass}
              onClick={() => void api.revealFile(a.path, 'open').catch((error) => {
                toast.error(errorMessageFromError(error, '无法打开附件'))
              })}
            >
              {chip}
            </button>
          )
        }
        const src = a.preview || (a.path ? api.fileUrlByPath(a.path) : '')
        return (
          <a key={a.file_id} href={src || '#'} target="_blank" rel="noreferrer" title={a.name} className={chipClass}>
            {chip}
          </a>
        )
      })}
    </div>
  )
}

function RewindChip({ onClick }: { onClick: () => void }) {
  return (
    <button
      type="button"
      onClick={onClick}
      title="回退此轮对话"
      aria-label="回退此轮对话"
      className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md border border-line/80 bg-bg-card/95 text-ink-muted transition-colors hover:border-accent/60 hover:bg-bg-soft hover:text-accent"
    >
      <RewindIcon size={12} />
    </button>
  )
}

function fmtSize(n: number): string {
  if (n < 1024) return `${n}B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)}KB`
  return `${(n / 1024 / 1024).toFixed(1)}MB`
}
