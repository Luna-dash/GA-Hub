import { useCallback, useEffect, useState, type CSSProperties, type RefObject } from 'react'
import type { ConversationSummary, MessageProcessTurn } from '@/api/types'
import { MessageContent } from '@/components/MessageContent'
import { TranscriptRecordContent } from '@/components/TranscriptRecordContent'
import { ReplyActions } from '@/components/ReplyActions'
import { bubbleTone } from '@/components/bubbleTone'
import { VirtualMessageList, type VirtualMessageListHandle } from '@/components/VirtualMessageList'
import { formatRelativeTime } from '@/utils/timeFormat'
import { errorMessageFromError } from '@/utils/sessionUi'
import { conversationCountsText, CONVERSATION_COUNTS_HELP } from '@/utils/conversationCounts'
import {
  cleanArchiveUserText,
  estimateFlatMessageSize,
  estimateRoundSize,
  flatMessageKey,
  loadConversationProcess,
  roundItemKey,
  sourceMeta,
  summaryDisplayTitle,
  type ArchiveMessage,
  type ConversationRound,
  type TurnSummary,
} from '@/utils/conversationArchive'
import { ChevronDisclosureIcon, Clock } from '@/components/ActionIcons'
import { LoaderCircle } from 'lucide-react'

export function ConversationRoundView({
  convId,
  rounds,
  scrollRef,
  listRef,
  openConclusion,
  setOpenConclusion,
  messageFontStyle,
  onVisibleRangeChange,
}: {
  convId: string
  rounds: ConversationRound[]
  scrollRef: RefObject<HTMLDivElement>
  listRef?: RefObject<VirtualMessageListHandle>
  openConclusion: Record<string, boolean>
  setOpenConclusion: React.Dispatch<React.SetStateAction<Record<string, boolean>>>
  messageFontStyle?: CSSProperties
  onVisibleRangeChange?: (range: { start: number; end: number }) => void
}) {
  const renderRound = useCallback((r: ConversationRound) => {
    const roundKey = `${convId}:${r.index}`
    const isProcessOpen = !!openConclusion[roundKey]
    const summaryText = r.conclusion || r.turnSummaries[r.turnSummaries.length - 1]?.summary || '（无结论）'
    const detailText = r.detail && r.detail !== '（暂无最终正文）' ? r.detail : summaryText
    const processStepCount = Math.max(r.turnSummaries.length, r.processTurnCount ?? 0)
    const hasProcessSection = processStepCount > 0 || (r.summaryMode && r.assistantOrdinal !== undefined && processStepCount > 0)

    if (r.loadingPlaceholder) {
      return (
        <div className="pb-6">
          <div className="mb-3.5 flex items-center gap-3">
            <div className="h-px flex-1 bg-line/55" />
            <span className="inline-flex items-center rounded-full border border-line/70 bg-bg-card/90 px-2.5 py-0.5 text-[11px] font-medium tabular-nums text-ink-muted shadow-[0_1px_2px_rgba(45,34,22,0.04)]">
              第 {r.index} 轮
            </span>
            <div className="h-px flex-1 bg-line/55" />
          </div>
          <div className="space-y-3.5">
            {r.preview && (
              <div className="flex justify-start">
                <div
                  data-chat-box
                  className={`max-w-[88%] rounded-lg px-3.5 py-2.5 leading-7 opacity-85 shadow-[0_2px_6px_rgba(45,34,22,0.12)] ${bubbleTone('user').surfaceClass}`}
                  style={messageFontStyle}
                >
                  <MessageContent content={cleanArchiveUserText(r.preview)} format="text" />
                </div>
              </div>
            )}
            <div className="flex items-center gap-2 rounded-lg border border-dashed border-line/70 bg-bg-soft/60 px-4 py-3 text-xs text-ink-faint">
              <LoaderCircle size={13} className="animate-spin text-accent" aria-hidden="true" />
              <span>正在加载本轮回复…</span>
            </div>
          </div>
        </div>
      )
    }

    return (
      <div className="pb-6">
        <div className="mb-3.5 flex items-center gap-3">
          <div className="h-px flex-1 bg-line/55" />
          <span className="inline-flex items-center rounded-full border border-line/70 bg-bg-card/90 px-2.5 py-0.5 text-[11px] font-medium tabular-nums text-ink-muted shadow-[0_1px_2px_rgba(45,34,22,0.04)]">
            第 {r.index} 轮
          </span>
          <div className="h-px flex-1 bg-line/55" />
        </div>

        <div className="space-y-3.5">
          {r.user && (
            <div className="flex justify-start">
              <div
                data-chat-box
                className={`group/msg relative max-w-[88%] rounded-lg px-3.5 py-2.5 leading-7 shadow-[0_2px_6px_rgba(45,34,22,0.16)] ${bubbleTone('user').surfaceClass}`}
                style={messageFontStyle}
              >
                <MessageContent content={cleanArchiveUserText(r.user.content || '')} format="text" />
              </div>
            </div>
          )}

          <div className="flex justify-start">
            <div
              data-chat-box
              className={`group/msg relative min-w-0 max-w-[92%] rounded-lg px-4 py-3 leading-7 shadow-[0_2px_6px_rgba(45,34,22,0.12)] ${bubbleTone('assistant').surfaceClass}`}
              style={messageFontStyle}
            >
              <div data-chat-box-chrome className="mb-2 flex min-h-6 select-none items-center justify-between gap-3 text-[11px] font-medium text-ink-muted">
                <span className="inline-flex shrink-0 items-center gap-2">
                  <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-accent" />
                  GA Agent
                </span>
                <div className="pointer-events-none flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover/msg:pointer-events-auto group-hover/msg:opacity-100 group-focus-within/msg:pointer-events-auto group-focus-within/msg:opacity-100 [@media(hover:none)]:pointer-events-auto [@media(hover:none)]:opacity-100">
                  <ReplyActions text={detailText} engine="chat" canSave={false} />
                </div>
              </div>

              {hasProcessSection && (
                <div className="mb-2.5 flex items-center gap-2">
                  <button
                    type="button"
                    aria-expanded={isProcessOpen}
                    onClick={() => setOpenConclusion((s) => ({ ...s, [roundKey]: !isProcessOpen }))}
                    className="inline-flex shrink-0 items-center gap-1 rounded-md border border-line/70 bg-bg-soft/85 px-2 py-0.5 text-xs font-medium text-accent transition-colors hover:border-accent/45 hover:bg-accent-soft/50"
                  >
                    <ChevronDisclosureIcon open={isProcessOpen} size={12} />
                    <span>{isProcessOpen ? '收起过程' : '展开过程'}</span>
                  </button>
                  <span className="text-[11px] tabular-nums text-ink-faint">
                    {processStepCount} 步
                  </span>
                </div>
              )}

              {isProcessOpen && hasProcessSection && (
                <RoundProcessPanel
                  convId={convId}
                  roundKey={roundKey}
                  turnSummaries={r.turnSummaries}
                  assistantOrdinal={r.summaryMode ? r.assistantOrdinal : undefined}
                />
              )}

              {detailText && (
                <div className={isProcessOpen && hasProcessSection ? 'border-t border-line/45 pt-3' : ''}>
                  {isProcessOpen && hasProcessSection && (
                    <div className="mb-2 text-xs font-medium text-ink-faint">最终回答</div>
                  )}
                  <MessageContent content={detailText} format="markdown" />
                </div>
              )}
            </div>
          </div>

          {r.others.length > 0 && (
            <div className="space-y-2">
              {r.others.map((m, idx) => (
                <MessageBlock
                  key={`o-${idx}`}
                  m={m}
                  label={m.role || `message ${idx + 1}`}
                  tone="other"
                  messageFontStyle={messageFontStyle}
                />
              ))}
            </div>
          )}
        </div>
      </div>
    )
  }, [convId, messageFontStyle, openConclusion, setOpenConclusion])

  if (rounds.length === 0) {
    return (
      <div className="rounded-2xl border border-dashed border-line/75 bg-bg-card/55 py-10 text-center text-sm text-ink-faint">
        该会话暂无消息
      </div>
    )
  }

  return (
    <VirtualMessageList
      ref={listRef}
      items={rounds}
      scrollRef={scrollRef}
      cacheScope={convId ? `conv:round:${convId}` : undefined}
      virtualizationThreshold={12}
      overscanPx={700}
      itemKey={roundItemKey}
      estimateSize={estimateRoundSize}
      renderItem={renderRound}
      onVisibleRangeChange={onVisibleRangeChange}
    />
  )
}

