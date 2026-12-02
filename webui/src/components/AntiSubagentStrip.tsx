import { memo, useEffect, useRef, useState } from 'react'
import { AlertTriangle, ChevronDown, ChevronUp, Clock, MessageSquarePlus, Minimize2, Square, Users } from 'lucide-react'
import clsx from 'clsx'
import type { AntiSubagentItem } from '@/api/client'

export interface AntiSubagentStripProps {
  backgroundWatching: boolean
  hasActiveRun: boolean
  subagentState: 'none' | 'working' | 'standby' | 'blocked' | null | undefined
  subagentCount: number
  items: AntiSubagentItem[]
  embedded?: boolean
  onMinimize?: () => void
  onGuideBlocked?: (item: AntiSubagentItem) => void
  onStopBackground?: () => void
  stopPending?: boolean
  initialConfirmStop?: boolean
  onConfirmStopHandled?: () => void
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
  embedded = false,
  onMinimize,
  onGuideBlocked,
  onStopBackground,
  stopPending = false,
  initialConfirmStop = false,
  onConfirmStopHandled,
}: AntiSubagentStripProps) {
  const effectiveState = subagentState && subagentState !== 'none'
    ? subagentState
    : (backgroundWatching ? 'working' : 'none')
  const shouldShow = backgroundWatching
    || effectiveState === 'working'
    || effectiveState === 'blocked'
    || (hasActiveRun && items.length > 0)

  const isBlocked = effectiveState === 'blocked'
  const [expanded, setExpanded] = useState(isBlocked)
  const [confirmStopOpen, setConfirmStopOpen] = useState(initialConfirmStop)
  const userToggledRef = useRef(false)

  useEffect(() => {
    if (isBlocked) {
      setExpanded(true)
    } else if (!userToggledRef.current) {
      setExpanded(false)
    }
  }, [isBlocked])

  useEffect(() => {
    if (initialConfirmStop) {
      setConfirmStopOpen(true)
      onConfirmStopHandled?.()
    }
  }, [initialConfirmStop, onConfirmStopHandled])

  useEffect(() => {
    if (hasActiveRun || !onStopBackground) {
      setConfirmStopOpen(false)
    }
  }, [hasActiveRun, onStopBackground])

  if (!shouldShow) return null

  const canStopBackground = !hasActiveRun && Boolean(onStopBackground)

  const displayCount = Math.max(subagentCount, items.length)
  const grandchildCount = items.filter(it => (it.depth ?? 1) > 1).length
  const headline = isBlocked
    ? `${backgroundWatching && !hasActiveRun ? '后台子代理疑似阻塞' : '子代理等待处理'}${displayCount > 0 ? ` (${displayCount})` : ''}`
    : backgroundWatching && !hasActiveRun
      ? `后台子代理运行中${displayCount > 0 ? ` (${displayCount})` : ''}`
      : `子代理并行运行中${displayCount > 0 ? ` (${displayCount})` : ''}`

  const inlineSummary = items
    .slice(0, 2)
    .map((it) => {
      const name = it.role || it.type_name || it.conversation_id.slice(0, 8)
      const activity = it.blocked_reason || it.latest_activity || STATE_LABELS[it.state] || it.state
      const prefix = (it.depth ?? 1) > 1 ? '孙:' : ''
      return `${prefix}${name}·${activity}`
    })
    .join(' / ')

  const subtitle = inlineSummary
    ? `· ${inlineSummary}`
    : isBlocked
      ? '· 疑似等待权限或输入，可展开查看或引导处理'
      : backgroundWatching && !hasActiveRun
        ? '· 完成后将自动汇总回复；你也可以直接发送新消息'
        : '· 停止本轮将同时中止运行中的子代理'

  const orderedItems = orderSubagentTree(items)
  const showDetails = (onMinimize ? true : expanded) && orderedItems.length > 0

  return (
    <div
      data-anti-bg-watch-bar={effectiveState}
      data-anti-subagent-strip={effectiveState}
      role={isBlocked ? 'alert' : 'status'}
      className={clsx(
        'flex w-full flex-col rounded-xl border text-xs',
        !embedded && 'mx-auto mb-1.5 max-w-4xl',
        isBlocked
          ? 'border-status-warning-line bg-status-warning-soft/75 text-status-warning'
          : 'border-accent/30 bg-bg-card text-ink',
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5">
        <span className="inline-flex min-w-0 flex-1 items-center gap-2">
          <span
            aria-hidden="true"
            className={clsx(
              'h-2 w-2 shrink-0 animate-pulse rounded-full',
              isBlocked ? 'bg-status-warning' : 'bg-accent',
            )}
          />
          {isBlocked
            ? <AlertTriangle size={13} className="shrink-0 text-status-warning" aria-hidden="true" />
            : hasActiveRun
              ? <Users size={13} className="shrink-0 text-accent" aria-hidden="true" />
              : <Clock size={13} className="shrink-0 text-accent" aria-hidden="true" />}
          <span className="shrink-0 font-medium">{headline}</span>
          {grandchildCount > 0 && (
            <span
              data-anti-grandchild-summary
              className="shrink-0 rounded-full border border-accent/30 bg-accent-soft/65 px-1.5 py-0.5 text-[10px] font-medium leading-none text-accent"
            >
              含 {grandchildCount} 个孙代理
            </span>
          )}
          <span className="min-w-0 truncate text-ink-muted" title={subtitle}>
            {subtitle}
          </span>
        </span>
        <div className="flex shrink-0 items-center gap-1">
          {canStopBackground && !confirmStopOpen && (
            <button
              type="button"
              data-anti-stop-bg-subagents
              disabled={stopPending}
              onClick={() => setConfirmStopOpen(true)}
              className="inline-flex shrink-0 items-center gap-1 rounded-md border border-status-danger-line/70 bg-status-danger-soft/55 px-2 py-0.5 text-[11px] font-medium text-status-danger transition-colors hover:bg-status-danger-soft disabled:opacity-50"
              title="停止后台子代理并重置会话进程（保留上下文）"
            >
              <Square size={10} className="fill-current" aria-hidden="true" />
              <span>{stopPending ? '停止中…' : '停止后台'}</span>
            </button>
          )}
          {!onMinimize && items.length > 0 && (
            <button
              type="button"
              className="ga-btn-link inline-flex shrink-0 items-center gap-1 px-1.5 py-0.5 text-[11px] text-ink-muted hover:text-ink"
              aria-expanded={expanded}
              onClick={() => {
                userToggledRef.current = true
                setExpanded(prev => !prev)
              }}
            >
              <span>{expanded ? '收起详情' : '展开详情'}</span>
              {expanded
                ? <ChevronUp size={12} aria-hidden="true" />
                : <ChevronDown size={12} aria-hidden="true" />}
            </button>
          )}
          {onMinimize && (
            <button
              type="button"
              data-anti-dock-minimize="subagents"
              className="ga-btn-icon h-6 w-6 rounded-md text-ink-muted hover:text-ink"
              title="最小化子代理面板"
              aria-label="最小化子代理面板"
              onClick={onMinimize}
            >
              <Minimize2 size={12} aria-hidden="true" />
            </button>
          )}
        </div>
      </div>

      {canStopBackground && confirmStopOpen && (
        <div
          data-anti-stop-bg-confirm
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 border-t border-status-warning-line/60 bg-status-warning-soft/55 px-3 py-1.5 text-[11px] text-ink"
        >
          <span className="min-w-0 flex-1 text-status-warning">
            停止后台子代理将重置当前 ACP 进程并清空待审批项（保留会话上下文），确认停止？
          </span>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              data-anti-stop-bg-confirm-btn
              disabled={stopPending}
              className="ga-btn-sm-danger"
              onClick={() => {
                setConfirmStopOpen(false)
                onStopBackground?.()
              }}
            >
              {stopPending ? '停止中…' : '确认停止'}
            </button>
            <button
              type="button"
              className="ga-btn-sm"
              disabled={stopPending}
              onClick={() => setConfirmStopOpen(false)}
            >
              继续等待
            </button>
          </div>
        </div>
      )}

      {showDetails && (
        <div
          data-anti-subagent-details
          className={clsx(
            'max-h-48 overflow-y-auto divide-y border-t px-3 py-1.5',
            isBlocked ? 'divide-status-warning-line/40 border-status-warning-line/50' : 'divide-line/45 border-accent/20',
          )}
        >
          {orderedItems.map((item) => {
            const label = item.role || item.type_name || item.conversation_id.slice(0, 8)
            const itemBlocked = item.state === 'blocked'
            const itemWorking = item.state === 'working'
            const depth = item.depth ?? 1
            const isGrandchild = depth > 1
            const statusText = item.blocked_reason || item.latest_activity || null
            return (
              <div
                key={item.conversation_id}
                data-anti-subagent-item={item.conversation_id}
                data-subagent-depth={depth}
                className={clsx(
                  'flex flex-wrap items-center justify-between gap-2 py-1 text-[11px]',
                  isGrandchild && 'pl-4',
                )}
              >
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
                  <span className="shrink-0 font-medium text-ink">{label}</span>
                  {item.type_name && item.type_name !== label && (
                    <span className="shrink-0 text-[10px] text-ink-muted">({item.type_name})</span>
                  )}
                  {statusText && (
                    <span
                      data-anti-subagent-activity
                      className={clsx(
                        'min-w-0 truncate',
                        itemBlocked ? 'text-status-warning' : 'text-ink-muted',
                      )}
                      title={statusText}
                    >
                      · {statusText}
                    </span>
                  )}
                </div>
                {itemBlocked && onGuideBlocked && (
                  <button
                    type="button"
                    className="ga-btn-sm inline-flex shrink-0 items-center gap-1"
                    onClick={() => onGuideBlocked(item)}
                  >
                    <MessageSquarePlus size={11} aria-hidden="true" />
                    <span>引导处理</span>
                  </button>
                )}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
})
