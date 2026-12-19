import { memo, useEffect, useRef, useState, type MutableRefObject } from 'react'
import { AlertCircle, AlertTriangle } from 'lucide-react'
import { CloseIconButton } from '@/components/ActionIcons'
import type { AntiLiveWaitState } from '@/pages/AntiTaskProgress'
import {
  COMPACT_SILENT_STUCK_SECONDS,
  isAnyCompactRun,
  pickBestFallbackProfile,
  SILENT_STUCK_SECONDS,
  SOFT_STOP_ESCALATION_MS,
  type Run,
} from '@/utils/agyChatModel'

export const AgyRunStatus = memo(function AgyRunStatus({
  stoppingRunId,
  onEscalate,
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
  stoppingRunId: string | null
  onEscalate: () => void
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
  const runId = current?.id
  useEffect(() => {
    if (!stoppingRunId || stoppingRunId !== runId || canForceStop) return
    const timer = window.setTimeout(onEscalate, SOFT_STOP_ESCALATION_MS)
    return () => window.clearTimeout(timer)
  }, [stoppingRunId, runId, canForceStop, onEscalate])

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
