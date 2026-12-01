import { useEffect, useState } from 'react'
import { AlertTriangle, ChevronDown, ChevronUp, Clock, MessageSquarePlus, Users } from 'lucide-react'
import clsx from 'clsx'
import type { AntiSubagentItem } from '@/api/client'

export interface AntiSubagentStripProps {
  backgroundWatching: boolean
  hasActiveRun: boolean
  subagentState: 'none' | 'working' | 'standby' | 'blocked' | null | undefined
  subagentCount: number
  items: AntiSubagentItem[]
  onGuideBlocked?: (item: AntiSubagentItem) => void
}

const STATE_LABELS: Record<string, string> = {
  blocked: '等待处理',
  working: '运行中',
  standby: '待命',
}

export function AntiSubagentStrip({
  backgroundWatching,
  hasActiveRun,
  subagentState,
  subagentCount,
  items,
  onGuideBlocked,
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

  useEffect(() => {
    if (isBlocked) setExpanded(true)
  }, [isBlocked])

  if (!shouldShow) return null

  const displayCount = Math.max(subagentCount, items.length)
  const headline = isBlocked
    ? `${backgroundWatching && !hasActiveRun ? '后台子代理疑似阻塞' : '子代理等待处理'}${displayCount > 0 ? ` (${displayCount})` : ''}`
    : backgroundWatching && !hasActiveRun
      ? `后台子代理运行中${displayCount > 0 ? ` (${displayCount})` : ''}`
      : `子代理并行运行中${displayCount > 0 ? ` (${displayCount})` : ''}`

  const subtitle = isBlocked
    ? '· 疑似等待权限或输入，可展开查看或引导处理'
    : backgroundWatching && !hasActiveRun
      ? '· 完成后将自动汇总回复；你也可以直接发送新消息'
      : '· 停止本轮将同时中止运行中的子代理'

  return (
    <div
      data-anti-bg-watch-bar={effectiveState}
      data-anti-subagent-strip={effectiveState}
      role={isBlocked ? 'alert' : 'status'}
      className={clsx(
        'mx-auto mb-1.5 flex w-full max-w-4xl flex-col rounded-lg border text-xs',
        isBlocked
          ? 'border-status-warning-line bg-status-warning-soft/75 text-status-warning'
          : 'border-accent/30 bg-accent-soft/20 text-ink',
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
          <span className="min-w-0 truncate text-ink-muted" title={subtitle}>
            {subtitle}
          </span>
        </span>
        {items.length > 0 && (
          <button
            type="button"
            className="ga-btn-link inline-flex shrink-0 items-center gap-1 px-1.5 py-0.5 text-[11px] text-ink-muted hover:text-ink"
            aria-expanded={expanded}
            onClick={() => setExpanded(prev => !prev)}
          >
            <span>{expanded ? '收起详情' : '展开详情'}</span>
            {expanded
              ? <ChevronUp size={12} aria-hidden="true" />
              : <ChevronDown size={12} aria-hidden="true" />}
          </button>
        )}
      </div>

      {expanded && items.length > 0 && (
        <div
          data-anti-subagent-details
          className={clsx(
            'divide-y border-t px-3 py-1.5',
            isBlocked ? 'divide-status-warning-line/40 border-status-warning-line/50' : 'divide-line/45 border-accent/20',
          )}
        >
          {items.map((item) => {
            const label = item.role || item.type_name || item.conversation_id.slice(0, 8)
            const itemBlocked = item.state === 'blocked'
            const itemWorking = item.state === 'working'
            return (
              <div
                key={item.conversation_id}
                data-anti-subagent-item={item.conversation_id}
                className="flex flex-wrap items-center justify-between gap-2 py-1 text-[11px]"
              >
                <div className="flex min-w-0 flex-1 items-center gap-2">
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
                  {item.blocked_reason && (
                    <span className="min-w-0 truncate text-status-warning" title={item.blocked_reason}>
                      {item.blocked_reason}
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
}