function RoundProcessPanel({
  convId,
  roundKey,
  turnSummaries,
  assistantOrdinal,
}: {
  convId: string
  roundKey: string
  turnSummaries: TurnSummary[]
  assistantOrdinal?: number
}) {
  const [loadedTurns, setLoadedTurns] = useState<MessageProcessTurn[] | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const fetchTurns = useCallback(() => {
    if (assistantOrdinal === undefined) return
    setLoading(true)
    setError(null)
    void loadConversationProcess(convId, assistantOrdinal)
      .then((turns) => {
        setLoadedTurns(turns)
        setLoading(false)
      })
      .catch((err: unknown) => {
        setError(errorMessageFromError(err))
        setLoading(false)
      })
  }, [convId, assistantOrdinal])

  useEffect(() => {
    if (assistantOrdinal !== undefined && loadedTurns === null && !loading && !error) {
      fetchTurns()
    }
  }, [assistantOrdinal, loadedTurns, loading, error, fetchTurns])

  const displayTurns: { turn: number; summary: string; detail?: string }[] = loadedTurns && loadedTurns.length > 0
    ? loadedTurns.map((t) => ({
        turn: t.turn,
        summary: t.summary || `Turn ${t.turn}`,
        detail: (t.rawContent ?? t.content ?? '').trim() || undefined,
      }))
    : turnSummaries.map((ts) => ({ turn: ts.turn, summary: ts.summary }))

  return (
    <div className="mb-3.5 rounded-lg border border-line/60 bg-bg-soft/75 px-3 py-2.5">
      <div className="mb-2 flex items-center justify-between gap-2 text-xs font-medium text-ink-faint">
        <span>过程详情</span>
        {loading && (
          <span className="inline-flex items-center gap-1 text-[11px]">
            <LoaderCircle size={11} className="animate-spin text-accent" aria-hidden="true" />
            <span>加载中…</span>
          </span>
        )}
      </div>
      {error && (
        <div className="mb-2 flex items-center gap-2 text-xs text-status-danger">
          <span>过程详情加载失败：{error}</span>
          <button type="button" className="ga-btn px-2 py-0.5 text-[11px]" onClick={fetchTurns}>重试</button>
        </div>
      )}
      <div className="space-y-2 border-l-2 border-accent/25 pl-3">
        {displayTurns.map((ts, idx) => (
          ts.detail ? (
            <details key={`${roundKey}-ts-${idx}`} className="text-sm leading-relaxed text-ink">
              <summary className="cursor-pointer list-none select-none py-0.5 hover:text-accent [&::-webkit-details-marker]:hidden">
                <span className="mr-2 inline-block rounded bg-bg-card px-1.5 py-0.5 font-mono text-[11px] font-medium text-ink-muted ring-1 ring-line/60">
                  Turn {ts.turn}
                </span>
                <span className="whitespace-pre-wrap">{ts.summary}</span>
              </summary>
              <div className="mt-1.5 rounded-md border border-line/50 bg-bg-card/60 p-2.5">
                <TranscriptRecordContent content={ts.detail} />
              </div>
            </details>
          ) : (
            <div key={`${roundKey}-ts-${idx}`} className="text-sm leading-relaxed text-ink">
              <span className="mr-2 inline-block rounded bg-bg-card px-1.5 py-0.5 font-mono text-[11px] font-medium text-ink-muted ring-1 ring-line/60">
                Turn {ts.turn}
              </span>
              <span className="whitespace-pre-wrap">{ts.summary}</span>
            </div>
          )
        ))}
      </div>
    </div>
  )
}

