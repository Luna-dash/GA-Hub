import { memo, type CSSProperties, type RefObject, type ReactNode } from 'react'
import clsx from 'clsx'
import { Minimize2 } from 'lucide-react'
import { chatTranscriptClass } from '@/components/ChatLayout'
import { VirtualMessageList, type VirtualMessageListHandle } from '@/components/VirtualMessageList'
import { bubbleTone } from '@/components/bubbleTone'
import { AntiIcon } from '@/components/AntiMark'
import { UserAttachments } from '@/components/MessageBubble'
import { UserPromptContent } from '@/components/UserPromptContent'
import {
  antiDisplayEntryKey, estimateAntiDisplayEntrySize, extractCompactFocusInstruction,
  isManualCompactPrompt, type AntiDisplayTurnEntry, type PendingSubmission,
} from '@/utils/agyChatModel'

interface Props {
  sid: string
  transcript: RefObject<HTMLDivElement>
  virtualListRef: RefObject<VirtualMessageListHandle>
  stuckBottom: boolean
  displayEntries: readonly AntiDisplayTurnEntry[]
  pinnedRunKeys?: ReadonlySet<string>
  renderAntiTurn: (entry: AntiDisplayTurnEntry, index: number, meta: { isLast: boolean }) => ReactNode
  ensureAntiRangeLoaded: (start: number, end: number) => void
  showEmpty: boolean
  loading: boolean
  compacting: boolean
  hasCurrent: boolean
  showOptimisticPending: boolean
  pending?: PendingSubmission
  pendingCancelling: boolean
  messageFontStyle: CSSProperties
  fontScalePercent: number
  sendFailed: boolean
}

