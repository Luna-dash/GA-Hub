import { memo, useCallback, useEffect, useRef, useState, type MutableRefObject } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import clsx from 'clsx'
import { AlertTriangle, ClipboardList, Clock, Minimize2, ShieldCheck, Zap } from 'lucide-react'
import { antiApi } from '@/api/client'
import {
  AntiTaskProgress,
  usePromotedWaitState,
  type AntiCompactPhaseState,
  type AntiContextWindowState,
  type AntiEvent,
  type AntiLiveWaitState,
} from '@/pages/AntiTaskProgress'
import { resolveApiUrl } from '@/runtime/runtimeConfig'
import { extractErrorMessage } from '@/utils/errors'
import {
  COMPACT_LONG_HINT_SECONDS,
  formatDuration,
  formatKTokens,
  parseIsoMs,
  type Run,
} from '@/utils/agyChatModel'

export function AgyRouteSessionSync({
  sid,
  onSession,
  syncUrlRef,
}: {
  sid: string
  onSession: (id: string) => void
  syncUrlRef: MutableRefObject<((id: string, opts?: { replace?: boolean }) => void) | null>
}) {
  const { pathname, search } = useLocation()
  const navigate = useNavigate()
  const onSessionRef = useRef(onSession)
  onSessionRef.current = onSession
  const sidRef = useRef(sid)
  sidRef.current = sid

  useEffect(() => {
    syncUrlRef.current = (id: string, opts?: { replace?: boolean }) => {
      const next = new URLSearchParams(search)
      if (!id) {
        if (!next.has('session')) return
        next.delete('session')
        const qs = next.toString()
        navigate(qs ? `${pathname}?${qs}` : pathname, { replace: true })
        return
      }
      if (next.get('session') === id) return
      next.set('session', id)
      navigate(`${pathname}?${next.toString()}`, { replace: opts?.replace })
    }
    return () => {
      syncUrlRef.current = null
    }
  }, [navigate, pathname, search, syncUrlRef])

  useEffect(() => {
    const requested = new URLSearchParams(search).get('session')
    if (!requested || requested === sidRef.current) return
    onSessionRef.current(requested)
  }, [search])

  return null
}

export function PolicyModeIcon({ policyId, size = 15 }: { policyId: string; size?: number }) {
  switch (policyId) {
    case 'plan':
      return <ClipboardList size={size} className="shrink-0 text-ink-muted" aria-hidden="true" />
    case 'accept-edits:full-access':
      return <Zap size={size} className="shrink-0 text-status-danger" aria-hidden="true" />
    default:
      return <ShieldCheck size={size} className="shrink-0 text-accent" aria-hidden="true" />
  }
}

