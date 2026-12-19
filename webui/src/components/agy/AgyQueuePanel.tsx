import { memo, useEffect, useRef, useState, type ComponentProps, type RefObject } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { antiApi, HttpError, type AntiQueuedPromptItem, type AntiQueueState, type AntiQueueEnqueueSubmission } from '@/api/client'
import type { PasteAttachment } from '@/api/types'
import { AntiDockTray } from '@/components/AntiDockTray'
import { dialog } from '@/stores/dialogStore'
import { useDraftStore } from '@/stores/draftStore'
import { toast } from '@/stores/toastStore'
import { EMPTY_ATTACHMENTS, sessionsKey, queuedItemToAttachments, type Run } from '@/utils/agyChatModel'
import { extractErrorMessage } from '@/utils/errors'

type Props = Omit<ComponentProps<typeof AntiDockTray>,
  | 'pendingEditItem' | 'onClearQueue' | 'onMoveQueueItem' | 'onSteerQueueItem' | 'onEditQueueItem'
  | 'onConfirmEditStashDraft' | 'onConfirmEditOverwriteDraft' | 'onCancelPendingEdit' | 'steerPending'
> & {
  draftKey: string
  composerWrapRef: RefObject<HTMLDivElement>
  buildQueuePayload: (text: string, attachments: PasteAttachment[]) => AntiQueueEnqueueSubmission
  enqueueDraft: (args: {
    payload: AntiQueueEnqueueSubmission
    rawPrompt: string
    rawAttachments: PasteAttachment[]
    restoreOnError: boolean
    silent: boolean
  }) => Promise<unknown>
  removeItem: (id: string) => Promise<unknown>
}

// Dispatch and removal are shared with the pre-compact turn card. Editing, reordering
// and steering belong to the dock and should not invalidate the transcript.
export const AgyQueuePanel = memo(function AgyQueuePanel({
  draftKey, composerWrapRef, buildQueuePayload, enqueueDraft, removeItem, queueBusy, ...dock
}: Props) {
  const { sessionId: sid, queueItems } = dock
  const cache = useQueryClient()
  const key = ['anti-runs', sid]
  const queueKey = ['anti-queue', sid]
  const [pendingEditItem, setPendingEditItem] = useState<AntiQueuedPromptItem | null>(null)
  useEffect(() => {
    if (pendingEditItem && !queueItems.some(item => item.id === pendingEditItem.id)) {
      setPendingEditItem(null)
    }
  }, [pendingEditItem, queueItems])
  const clearQueue = useMutation({
    mutationFn: () => antiApi.clearQueue(sid),
    onSuccess: updated => {
      setPendingEditItem(null)
      cache.setQueryData<AntiQueueState>(queueKey, updated)
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '清空队列失败'))
      clearQueue.reset()
    },
  })
  const clearQueueConfirmRef = useRef(false)
  const confirmClearQueue = async () => {
    if (clearQueue.isPending || clearQueueConfirmRef.current) return
    clearQueueConfirmRef.current = true
    try {
      const ok = await dialog.confirm(
        '清空待发队列？',
        `将移除队列中的全部 ${queueItems.length} 条待发消息，清空后无法恢复。`,
        { confirmText: '清空队列', tone: 'danger' },
      )
      if (ok) clearQueue.mutate()
    } finally {
      clearQueueConfirmRef.current = false
    }
  }
  const moveQueued = useMutation({
    mutationFn: ({ qid, direction }: { qid: string; direction: 'up' | 'down' | 'top' }) =>
      antiApi.moveQueuedPrompt(sid, qid, direction),
    onSuccess: updated => {
      cache.setQueryData<AntiQueueState>(queueKey, updated)
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '调整队列顺序失败'))
      moveQueued.reset()
    },
  })
  const steerQueued = useMutation({
    mutationFn: (qid: string) => antiApi.steerQueuedPrompt(sid, qid),
    onSuccess: res => {
      if (res.run) {
        cache.setQueryData<Run[]>(key, old => old?.map(row => row.id === res.run.id ? res.run : row))
        void cache.invalidateQueries({ queryKey: ['anti-live', sid, res.run.id] })
      }
      cache.setQueryData<AntiQueueState>(queueKey, res.queue)
      void cache.invalidateQueries({ queryKey: key })
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
      toast.success('已将该排队消息作为插话发出')
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '排队消息插话失败'))
      steerQueued.reset()
    },
  })
  const applyEditQueuedItem = async (item: AntiQueuedPromptItem, stashCurrentDraft: boolean) => {
    if (queueBusy) return
    const draftState = useDraftStore.getState()
    const currentPrompt = draftState.texts[draftKey] ?? ''
    const currentAttachments = draftState.attachments[draftKey] ?? EMPTY_ATTACHMENTS
    if (stashCurrentDraft && (currentPrompt.trim() || currentAttachments.length > 0)) {
      const payload = buildQueuePayload(currentPrompt, currentAttachments)
      useDraftStore.getState().clearDraftIfMatch(draftKey, currentPrompt, currentAttachments)
      await enqueueDraft({
        payload,
        rawPrompt: currentPrompt,
        rawAttachments: currentAttachments,
        restoreOnError: true,
        silent: true,
      })
    }
    try {
      await removeItem(item.id)
    } catch (error) {
      if (error instanceof HttpError && error.status === 404) {
        setPendingEditItem(null)
        void cache.invalidateQueries({ queryKey: queueKey })
        void cache.invalidateQueries({ queryKey: key })
        toast.info('该排队消息已开始发送，无法再编辑')
        return
      }
      throw error
    }
    useDraftStore.getState().setText(draftKey, item.prompt)
    useDraftStore.getState().setAttachments(draftKey, queuedItemToAttachments(item))
    setPendingEditItem(null)
    requestAnimationFrame(() => composerWrapRef.current?.querySelector('textarea')?.focus())
  }
  const handleEditQueuedItem = (item: AntiQueuedPromptItem) => {
    const draftState = useDraftStore.getState()
    const currentPrompt = draftState.texts[draftKey] ?? ''
    const currentAttachments = draftState.attachments[draftKey] ?? EMPTY_ATTACHMENTS
    if (currentPrompt.trim() || currentAttachments.length > 0) {
      setPendingEditItem(item)
    } else {
      void applyEditQueuedItem(item, false).catch(() => undefined)
    }
  }

  return (
    <AntiDockTray
      {...dock}
      queueBusy={queueBusy || clearQueue.isPending || moveQueued.isPending}
      steerPending={steerQueued.isPending}
      pendingEditItem={pendingEditItem}
      onClearQueue={() => { void confirmClearQueue() }}
      onMoveQueueItem={(qid, direction) => moveQueued.mutate({ qid, direction })}
      onSteerQueueItem={(item) => steerQueued.mutate(item.id)}
      onEditQueueItem={handleEditQueuedItem}
      onConfirmEditStashDraft={() => {
        if (pendingEditItem) void applyEditQueuedItem(pendingEditItem, true).catch(() => undefined)
      }}
      onConfirmEditOverwriteDraft={() => {
        if (pendingEditItem) void applyEditQueuedItem(pendingEditItem, false).catch(() => undefined)
      }}
      onCancelPendingEdit={() => setPendingEditItem(null)}
    />
  )
})
