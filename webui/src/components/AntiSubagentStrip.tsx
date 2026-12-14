import { memo, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { AlertTriangle, ChevronDown, Clock, MessageSquarePlus, Square, Users } from 'lucide-react'
import clsx from 'clsx'
import type { AntiSubagentItem } from '@/api/client'

export interface AntiSubagentLiveWaitNotice {
  kind: 'subagent' | 'subagent_blocked'
  title: string
  detail: string
}

export interface AntiSubagentStripProps {
  backgroundWatching: boolean
  hasActiveRun: boolean
  subagentState: 'none' | 'working' | 'standby' | 'blocked' | null | undefined
  subagentCount: number
  items: AntiSubagentItem[]
  liveWait?: AntiSubagentLiveWaitNotice | null
  onGuideBlocked?: (item: AntiSubagentItem) => void
  onStopBackground?: () => void
  stopPending?: boolean
}

const SUBAGENT_QUIET_THRESHOLD_SEC = 180

function extractSilentLabel(detail?: string | null): string | null {
  if (!detail) return null
  const match = detail.match(/已静默\s*([^），,。]+)/)
  return match?.[1]?.trim() ? `已静默 ${match[1].trim()}` : null
}

function extractQuietNoticeLabel(detail?: string | null): string | null {
  if (!detail) return null
  const match = detail.match(/已\s*([^），,。]+?)\s*无新进展/)
  return match?.[1]?.trim() ? `无新进展 ${match[1].trim()}` : null
}

function formatCompactElapsed(sec: number): string {
  const s = Math.max(0, Math.floor(sec))
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m`
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  return m ? `${h}h ${m}m` : `${h}h`
}

function formatSubagentRecency(
  lastActivityAt: number | null | undefined,
  state: string,
  nowMs: number,
): string | null {
  if (typeof lastActivityAt !== 'number' || !Number.isFinite(lastActivityAt) || state === 'standby') {
    return null
  }
  const delta = Math.max(0, Math.floor((nowMs - lastActivityAt * 1000) / 1000))
  if (delta < 15) return '刚刚活跃'
  if (delta < 60) return `${delta}s 前活跃`
  if (delta < 3600) {
    const mins = Math.floor(delta / 60)
    return state === 'working' && delta >= SUBAGENT_QUIET_THRESHOLD_SEC
      ? `${mins} 分钟无新写入`
      : `${mins} 分钟前活跃`
  }
  return `${Math.floor(delta / 3600)} 小时前`
}

const STATE_LABELS: Record<string, string> = {
  blocked: '等待处理',
  working: '运行中',
  standby: '待命',
}

export function orderSubagentTree(items: AntiSubagentItem[]): AntiSubagentItem[] {
  const orderedItems: AntiSubagentItem[] = []
  const byParent = new Map<string, AntiSubagentItem[]>()
  const roots: AntiSubagentItem[] = []
  const itemIds = new Set(items.map(i => i.conversation_id))
  for (const item of items) {
    const pid = item.parent_conversation_id
    if ((item.depth ?? 1) > 1 && pid && pid !== item.conversation_id && itemIds.has(pid)) {
      const list = byParent.get(pid) ?? []
      list.push(item)
      byParent.set(pid, list)
    } else {
      roots.push(item)
    }
  }
  const visited = new Set<string>()
  const appendTree = (node: AntiSubagentItem) => {
    if (visited.has(node.conversation_id)) return
    visited.add(node.conversation_id)
    orderedItems.push(node)
    const children = byParent.get(node.conversation_id)
    if (children) {
      for (const child of children) appendTree(child)
    }
  }
  for (const root of roots) appendTree(root)
  // Fallback: emit any items stuck inside a parent cycle.
  for (const item of items) {
    if (!visited.has(item.conversation_id)) appendTree(item)
  }
  return orderedItems
}

export const AntiSubagentStrip = memo(function AntiSubagentStrip({
  backgroundWatching,
  hasActiveRun,
  subagentState,
  subagentCount,
  items,
  liveWait = null,
  onGuideBlocked,
  onStopBackground,
  stopPending = false,
}: AntiSubagentStripProps) {
  const effectiveState = subagentState === 'blocked' || liveWait?.kind === 'subagent_blocked'
    ? 'blocked'
    : subagentState && subagentState !== 'none'
      ? subagentState
      : (backgroundWatching || liveWait?.kind === 'subagent' ? 'working' : 'none')
  const shouldShow = backgroundWatching
    || effectiveState === 'working'
    || effectiveState === 'blocked'
    || (hasActiveRun && items.length > 0)

  const isBlocked = effectiveState === 'blocked'
  const hasTimestampedItems = items.some(
    it => typeof it.last_activity_at === 'number' && Number.isFinite(it.last_activity_at),
  )
  const [nowMs, setNowMs] = useState(Date.now)
  const [open, setOpen] = useState(false)
  const [confirmStopOpen, setConfirmStopOpen] = useState(false)
  const [dropUp, setDropUp] = useState(false)
  const [alignRight, setAlignRight] = useState(false)

  const popoverId = useId()
  const containerRef = useRef<HTMLDivElement | null>(null)
  const triggerRef = useRef<HTMLButtonElement | null>(null)

  useEffect(() => {
    if (!shouldShow || !hasTimestampedItems) return
    let timer: number | null = null
    const start = () => {
      if (timer !== null) return
      setNowMs(Date.now())
      timer = window.setInterval(() => setNowMs(Date.now()), 10_000)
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
  }, [shouldShow, hasTimestampedItems])

  useEffect(() => {
    if (!shouldShow) {
      setOpen(false)
      setConfirmStopOpen(false)
    }
  }, [shouldShow])

  useEffect(() => {
    if (hasActiveRun || !onStopBackground || !open) {
      setConfirmStopOpen(false)
    }
  }, [hasActiveRun, onStopBackground, open])

  // Position dropdown above/below and left/right to stay inside the transcript viewport.
  useLayoutEffect(() => {
    if (!open || !containerRef.current) return
    const triggerRect = containerRef.current.getBoundingClientRect()
    if (triggerRect.width === 0 && triggerRect.height === 0) {
      setDropUp(false)
      setAlignRight(false)
      return
    }
    const scrollHost = containerRef.current.closest<HTMLElement>('[data-anti-chat-scroll]')
    const bounds = scrollHost
      ? scrollHost.getBoundingClientRect()
      : { top: 0, bottom: window.innerHeight, left: 0, right: window.innerWidth }
    const spaceBelow = bounds.bottom - triggerRect.bottom
    const spaceAbove = triggerRect.top - bounds.top
    setDropUp(spaceBelow < 240 && spaceAbove > spaceBelow)
    const desiredWidth = 360
    const overflowsRight = triggerRect.left + desiredWidth > bounds.right - 12
    const fitsRightAligned = triggerRect.right - desiredWidth >= bounds.left + 12
    setAlignRight(overflowsRight && fitsRightAligned)
  }, [open, items.length, confirmStopOpen])

  // Close on outside pointer down or Escape key.
  useEffect(() => {
    if (!open) return
    const onPointerDown = (event: MouseEvent | PointerEvent) => {
      const target = event.target as Node | null
      if (target && containerRef.current && !containerRef.current.contains(target)) {
        setOpen(false)
      }
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        setOpen(false)
        triggerRef.current?.focus()
      }
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [open])

  if (!shouldShow) return null

  const canStopBackground = !hasActiveRun && Boolean(onStopBackground)
  const displayCount = Math.max(subagentCount, items.length)
  const grandchildCount = items.filter(it => (it.depth ?? 1) > 1).length
  const headline = isBlocked
    ? `${backgroundWatching && !hasActiveRun ? '后台子代理疑似阻塞' : '子代理等待处理'}${displayCount > 0 ? ` (${displayCount})` : ''}`
    : backgroundWatching && !hasActiveRun
      ? `后台子代理运行中${displayCount > 0 ? ` (${displayCount})` : ''}`
      : `子代理并行运行中${displayCount > 0 ? ` (${displayCount})` : ''}`

  const helperHint = isBlocked
    ? '疑似等待权限或输入，可引导处理'
    : backgroundWatching && !hasActiveRun
      ? '完成后将自动汇总回复；你也可以直接发送新消息'
      : '停止本轮将同时中止运行中的子代理'

  const orderedItems = orderSubagentTree(items)
  const silentLabel = isBlocked ? extractSilentLabel(liveWait?.detail) : null
  const workingItems = orderedItems.filter(it => it.state === 'working')
  const allWorkingQuietSec =
    workingItems.length > 0
    && workingItems.every(it => typeof it.last_activity_at === 'number' && Number.isFinite(it.last_activity_at))
      ? Math.max(0, Math.floor((nowMs - Math.max(...workingItems.map(it => it.last_activity_at!)) * 1000) / 1000))
      : null
  const liveQuietLabel = liveWait?.kind === 'subagent' ? extractQuietNoticeLabel(liveWait.detail) : null
  let workingStatusLabel = '运行中'
  let isWorkingQuiet = false
  if (!isBlocked) {
    if (allWorkingQuietSec !== null && allWorkingQuietSec >= SUBAGENT_QUIET_THRESHOLD_SEC) {
      workingStatusLabel = `无新进展 ${formatCompactElapsed(allWorkingQuietSec)}`
      isWorkingQuiet = true
    } else if (liveQuietLabel) {
      workingStatusLabel = liveQuietLabel
      isWorkingQuiet = true
    } else if (workingItems.length === 1) {
      const act = (workingItems[0].latest_activity ?? '').trim()
      if (act && act !== '执行中' && act !== '已汇报待命' && act.length <= 12) {
        workingStatusLabel = act
      }
    }
  }
  const pillTitle = isBlocked
    ? (liveWait?.detail || headline)
    : orderedItems.length > 0
      ? `${headline} · ${workingStatusLabel}`
      : (liveWait?.detail || headline)

  return (
    <div
      ref={containerRef}
      data-anti-bg-watch-bar={effectiveState}
      data-anti-subagent-strip={effectiveState}
      className="relative inline-flex shrink-0 items-center"
    >
      <button
        ref={triggerRef}
        type="button"
        data-anti-subagent-pill
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={open ? popoverId : undefined}
        onClick={() => setOpen(prev => !prev)}
        title={pillTitle}
        className={clsx(
          'inline-flex h-[22px] items-center gap-1.5 rounded-full border px-2 text-[11px] font-medium leading-none transition-colors',
          isBlocked
            ? 'border-status-warning-line bg-status-warning-soft/85 text-status-warning hover:bg-status-warning-soft'
            : open
              ? 'border-accent/60 bg-accent-soft/65 text-accent'
              : 'border-accent/35 bg-bg-soft/85 text-ink hover:border-accent/60 hover:bg-accent-soft/45',
        )}
      >
        <span
          aria-hidden="true"
          className={clsx(
            'h-1.5 w-1.5 shrink-0 animate-pulse rounded-full',
            isBlocked ? 'bg-status-warning' : 'bg-accent',
          )}
        />
        {isBlocked
          ? <AlertTriangle size={11} className="shrink-0 text-status-warning" aria-hidden="true" />
          : hasActiveRun
            ? <Users size={11} className="shrink-0 text-accent" aria-hidden="true" />
            : <Clock size={11} className="shrink-0 text-accent" aria-hidden="true" />}
        <span className="shrink-0 whitespace-nowrap">
          子代理{displayCount > 0 ? ` ${displayCount}` : ''}
          {isBlocked ? ' · 阻塞' : ''}
        </span>
        {isBlocked && silentLabel && (
          <span
            data-anti-subagent-silent-badge
            className="shrink-0 whitespace-nowrap text-[10px] font-normal tabular-nums text-status-warning/90"
          >
            · {silentLabel}
          </span>
        )}
        {!isBlocked && workingStatusLabel && (
          <span
            data-anti-subagent-status-badge={isWorkingQuiet ? 'quiet' : 'active'}
            className={clsx(
              'shrink-0 whitespace-nowrap text-[10px] font-normal tabular-nums',
              isWorkingQuiet ? 'text-ink-muted' : 'text-accent/90',
            )}
          >
            · {workingStatusLabel}
          </span>
        )}
        {grandchildCount > 0 && (
          <span
            data-anti-grandchild-summary
            className="shrink-0 rounded-full border border-accent/30 bg-accent-soft/65 px-1.5 py-0.5 text-[10px] font-medium leading-none text-accent"
          >
            含 {grandchildCount} 个孙代理
          </span>
        )}
        <ChevronDown
          size={11}
          aria-hidden="true"
          className={clsx('shrink-0 opacity-75 transition-transform', open && 'rotate-180')}
        />
      </button>

      {open && (
        <div
          id={popoverId}
          data-anti-subagent-popover
          role="dialog"
          aria-label={headline}
          className={clsx(
            'absolute z-30 w-[360px] max-w-[min(420px,calc(100vw-5rem))] select-text overflow-hidden rounded-xl border bg-bg-card text-xs font-normal text-ink shadow-[0_10px_28px_rgba(32,24,16,0.18)]',
            dropUp ? 'bottom-full mb-1.5' : 'top-full mt-1.5',
            alignRight ? 'right-0' : 'left-0',
            isBlocked ? 'border-status-warning-line' : 'border-accent/35',
          )}
        >
          <div
            className={clsx(
              'flex items-center justify-between gap-2 px-3 py-2',
              isBlocked ? 'bg-status-warning-soft/65 text-status-warning' : 'bg-bg-soft/55 text-ink',
            )}
          >
            <div className="flex min-w-0 items-center gap-1.5">
              <span
                aria-hidden="true"
                className={clsx(
                  'h-2 w-2 shrink-0 animate-pulse rounded-full',
                  isBlocked ? 'bg-status-warning' : 'bg-accent',
                )}
              />
              <span className="truncate font-medium">{headline}</span>
            </div>
            {canStopBackground && !confirmStopOpen && (
              <button
                type="button"
                data-anti-stop-bg-subagents
                disabled={stopPending}
                onClick={() => setConfirmStopOpen(true)}
                className="inline-flex shrink-0 items-center gap-1 rounded-md border border-status-danger-line/70 bg-status-danger-soft/55 px-2 py-0.5 text-[11px] font-medium text-status-danger transition-colors hover:bg-status-danger-soft disabled:opacity-50"
                title="停止后台子代理并重置会话进程（保留上下文）"
              >
                <Square size={9} className="fill-current" aria-hidden="true" />
                <span>{stopPending ? '停止中…' : '停止后台'}</span>
              </button>
            )}
          </div>

          {canStopBackground && confirmStopOpen && (
            <div
              data-anti-stop-bg-confirm
              role="alert"
              className="flex flex-col gap-2 border-t border-status-warning-line/60 bg-status-warning-soft/55 px-3 py-2 text-[11px] text-ink"
            >
              <span className="leading-4 text-status-warning">
                停止后台子代理将重置当前 ACP 进程并清空待审批项（保留会话上下文），确认停止？
              </span>
              <div className="flex items-center justify-end gap-1.5">
                <button
                  type="button"
                  className="ga-btn-sm"
                  disabled={stopPending}
                  onClick={() => setConfirmStopOpen(false)}
                >
                  继续等待
                </button>
                <button
                  type="button"
                  data-anti-stop-bg-confirm-btn
                  disabled={stopPending}
                  className="ga-btn-sm-danger"
                  onClick={() => {
                    setConfirmStopOpen(false)
                    setOpen(false)
                    onStopBackground?.()
                  }}
                >
                  {stopPending ? '停止中…' : '确认停止'}
                </button>
              </div>
            </div>
          )}

          {liveWait?.detail && (liveWait.kind === 'subagent_blocked' || orderedItems.length === 0) && (
            <div
              data-anti-subagent-live-notice={liveWait.kind}
              role={liveWait.kind === 'subagent_blocked' ? 'alert' : 'status'}
              className={clsx(
                'border-t px-3 py-2 text-[11px] leading-4',
                liveWait.kind === 'subagent_blocked'
                  ? 'border-status-warning-line/50 bg-status-warning-soft/45 text-status-warning'
                  : 'border-line/50 bg-accent-soft/20 text-ink-muted',
              )}
            >
              {liveWait.detail}
            </div>
          )}

          {orderedItems.length > 0 ? (
            <div
              data-anti-subagent-details
              className={clsx(
                'max-h-60 overflow-y-auto divide-y border-t px-3 py-1',
                isBlocked ? 'divide-status-warning-line/35 border-status-warning-line/45' : 'divide-line/45 border-line/60',
              )}
            >
              {orderedItems.map((item) => {
                const label = item.role || item.type_name || item.conversation_id.slice(0, 8)
                const itemBlocked = item.state === 'blocked'
                const itemWorking = item.state === 'working'
                const depth = item.depth ?? 1
                const isGrandchild = depth > 1
                const statusText = item.blocked_reason || item.latest_activity || null
                const recency = formatSubagentRecency(item.last_activity_at, item.state, nowMs)
                return (
                  <div
                    key={item.conversation_id}
                    data-anti-subagent-item={item.conversation_id}
                    data-subagent-depth={depth}
                    className={clsx('py-1.5 text-[11px]', isGrandchild && 'pl-3.5')}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex min-w-0 flex-1 items-center gap-1.5">
                        {isGrandchild && (
                          <span
                            data-anti-grandchild-badge
                            className="shrink-0 rounded border border-accent/30 bg-accent-soft/50 px-1 py-0.5 text-[10px] font-medium leading-none text-accent"
                          >
                            ↳ 孙代理{depth > 2 ? ` L${depth}` : ''}
                          </span>
                        )}
                        <span
                          className={clsx(
                            'shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-semibold leading-none',
                            itemBlocked
                              ? 'bg-status-warning-soft text-status-warning ring-1 ring-status-warning-line/60'
                              : itemWorking
                                ? 'bg-accent-soft/80 text-accent'
                                : 'bg-bg-soft text-ink-muted',
                          )}
                        >
                          {STATE_LABELS[item.state] ?? item.state}
                        </span>
                        <span className="min-w-0 truncate font-medium text-ink" title={label}>
                          {label}
                        </span>
                        {item.type_name && item.type_name !== label && (
                          <span className="shrink-0 text-[10px] text-ink-muted">({item.type_name})</span>
                        )}
                      </div>
                      {(recency || (itemBlocked && onGuideBlocked)) && (
                        <div className="flex shrink-0 items-center gap-1.5">
                          {recency && (
                            <span
                              data-anti-subagent-recency
                              className="shrink-0 whitespace-nowrap text-[10px] tabular-nums text-ink-faint"
                            >
                              {recency}
                            </span>
                          )}
                          {itemBlocked && onGuideBlocked && (
                            <button
                              type="button"
                              className="ga-btn-sm inline-flex shrink-0 items-center gap-1"
                              onClick={() => {
                                setOpen(false)
                                onGuideBlocked(item)
                              }}
                            >
                              <MessageSquarePlus size={11} aria-hidden="true" />
                              <span>引导处理</span>
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                    {statusText && (
                      <p
                        data-anti-subagent-activity
                        className={clsx(
                          'mt-1 truncate text-[11px] leading-4',
                          itemBlocked ? 'text-status-warning' : 'text-ink-muted',
                        )}
                        title={statusText}
                      >
                        {statusText}
                      </p>
                    )}
                  </div>
                )
              })}
            </div>
          ) : !liveWait?.detail ? (
            <div className="border-t border-line/50 px-3 py-2 text-[11px] text-ink-muted">
              {helperHint}
            </div>
          ) : null}

          {orderedItems.length > 0 && (
            <div className="border-t border-line/45 bg-bg-soft/35 px-3 py-1.5 text-[10px] text-ink-faint">
              {helperHint}
            </div>
          )}
        </div>
      )}
    </div>
  )
})