export const AgyMessageViewport = memo(function AgyMessageViewport({
  sid, transcript, virtualListRef, stuckBottom, displayEntries, pinnedRunKeys, renderAntiTurn,
  ensureAntiRangeLoaded, showEmpty, loading, compacting, hasCurrent, showOptimisticPending,
  pending, pendingCancelling, sendFailed, messageFontStyle, fontScalePercent,
}: Props) {
  return (
    <div ref={transcript} tabIndex={-1} className={clsx(chatTranscriptClass, '[contain:layout_style]')} data-anti-chat-scroll data-chat-scope>
      {showEmpty && <div className="flex h-full flex-col items-center justify-center gap-3 p-4 text-center text-sm text-ink-faint">
        <AntiIcon className="h-11 w-11 text-accent" />
        {loading ? '正在加载 Agy 会话…' : '想让 Agy 为这个项目做什么？'}
      </div>}
      {displayEntries.length > 0 && (
        <VirtualMessageList
          key={sid}
          ref={virtualListRef}
          items={displayEntries}
          scrollRef={transcript}
          pinnedToBottom={stuckBottom}
          virtualizationThreshold={24}
          minVirtualizeItems={6}
          rowGap="0.75rem"
          pinnedKeys={pinnedRunKeys}
          cacheScope={`anti:${sid}`}
          itemKey={antiDisplayEntryKey}
          estimateSize={estimateAntiDisplayEntrySize}
          renderItem={renderAntiTurn}
          onVisibleRangeChange={(range) => ensureAntiRangeLoaded(range.start, range.end)}
        />
      )}
      {compacting && !hasCurrent && (
        <div className={displayEntries.length > 0 ? 'mt-3' : undefined}>
          <article className="space-y-1.5" data-anti-turn={displayEntries.length} data-anti-pending-turn="true">
            <div
              data-anti-compact-card="optimistic"
              data-anti-compact-state="active"
              className="w-full rounded-xl border border-accent/35 bg-accent-soft/20 px-3.5 py-2.5 text-xs text-ink"
            >
              <div className="flex items-center gap-2 font-medium">
                <Minimize2 size={13} className="shrink-0 animate-pulse text-accent" aria-hidden="true" />
                <span>正在发起上下文压缩…</span>
                <span className="rounded bg-bg-panel/85 px-1.5 py-0.5 font-mono text-[10px] leading-none text-ink-faint">
                  手动按钮
                </span>
              </div>
              <p className="mt-1 text-[11px] text-ink-faint">
                压缩过程无流式正文输出，大上下文通常需 30–120 秒
              </p>
            </div>
          </article>
        </div>
      )}
      {showOptimisticPending && pending && (
        <div className={displayEntries.length > 0 ? 'mt-3' : undefined}>
          {isManualCompactPrompt(pending.rawPrompt) ? (
            <article
              className="space-y-1.5"
              key={`pending-${pending.body.operation}`}
              data-anti-turn={displayEntries.length}
              data-anti-pending-turn="true"
            >
              <div
                data-anti-compact-card="optimistic"
                data-anti-compact-state={sendFailed ? 'error' : 'active'}
                className={clsx(
                  'w-full rounded-xl border px-3.5 py-2.5 text-xs text-ink',
                  sendFailed
                    ? 'border-status-warning-line/70 bg-status-warning-soft/45'
                    : 'border-accent/35 bg-accent-soft/20',
                )}
              >
                <div className="flex items-center gap-2 font-medium">
                  <Minimize2 size={13} className={clsx('shrink-0 text-accent', !sendFailed && 'animate-pulse')} aria-hidden="true" />
                  <span>
                    {sendFailed
                      ? '压缩请求状态未确认'
                      : pendingCancelling
                        ? '正在取消本次压缩…'
                        : '正在发起上下文压缩…'}
                  </span>
                  <span className="rounded bg-bg-panel/85 px-1.5 py-0.5 font-mono text-[10px] leading-none text-ink-faint">
                    /compact
                  </span>
                </div>
                {extractCompactFocusInstruction(pending.rawPrompt) && (
                  <p data-anti-compact-focus className="mt-1 text-[11px] text-ink-muted">
                    聚焦要求：{extractCompactFocusInstruction(pending.rawPrompt)}
                  </p>
                )}
                {!sendFailed && (
                  <p className="mt-1 text-[11px] text-ink-faint">
                    压缩过程无流式正文输出，大上下文通常需 30–120 秒
                  </p>
                )}
              </div>
            </article>
          ) : (
          <article
            className="space-y-2"
            key={`pending-${pending.body.operation}`}
            data-anti-turn={displayEntries.length}
            data-anti-pending-turn="true"
          >
            {(pending.rawPrompt || pending.rawAttachments.length > 0) && (
              <div className="flex justify-start">
                <div className="max-w-[80%] flex items-end gap-1.5">
                  <div className="min-w-0 flex flex-col items-start gap-2">
                    {pending.rawAttachments.length > 0 && <UserAttachments atts={pending.rawAttachments} />}
                    {pending.rawPrompt && (
                      <div
                        data-chat-box
                        className={`min-w-0 max-w-full rounded-lg px-3.5 py-2.5 leading-7 shadow-[0_2px_6px_rgba(45,34,22,0.16)] ${bubbleTone('user').surfaceClass}`}
                        style={messageFontStyle}
                      >
                        <UserPromptContent content={pending.rawPrompt} fontScalePercent={fontScalePercent} />
                      </div>
                    )}
                  </div>
                  <span className="mb-1 shrink-0 select-none whitespace-nowrap text-[10px] leading-none text-ink-faint">
                    {sendFailed ? '发送状态未确认' : '发送中…'}
                  </span>
                </div>
              </div>
            )}
            {!sendFailed && (
              <div className="flex justify-start">
                <div className="max-w-full min-w-0 w-full flex flex-col items-start gap-1.5">
                  <div
                    data-chat-box
                    className={clsx(
                      'w-full min-w-0 max-w-full relative rounded-lg px-3.5 py-3 shadow-[0_2px_6px_rgba(45,34,22,0.13)]',
                      bubbleTone('assistant').surfaceClass,
                    )}
                  >
                    <div className="mb-1.5 flex items-center gap-1.5 text-[11px] font-semibold text-accent">
                      <AntiIcon className="h-3.5 w-3.5 shrink-0" />
                      <span>Agy</span>
                    </div>
                    <div className="flex items-center gap-2 text-xs text-ink-muted">
                      <span aria-hidden="true" className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-accent" />
                      <span>{pendingCancelling ? '正在取消本次发送…' : '正在提交并启动任务…'}</span>
                    </div>
                  </div>
                </div>
              </div>
            )}
          </article>
          )}
        </div>
      )}
    </div>
  )
})
