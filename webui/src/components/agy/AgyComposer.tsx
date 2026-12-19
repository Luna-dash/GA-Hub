import { memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from 'react'
import { useQuery } from '@tanstack/react-query'
import { antiApi } from '@/api/client'
import type { PasteAttachment } from '@/api/types'
import { ImagePasteInput } from '@/components/ImagePasteInput'
import { DEFAULT_ANTI_COMMANDS, filterAntiSlashCommands } from '@/components/antiSlashCommands'
import { useDraftStore } from '@/stores/draftStore'
import { EMPTY_ATTACHMENTS } from '@/utils/agyChatModel'

export const AgyComposer = memo(function AgyComposer({
  draftKey,
  effectiveProfileId,
  hasConversation,
  composerWrapRef,
  hasCurrent,
  hasPending,
  isCompacting = false,
  isActiveQuestion,
  activeApprovalId,
  canNativeSteer,
  historyIsSuccess,
  sendIsPending,
  sendIsError,
  replyingQuestion,
  approveIsPending,
  steerIsPending,
  enqueueIsPending,
  hasLiveSubagents,
  canForceStop,
  composerStopActive,
  composerStopState,
  isStoppingPending,
  pendingCancelling,
  cancelIsPending,
  cancelForce,
  submitAccessory,
  onSubmit,
  onReplyToQuestion,
  onQueueCurrentInput,
  onSteerCurrentInput,
  onStop,
}: {
  draftKey: string
  effectiveProfileId: string
  hasConversation: boolean
  composerWrapRef: RefObject<HTMLDivElement>
  hasCurrent: boolean
  hasPending: boolean
  isCompacting?: boolean
  isActiveQuestion: boolean
  activeApprovalId: string | null
  canNativeSteer: boolean
  historyIsSuccess: boolean
  sendIsPending: boolean
  sendIsError: boolean
  replyingQuestion: boolean
  approveIsPending: boolean
  steerIsPending: boolean
  enqueueIsPending: boolean
  hasLiveSubagents: boolean
  canForceStop: boolean
  composerStopActive: boolean
  composerStopState: 'idle' | 'stopping' | 'force'
  isStoppingPending: boolean
  pendingCancelling: boolean
  cancelIsPending: boolean
  cancelForce: boolean
  submitAccessory: ReactNode
  onSubmit: () => void
  onReplyToQuestion: () => void
  onQueueCurrentInput: () => void
  onSteerCurrentInput: () => void
  onStop: () => void
}) {
  const prompt = useDraftStore(state => state.texts[draftKey] ?? '')
  const attachments = useDraftStore(state => state.attachments[draftKey] ?? EMPTY_ATTACHMENTS)
  const setPrompt = useCallback((value: string) => useDraftStore.getState().setText(draftKey, value), [draftKey])
  const setAttachments = useCallback((value: PasteAttachment[]) => useDraftStore.getState().setAttachments(draftKey, value), [draftKey])
  const [slashActiveIndex, setSlashActiveIndex] = useState(0)
  const [dismissedSlashText, setDismissedSlashText] = useState<string | null>(null)

  const slashMatch = /^\/(\S*)$/.exec(prompt.trimStart())
  const slashQuery = slashMatch ? slashMatch[1].toLowerCase() : ''
  const showSlashMenu = !hasPending && Boolean(slashMatch) && dismissedSlashText !== prompt
  const commands = useQuery({
    queryKey: ['anti-commands', effectiveProfileId],
    enabled: Boolean(effectiveProfileId && (showSlashMenu || hasConversation)),
    queryFn: ({ signal }) => antiApi.commands(signal),
    staleTime: 60_000,
    retry: false,
  })
  const { refetch: refetchCommands } = commands
  const prevShowSlashRef = useRef(false)
  useEffect(() => {
    const openedNow = showSlashMenu && !prevShowSlashRef.current
    prevShowSlashRef.current = showSlashMenu
    if (openedNow && effectiveProfileId && commands.dataUpdatedAt > 0) {
      void refetchCommands()
    }
  }, [showSlashMenu, effectiveProfileId, commands.dataUpdatedAt, refetchCommands])
  const rawCommands = commands.data?.items ?? DEFAULT_ANTI_COMMANDS
  const {
    items: filteredCommands,
    hiddenCount: hiddenCommandCount,
    totalAvailable: availableCommandCount,
  } = useMemo(
    () => filterAntiSlashCommands(rawCommands, slashQuery),
    [rawCommands, slashQuery],
  )
  const safeSlashActiveIndex = filteredCommands.length > 0
    ? Math.max(0, Math.min(slashActiveIndex, filteredCommands.length - 1))
    : 0

  useEffect(() => {
    if (showSlashMenu) {
      setSlashActiveIndex(prev => (prev === 0 ? prev : 0))
    }
  }, [prompt, showSlashMenu])

  const applySlashCommand = (cmdName: string) => {
    setPrompt(`/${cmdName} `)
    setDismissedSlashText(null)
    requestAnimationFrame(() => composerWrapRef.current?.querySelector('textarea')?.focus())
  }

  const handleTextChange = useCallback((value: string) => {
    setDismissedSlashText(prev => (prev === null ? prev : null))
    setPrompt(value)
  }, [setPrompt])

  return (
    <ImagePasteInput
      key={draftKey}
      text={prompt}
      onText={handleTextChange}
      attachments={attachments}
      onAttachments={setAttachments}
      inputLabel="发给 Agy"
      placeholder={isActiveQuestion
        ? (hasCurrent
          ? '可点击上方选项，或直接在此输入自定义回答（Enter 跳过选项并发送给 Agy）…'
          : '可点击上方选项，或直接在此输入自定义回答发送给 Agy…')
        : (hasCurrent
          ? (isCompacting
            ? '上下文压缩中：可提前输入下一条消息按 Enter 排队，压缩完成后自动发送…'
            : activeApprovalId
              ? '当前任务正在等待上方审批确认；可提前输入下一条消息加入排队…'
              : canNativeSteer
                ? '任务运行中：Enter 加入排队，Ctrl+Enter 插话纠偏…'
                : '任务运行中，输入内容后按 Enter 加入排队，本轮结束后自动发送…')
          : '发给 Agy，输入 / 查看原生命令，可粘贴/拖放图片或文件…')}
      maxLength={24000}
      onSubmit={onSubmit}
      submitDisabled={hasCurrent || hasPending || isCompacting || sendIsPending || replyingQuestion || !historyIsSuccess}
      activeSubmit={hasCurrent && !hasPending ? (
        isActiveQuestion
          ? {
            label: '自定义回复',
            title: '跳过上方选项，将当前输入作为自定义回答发送给 Agy',
            icon: 'send',
            disabled: replyingQuestion || approveIsPending || steerIsPending || enqueueIsPending || sendIsPending || !historyIsSuccess,
            onSubmit: onReplyToQuestion,
          }
          : {
            label: '加入排队',
            title: isCompacting
              ? '加入排队，压缩完成后自动发送'
              : canNativeSteer
                ? '加入待发队列（Enter 加入排队 · Ctrl+Enter 插话纠偏）'
                : '加入排队，本轮结束后自动发送',
            icon: 'queue',
            hideButton: true,
            disabled: enqueueIsPending || sendIsPending || !historyIsSuccess,
            onSubmit: onQueueCurrentInput,
            ...(canNativeSteer ? {
              secondary: {
                disabled: steerIsPending || sendIsPending || !historyIsSuccess,
                onSubmit: onSteerCurrentInput,
              },
            } : {}),
          }
      ) : undefined}
      slashAutocomplete={showSlashMenu ? {
        open: true,
        ariaLabel: 'Agy 原生命令',
        items: filteredCommands.map(cmd => ({
          name: cmd.name,
          displayName: `/${cmd.name}`,
          hint: cmd.hint,
          description: cmd.description,
        })),
        emptyMessage: availableCommandCount === 0
          ? '当前没有可用的原生命令，按 Esc 关闭'
          : `未找到匹配 /${slashQuery} 的原生命令，按 Esc 关闭或继续输入`,
        footerHint: hiddenCommandCount > 0
          ? `已折叠 ${hiddenCommandCount} 个低频命令，继续输入关键词可搜索`
          : undefined,
        itemCount: filteredCommands.length,
        activeIndex: safeSlashActiveIndex,
        onActiveIndexChange: setSlashActiveIndex,
        onSelectIndex: (idx) => {
          const clamped = filteredCommands.length > 0 ? Math.max(0, Math.min(idx, filteredCommands.length - 1)) : -1
          const picked = clamped >= 0 ? filteredCommands[clamped] : undefined
          if (picked) applySlashCommand(picked.name)
        },
        onClose: () => {
          setDismissedSlashText(prompt)
        },
      } : undefined}
      submitAccessory={submitAccessory}
      submitLabel={hasPending && sendIsError ? '查询或重试同一请求' : '发送'}
      stopActive={composerStopActive}
      stopState={composerStopState}
      stopDisabled={isStoppingPending
        ? pendingCancelling
        : (cancelIsPending && (!canForceStop || cancelForce))}
      stopTitle={canForceStop
        ? (isCompacting ? '强制终止压缩并重置 ACP 进程' : '强制终止当前任务并重置 ACP 进程')
        : (composerStopState === 'stopping'
          ? (isCompacting ? '正在停止上下文压缩…' : '正在停止当前任务…')
          : (isStoppingPending
            ? '取消本次发送'
            : (isCompacting
              ? '停止上下文压缩'
              : (hasLiveSubagents
                ? '停止当前任务（将同时中止运行中的子代理）'
                : '停止当前会话任务'))))}
      onStop={onStop}
    />
  )
})