export function ConversationFlatView({
  convId,
  messages,
  scrollRef,
  listRef,
  messageFontStyle,
  onVisibleRangeChange,
}: {
  convId?: string
  messages: ArchiveMessage[]
  scrollRef: RefObject<HTMLDivElement>
  listRef?: RefObject<VirtualMessageListHandle>
  messageFontStyle?: CSSProperties
  onVisibleRangeChange?: (range: { start: number; end: number }) => void
}) {
  const renderFlatMessage = useCallback((m: ArchiveMessage, i: number) => {
    const isUser = m.role === 'user'
    const isAssistant = m.role === 'assistant'
    const label = isUser ? '你' : isAssistant ? 'GA Agent' : (m.role || `消息 ${i + 1}`)
    return (
      <div className="pb-3">
        <div className="flex justify-start">
          <div className="w-fit max-w-[90%]">
            <MessageBlock
              m={m}
              label={label}
              tone={isUser ? 'user' : isAssistant ? 'assistant' : 'other'}
              messageFontStyle={messageFontStyle}
            />
          </div>
        </div>
      </div>
    )
  }, [messageFontStyle])

  if (messages.length === 0) {
    return (
      <div className="rounded-2xl border border-dashed border-line/75 bg-bg-card/55 py-10 text-center text-sm text-ink-faint">
        该会话暂无消息
      </div>
    )
  }

  return (
    <VirtualMessageList
      ref={listRef}
      items={messages}
      scrollRef={scrollRef}
      cacheScope={convId ? `conv:flat:${convId}` : undefined}
      virtualizationThreshold={12}
      overscanPx={700}
      itemKey={flatMessageKey}
      estimateSize={estimateFlatMessageSize}
      renderItem={renderFlatMessage}
      onVisibleRangeChange={onVisibleRangeChange}
    />
  )
}