export function AgyLiveWaitBanner({
  wait,
  startedMs,
  className = 'mb-2.5',
}: {
  wait: AntiLiveWaitState | null
  startedMs?: number | null
  className?: string
}) {
  const promoted = usePromotedWaitState(wait, wait?.source === 'run' ? startedMs : null)
  const [now, setNow] = useState(Date.now)
  const waitUntilMs = promoted?.waitUntilMs ?? null
  const hasDeadline = typeof waitUntilMs === 'number' && Number.isFinite(waitUntilMs)
  useEffect(() => {
    if (!hasDeadline) return
    let timer: number | null = null
    const start = () => {
      if (timer !== null) return
      setNow(Date.now())
      timer = window.setInterval(() => setNow(Date.now()), 1000)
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
  }, [hasDeadline, waitUntilMs])

  if (!promoted) return null

  const remainingLabel = hasDeadline && waitUntilMs !== null
    ? (waitUntilMs > now ? `预计剩余 ${formatDuration(waitUntilMs - now)}` : '即将到期唤醒')
    : null

  const isBlockedSubagent = promoted.kind === 'subagent_blocked'

  return (
    <div
      data-anti-live-wait-banner={promoted.kind}
      role={isBlockedSubagent ? 'alert' : 'status'}
      className={clsx(
        className,
        'flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs text-ink',
        isBlockedSubagent
          ? 'border-status-warning-line bg-status-warning-soft/75'
          : 'border-accent/30 bg-accent-soft/20',
      )}
    >
      <span className="inline-flex min-w-0 flex-1 items-center gap-2">
        <span
          aria-hidden="true"
          className={clsx(
            'h-2 w-2 shrink-0 animate-pulse rounded-full',
            isBlockedSubagent ? 'bg-status-warning' : 'bg-accent',
          )}
        />
        {isBlockedSubagent
          ? <AlertTriangle size={13} className="shrink-0 text-status-warning" aria-hidden="true" />
          : <Clock size={13} className="shrink-0 text-accent" aria-hidden="true" />}
        <span className={clsx('shrink-0 font-medium', isBlockedSubagent ? 'text-status-warning' : 'text-ink')}>
          {promoted.title}
        </span>
        {promoted.detail && (
          <span className="min-w-0 truncate text-ink-muted" title={promoted.detail}>
            · {promoted.detail}
          </span>
        )}
      </span>
      {remainingLabel && (
        <span className="shrink-0 whitespace-nowrap font-mono text-[11px] tabular-nums text-accent">
          {remainingLabel}
        </span>
      )}
    </div>
  )
}

export function AgyErrors({ items }: { items: (Error | null)[] }) {
  return <>{items.filter(Boolean).map((error, index) =>
    <p role="alert" className="rounded-lg border border-status-danger-line bg-status-danger-soft px-3 py-2 text-sm text-status-danger [overflow-wrap:anywhere]" key={index}>{extractErrorMessage(error, '请求失败')}</p>)}</>
}

export const LiveRunElapsed = memo(function LiveRunElapsed({ startedMs, prefix = '已运行 ' }: { startedMs: number; prefix?: string }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const tick = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      setNow(Date.now())
    }
    const timer = window.setInterval(tick, 1000)
    const onVis = () => { if (document.visibilityState !== 'hidden') setNow(Date.now()) }
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVis)
    return () => {
      window.clearInterval(timer)
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVis)
    }
  }, [])
  return <>{prefix}{formatDuration(Math.max(0, now - startedMs))}</>
})

export const CompactLiveStatusLine = memo(function CompactLiveStatusLine({
  phase,
  startedMs,
  contextUsed,
  inline = false,
}: {
  phase?: AntiCompactPhaseState | null
  startedMs: number | null
  contextUsed?: number | null
  inline?: boolean
}) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const tick = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      setNow(Date.now())
    }
    const timer = window.setInterval(tick, 1000)
    const onVis = () => { if (document.visibilityState !== 'hidden') setNow(Date.now()) }
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVis)
    return () => {
      window.clearInterval(timer)
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVis)
    }
  }, [])
  const elapsedSec = startedMs !== null ? Math.max(0, Math.floor((now - startedMs) / 1000)) : 0
  const hasBigContext = typeof contextUsed === 'number' && contextUsed >= 120_000
  const headline = phase?.detail
    || (elapsedSec >= 15
      ? (hasBigContext ? `正在整理并压缩约 ${formatKTokens(contextUsed!)} 上下文…` : '正在整理并压缩上下文…')
      : '正在连接会话并准备压缩…')
  const subtext = elapsedSec >= COMPACT_LONG_HINT_SECONDS
    ? '上下文体量较大，仍在后台整理中，请耐心等待…'
    : phase?.phase === 'resuming'
      ? '大上下文冷启动恢复会话耗时偏长，属正常现象'
      : (elapsedSec >= 15 || hasBigContext)
        ? (hasBigContext
            ? `待压缩上下文约 ${formatKTokens(contextUsed!)} · 无流式正文属正常现象，通常需 30–120 秒`
            : '大上下文压缩不产生流式正文，通常需 30–120 秒')
        : '压缩过程无流式正文输出，完成后将自动更新上下文占用'
  if (inline) {
    return (
      <span
        data-anti-compact-live-phase={phase?.phase || 'running'}
        className="min-w-0 truncate text-ink-faint"
        title={subtext}
      >
        {elapsedSec >= COMPACT_LONG_HINT_SECONDS ? '上下文较大，仍在后台整理中…' : headline}
      </span>
    )
  }
  return (
    <div
      data-anti-compact-live-phase={phase?.phase || 'running'}
      role="status"
      className="mt-1.5 flex flex-col gap-0.5 text-[11px]"
    >
      <div className="flex items-center gap-1.5 text-ink">
        <span aria-hidden="true" className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-accent" />
        <span>{headline}</span>
      </div>
      <p className="pl-3 text-[11px] leading-snug text-ink-faint">{subtext}</p>
    </div>
  )
})

