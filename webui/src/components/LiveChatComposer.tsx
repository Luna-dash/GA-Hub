import { useCallback } from 'react'
import { ImagePasteInput } from './ImagePasteInput'
import { ChatComposerFrame } from './ChatLayout'
import type { PasteAttachment } from '@/api/types'
import type { SlashCommand } from './slashCommands'
import { useDraftStore } from '@/stores/draftStore'
import { useChatStore } from '@/stores/chatStore'

const EMPTY_ATTACHMENTS: PasteAttachment[] = []

export interface LiveChatDraftSnapshot {
  draftKey: string
  text: string
  attachments: PasteAttachment[]
}

interface LiveChatComposerProps {
  draftKey: string
  sessionId?: string
  onSubmit: (draft: LiveChatDraftSnapshot) => void
  onSchedule?: () => void
  onStop?: () => void
  stopActive?: boolean
  stopDisabled?: boolean
  stopTitle?: string
  stopState?: 'idle' | 'stopping' | 'force'
  onSlashCommand?: (
    command: Exclude<SlashCommand['name'], '/btw'>,
    draft: LiveChatDraftSnapshot,
  ) => void
  placeholder?: string
  disabled?: boolean
  submitDisabled?: boolean
  /** Scheduling does not require the session to be idle. */
  scheduleDisabled?: boolean
}

/** Read a stable event-time snapshot without subscribing the page container. */
export function readLiveChatDraftSnapshot(draftKey: string): LiveChatDraftSnapshot {
  const drafts = useDraftStore.getState()
  return {
    draftKey,
    text: drafts.texts[draftKey] ?? '',
    attachments: [...(drafts.attachments[draftKey] ?? EMPTY_ATTACHMENTS)],
  }
}

/**
 * Owns the high-frequency draft subscription. Typing and attachment changes
 * update this leaf without re-rendering LiveChat's transcript or page chrome.
 */
export function LiveChatComposer({
  draftKey,
  sessionId,
  onSubmit,
  onSchedule,
  onStop,
  stopActive,
  stopDisabled,
  stopTitle,
  stopState,
  onSlashCommand,
  placeholder,
  disabled,
  submitDisabled,
  scheduleDisabled,
}: LiveChatComposerProps) {
  const text = useDraftStore((state) => state.texts[draftKey] ?? '')
  const attachments = useDraftStore((state) => state.attachments[draftKey] ?? EMPTY_ATTACHMENTS)
  const submissions = useDraftStore((state) => state.submissions)
  const pending = Object.values(submissions).filter((item) => item.key === draftKey)
  const recovery = pending.filter((item) => item.status !== 'sending')
  const submitting = pending.some((item) => item.status !== 'failed')
  const setText = useCallback(
    (value: string) => useDraftStore.getState().setText(draftKey, value),
    [draftKey],
  )
  const setAttachments = useCallback(
    (value: PasteAttachment[]) => useDraftStore.getState().setAttachments(draftKey, value),
    [draftKey],
  )

  return (
    <ChatComposerFrame>
      <ImagePasteInput
        key={draftKey}
        btwSessionId={sessionId}
        text={text}
        onText={setText}
        attachments={attachments}
        onAttachments={setAttachments}
        onSubmit={() => onSubmit(readLiveChatDraftSnapshot(draftKey))}
        onSchedule={onSchedule}
        onStop={onStop}
        stopActive={stopActive}
        stopDisabled={stopDisabled}
        stopTitle={stopTitle}
        stopState={stopState}
        onSlashCommand={onSlashCommand
          ? (command) => onSlashCommand(command, readLiveChatDraftSnapshot(draftKey))
          : undefined}
        placeholder={placeholder}
        disabled={disabled}
        submitDisabled={submitDisabled || submitting}
        scheduleDisabled={(scheduleDisabled ?? submitDisabled) || submitting}
      />
      {pending.some((item) => item.status === 'sending') && (
        <span role="status" className="sr-only">发送中…</span>
      )}
      {recovery.map((item) => (
        <div key={item.id} role="status" className="flex flex-wrap items-center gap-2 px-3 pb-2 text-xs text-ink-muted">
          <span>{item.status === 'uncertain'
            ? '发送状态未确认，请先核对对话，避免重复发送。'
            : '未发送内容已保留；当前草稿不会被覆盖。'}</span>
          <button
            type="button"
            className="ga-btn-link shrink-0 px-1 py-0 text-[11px]"
            disabled={disabled || text !== '' || attachments.length > 0}
            onClick={() => {
              if (useDraftStore.getState().restoreSubmission(item.id) && item.stageId) {
                useChatStore.getState().rollbackWebui(item.stageId)
              }
            }}
          >恢复未发送内容</button>
          <button
            type="button"
            className="ga-btn-link-muted shrink-0 px-1 py-0 text-[11px]"
            disabled={disabled}
            onClick={() => {
              const dismissed = useDraftStore.getState().dismissSubmission(item.id)
              if (dismissed?.stageId) {
                useChatStore.getState().rollbackWebui(dismissed.stageId)
              }
            }}
          >{item.status === 'uncertain' ? '放弃等待' : '丢弃备份'}</button>
        </div>
      ))}
    </ChatComposerFrame>
  )
}