function MessageBlock({
  m,
  label,
  tone,
  messageFontStyle,
}: {
  m: ArchiveMessage
  label: string
  tone: 'user' | 'assistant' | 'other'
  messageFontStyle?: CSSProperties
}) {
  const isUser = tone === 'user'
  const isAssistant = tone === 'assistant'
  const displayText = isUser ? cleanArchiveUserText(m.content || '') : (m.content || '')
  return (
    <div
      data-chat-box
      className={`group/msg rounded-lg px-3.5 py-2.5 leading-7 shadow-[0_2px_6px_rgba(45,34,22,0.13)] ${bubbleTone(tone).surfaceClass}`}
      style={messageFontStyle}
    >
      {isAssistant && (
        <div data-chat-box-chrome className="mb-1.5 flex min-h-6 select-none items-center justify-between gap-3 text-[11px] font-medium text-ink-muted">
          <span className="inline-flex shrink-0 items-center gap-2">
            <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-accent" />
            {label}
          </span>
          <div className="pointer-events-none flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover/msg:pointer-events-auto group-hover/msg:opacity-100 group-focus-within/msg:pointer-events-auto group-focus-within/msg:opacity-100 [@media(hover:none)]:pointer-events-auto [@media(hover:none)]:opacity-100">
            <ReplyActions text={displayText} engine="chat" canSave={false} />
          </div>
        </div>
      )}
      {tone === 'other' && (
        <div data-chat-box-chrome className="mb-1 select-none text-[11px] font-medium text-ink-faint">{label}</div>
      )}
      {/* User prompts are literal input everywhere (live chat, round view);
          the flat view previously markdown-rendered them — converge on text. */}
      <MessageContent
        content={displayText}
        format={isUser ? 'text' : 'markdown'}
      />
    </div>
  )
}

export function ConversationRow({ c, active, titleStyle, onClick }: {
  c: ConversationSummary
  active: boolean
  titleStyle?: CSSProperties
  onClick: () => void
}) {
  const title = summaryDisplayTitle(c)
  const meta = sourceMeta(c.source)
  const lastActive = formatRelativeTime(c.mtime)
  const countsText = conversationCountsText(c)

  return (
    <button
      type="button"
      onClick={onClick}
      aria-current={active ? 'page' : undefined}
      className={`group/row relative block w-full rounded-xl px-3 py-2.5 text-left transition-colors ${
        active
          ? 'bg-accent-soft/55 shadow-[0_1px_3px_rgba(45,34,22,0.08)] ring-1 ring-accent/35'
          : 'hover:bg-bg-soft/75'
      }`}
    >
      {active && (
        <span aria-hidden="true" className="absolute top-2 bottom-2 left-0 w-[3px] rounded-r-full bg-accent" />
      )}
      <div className="flex items-start justify-between gap-2">
        <div
          className={`min-w-0 flex-1 line-clamp-2 break-words text-[13px] leading-snug ${active ? 'font-semibold text-ink' : 'font-medium text-ink/90'}`}
          style={titleStyle}
          title={title}
        >
          {title}
        </div>
        <span
          className={`mt-0.5 shrink-0 rounded-md border px-1.5 py-0.5 text-[10px] font-medium leading-none ${meta.chipClass}`}
          title={`来源：${meta.label}`}
        >
          {meta.label}
        </span>
      </div>
      <div className="mt-1.5 flex items-center justify-between gap-2 text-[11px] tabular-nums text-ink-faint">
        {countsText && (
          <span className="truncate" title={CONVERSATION_COUNTS_HELP}>
            {countsText}
          </span>
        )}
        {lastActive && (
          <span className="ml-auto inline-flex shrink-0 items-center gap-1 whitespace-nowrap">
            <Clock size={10} strokeWidth={1.85} aria-hidden="true" className="opacity-75" />
            <span>{lastActive}</span>
          </span>
        )}
      </div>
    </button>
  )
}
