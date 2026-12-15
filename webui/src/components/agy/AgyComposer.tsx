import { memo, useCallback, useEffect, useMemo, useRef, useState, type MutableRefObject, type ReactNode, type RefObject } from 'react'
import { useQuery } from '@tanstack/react-query'
import { AlertCircle, AlertTriangle } from 'lucide-react'
import { antiApi } from '@/api/client'
import type { PasteAttachment } from '@/api/types'
import { CloseIconButton } from '@/components/ActionIcons'
import { ImagePasteInput } from '@/components/ImagePasteInput'
import { DEFAULT_ANTI_COMMANDS, filterAntiSlashCommands } from '@/components/antiSlashCommands'
import type { AntiLiveWaitState } from '@/pages/AntiTaskProgress'
import { useDraftStore } from '@/stores/draftStore'
import {
  COMPACT_SILENT_STUCK_SECONDS,
  EMPTY_ATTACHMENTS,
  isAnyCompactRun,
  pickBestFallbackProfile,
  SILENT_STUCK_SECONDS,
  type Run,
} from '@/utils/agyChatModel'

export const AgyComposerBanners = memo(function AgyComposerBanners({
  current,
  activeApprovalId,
  healthyWaitState,
  hasWorkingSubagents = false,
  lastActivityAtRef,
  activityNotifyRef,
  canForceStop,
  recoveryDismissed,
  showUncertainSendNotice,
  isRateLimited,
  rateLimitDismissed,
  queryErrorMessage,
  dismissedQueryError,
  cancelSubagentConfirmOpen,
  subagentCount,
  sendPending,
  cancelPending,
  cancelForce,
  resetAcpPending,
  switchAndRetryPending,
  fallbackProfile,
  rateLimitResetHint,
  onConfirmStopSubagents,
  onCancelStopSubagents,
  onRetryUncertain,
  onAbandonUncertain,
  onForceCancel,
  onForceResetAcp,
  onDismissRecovery,
  onSwitchAndRetry,
  onOpenProfiles,
  onDismissRateLimit,
  onRetryQueries,
  onDismissQueryError,
}: {
  current: Run | undefined
  activeApprovalId: string | null
  healthyWaitState: AntiLiveWaitState | null
  hasWorkingSubagents?: boolean
  lastActivityAtRef: MutableRefObject<number>
  activityNotifyRef: MutableRefObject<(() => void) | null>
  canForceStop: boolean
  recoveryDismissed: boolean
  showUncertainSendNotice: boolean
  isRateLimited: boolean
  rateLimitDismissed: boolean
  queryErrorMessage: string | null
  dismissedQueryError: string | null
  cancelSubagentConfirmOpen: boolean
  subagentCount: number
  sendPending: boolean
  cancelPending: boolean
  cancelForce: boolean
  resetAcpPending: boolean
  switchAndRetryPending: boolean
  fallbackProfile: ReturnType<typeof pickBestFallbackProfile>
  rateLimitResetHint: string | null
  onConfirmStopSubagents: () => void
  onCancelStopSubagents: () => void
  onRetryUncertain: () => void
  onAbandonUncertain: () => void
  onForceCancel: () => void
  onForceResetAcp: () => void
  onDismissRecovery: () => void
  onSwitchAndRetry: (profileId: string) => void
  onOpenProfiles: () => void
  onDismissRateLimit: () => void
  onRetryQueries: () => void
  onDismissQueryError: (msg: string) => void
}) {
  const [silentNow, setSilentNow] = useState(Date.now)
  useEffect(() => {
    if (!current || activeApprovalId) return
    let timer: number | null = null
    const start = () => {
      if (timer !== null) return
      setSilentNow(Date.now())
      timer = window.setInterval(() => setSilentNow(Date.now()), 5000)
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
  }, [current, activeApprovalId])
  const isCompactCurrent = isAnyCompactRun(current)
  const silentSeconds = current && !activeApprovalId ? Math.max(0, Math.floor((silentNow - lastActivityAtRef.current) / 1000)) : 0
  const silentStuckThreshold = isCompactCurrent
    ? COMPACT_SILENT_STUCK_SECONDS
    : healthyWaitState || hasWorkingSubagents || current?.status === 'queued' || current?.status === 'submitting'
      ? 240
      : SILENT_STUCK_SECONDS
  const isSilentStuck = silentSeconds >= silentStuckThreshold
  const isSilentStuckRef = useRef(isSilentStuck)
  isSilentStuckRef.current = isSilentStuck
  useEffect(() => {
    activityNotifyRef.current = () => {
      if (isSilentStuckRef.current) setSilentNow(Date.now())
    }
    return () => {
      activityNotifyRef.current = null
    }
  }, [activityNotifyRef])
  const showRecoveryBar = Boolean(current && (canForceStop || isSilentStuck))
  const showRecoveryNotice = !showUncertainSendNotice && Boolean(showRecoveryBar && current && !recoveryDismissed)
  const showRateLimitNotice = !showUncertainSendNotice && !showRecoveryNotice && Boolean(isRateLimited && !rateLimitDismissed)
  const showQueryErrorNotice = !showUncertainSendNotice && !showRecoveryNotice && !showRateLimitNotice
    && Boolean(queryErrorMessage && dismissedQueryError !== queryErrorMessage)

  return (
    <>
      {cancelSubagentConfirmOpen && current ? (
        <div
          data-anti-cancel-subagent-confirm
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-t-xl border-b border-status-warning-line/70 bg-status-warning-soft/75 px-3 py-1.5 text-xs text-ink"
        >
          <span className="inline-flex min-w-0 flex-1 items-center gap-1.5 text-status-warning">
            <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0">
              当前有 {subagentCount || 1} 个子代理仍在运行，停止本轮将同时中止这些子代理，确认停止？
            </span>
          </span>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              className="ga-btn-sm-danger"
              onClick={onConfirmStopSubagents}
            >
              确认停止
            </button>
            <button
              type="button"
              className="ga-btn-sm"
              onClick={onCancelStopSubagents}
            >
              继续等待
            </button>
          </div>
        </div>
      ) : null}
      {!(cancelSubagentConfirmOpen && current) && showUncertainSendNotice && (
        <div
          data-anti-uncertain-send-bar
          role="status"
          className="flex flex-wrap items-center justify-between gap-2 rounded-t-xl border-b border-status-warning-line/55 bg-status-warning-soft/50 px-3 py-1.5 text-xs text-ink"
        >
          <span className="inline-flex min-w-0 flex-1 items-center gap-1.5 text-status-warning">
            <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0">无法确认请求是否已送达，重试将沿用同一请求</span>
          </span>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              className="ga-btn-sm-primary"
              disabled={sendPending}
              onClick={onRetryUncertain}
            >
              重试
            </button>
            <button
              type="button"
              className="ga-btn-link px-1.5 py-0.5 text-[11px] text-ink-muted hover:text-ink"
              onClick={onAbandonUncertain}
            >
              继续编辑
            </button>
          </div>
        </div>
      )}
      {!(cancelSubagentConfirmOpen && current) && showRecoveryNotice && current && (
        <div
          data-anti-force-stop-bar
          role="status"
          className="flex flex-wrap items-center justify-between gap-2 rounded-t-xl border-b border-status-warning-line/55 bg-status-warning-soft/50 px-3 py-1.5 text-xs text-ink"
        >
          <span className="inline-flex min-w-0 flex-1 items-center gap-1.5 text-status-warning">
            <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0">
              {isCompactCurrent
                ? (canForceStop
                    ? '上下文压缩暂未响应停止，可强制终止（保留原上下文）'
                    : `上下文压缩已持续 ${silentSeconds}s 尚未返回，上下文较大可能仍在整理或已卡住`)
                : (canForceStop
                    ? '任务暂未响应停止，可强制终止（保留上下文）'
                    : `已 ${silentSeconds}s 无新输出，可能已卡住（保留上下文）`)}
            </span>
          </span>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              className="ga-btn-sm-danger"
              disabled={cancelPending && cancelForce}
              onClick={onForceCancel}
            >
              {cancelPending && cancelForce ? '强制终止中…' : '强制终止'}
            </button>
            <button
              type="button"
              className="ga-btn-link-muted px-1.5 py-0.5 text-[11px]"
              disabled={resetAcpPending}
              onClick={onForceResetAcp}
            >
              {resetAcpPending ? '重连中…' : '强制重连 ACP'}
            </button>
            <CloseIconButton
              label="关闭提示"
              title="暂时隐藏提示"
              variant="compact"
              iconSize={13}
              className="rounded-md"
              onClick={onDismissRecovery}
            />
          </div>
        </div>
      )}
      {!(cancelSubagentConfirmOpen && current) && showRateLimitNotice && (
        <div
          data-anti-rate-limit-switch
          role="status"
          className="flex flex-wrap items-center justify-between gap-2 rounded-t-xl border-b border-status-warning-line/55 bg-status-warning-soft/50 px-3 py-1.5 text-xs text-ink"
        >
          <span className="inline-flex min-w-0 flex-1 items-center gap-1.5 text-status-warning">
            <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0">
              当前账号额度受限{rateLimitResetHint ? `（${rateLimitResetHint}）` : ''}，可切换账号继续当前上下文
            </span>
          </span>
          <div className="flex shrink-0 flex-wrap items-center gap-1.5">
            {fallbackProfile && (
              <button
                type="button"
                className="ga-btn-sm-primary shrink-0"
                disabled={switchAndRetryPending || Boolean(current)}
                onClick={() => onSwitchAndRetry(fallbackProfile.profile.id)}
              >
                {switchAndRetryPending
                  ? '切换重试中…'
                  : `一键切换到「${fallbackProfile.profile.name}」${typeof fallbackProfile.pct === 'number' ? `（剩余 ${fallbackProfile.pct}%）` : ''}并重试`}
              </button>
            )}
            <button type="button" className="ga-btn-warning-sm shrink-0" onClick={onOpenProfiles}>
              切换可用账号
            </button>
            <CloseIconButton
              label="关闭提示"
              title="关闭提示"
              variant="compact"
              iconSize={13}
              className="rounded-md"
              onClick={onDismissRateLimit}
            />
          </div>
        </div>
      )}
      {!(cancelSubagentConfirmOpen && current) && showQueryErrorNotice && queryErrorMessage && (
        <div
          data-anti-query-error-bar
          role="alert"
          className="flex items-center justify-between gap-2 rounded-t-xl border-b border-status-danger-line/55 bg-status-danger-soft/50 px-3 py-1.5 text-xs text-status-danger"
        >
          <span className="inline-flex min-w-0 flex-1 items-center gap-1.5">
            <AlertCircle size={14} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0 truncate" title={queryErrorMessage}>{queryErrorMessage}</span>
          </span>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              className="ga-btn-sm"
              onClick={onRetryQueries}
            >
              重试
            </button>
            <CloseIconButton
              label="关闭提示"
              title="关闭提示"
              variant="compact"
              iconSize={13}
              className="rounded-md"
              onClick={() => onDismissQueryError(queryErrorMessage)}
            />
          </div>
        </div>
      )}
    </>
  )
})

export const AgyComposerInput = memo(function AgyComposerInput({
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