export const AgyPostCompactLiveStrip = memo(function AgyPostCompactLiveStrip({
  sid,
  postCompactRun,
  modelLabel,
  contextUsed,
  cancelPending,
  onEventsChanged,
  onTurnApprovalRequested,
  onTurnStreamEnded,
  onContextChange,
  onCancelCompact,
}: {
  sid: string
  postCompactRun: Run
  modelLabel?: string | null
  contextUsed?: number | null
  cancelPending?: boolean
  onEventsChanged: () => void
  onTurnApprovalRequested: (rid: string) => void
  onTurnStreamEnded: (rid: string) => void
  onContextChange?: (ctx: AntiContextWindowState | null) => void
  onCancelCompact?: (rid: string) => void
}) {
  const [phase, setPhase] = useState<AntiCompactPhaseState | null>(null)
  const startedMs = parseIsoMs(postCompactRun.started_at)
  const loadEvents = useCallback(
    (signal: AbortSignal) => antiApi.runEvents<AntiEvent[]>(sid, postCompactRun.id, signal),
    [sid, postCompactRun.id],
  )
  const handleApprovalRequested = useCallback(
    () => onTurnApprovalRequested(postCompactRun.id),
    [onTurnApprovalRequested, postCompactRun.id],
  )
  const handleStreamEnded = useCallback(
    () => onTurnStreamEnded(postCompactRun.id),
    [onTurnStreamEnded, postCompactRun.id],
  )
  return (
    <div
      data-anti-postcompact-status
      className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-accent/25 bg-accent-soft/20 px-2.5 py-1.5 text-[11px] text-ink-muted"
    >
      <AntiTaskProgress
        active
        hideProcessChrome
        loadEvents={loadEvents}
        streamUrl={resolveApiUrl(`/api/anti/sessions/${sid}/runs/${postCompactRun.id}/events/stream`)}
        runKey={`${sid}/${postCompactRun.id}`}
        onEventsChanged={onEventsChanged}
        onApprovalRequested={handleApprovalRequested}
        onStreamEnded={handleStreamEnded}
        onContextChange={onContextChange}
        onCompactPhaseChange={setPhase}
      />
      <Minimize2 size={12} className="shrink-0 animate-pulse text-accent" aria-hidden="true" />
      <span className="shrink-0 font-medium text-ink">
        热缓存自动压缩中{modelLabel ? ` (${modelLabel})` : ''}
      </span>
      <span aria-hidden="true" className="text-ink-faint">·</span>
      <CompactLiveStatusLine phase={phase} startedMs={startedMs} contextUsed={contextUsed} inline />
      {startedMs !== null && (
        <span className="ml-auto shrink-0 whitespace-nowrap font-mono text-[10px] tabular-nums text-ink-faint">
          <LiveRunElapsed startedMs={startedMs} />
        </span>
      )}
      {onCancelCompact && (
        <button
          type="button"
          data-anti-postcompact-stop
          disabled={cancelPending}
          onClick={() => onCancelCompact(postCompactRun.id)}
          title="停止后台自动压缩（不影响本轮已完成回复）"
          className="ga-btn-link shrink-0 rounded px-1.5 py-0.5 text-[11px] text-ink-faint hover:text-status-warning disabled:opacity-45"
        >
          停止
        </button>
      )}
    </div>
  )
})
