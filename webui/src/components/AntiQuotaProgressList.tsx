import { useEffect, useState } from 'react'
import clsx from 'clsx'
import {
  describeQuotaReset,
  filterDisplayQuotaRows,
  formatQuotaModelName,
  formatQuotaPct,
  parseQuotaResetMs,
  quotaLimitDisplayLabel,
  quotaWindowShortLabel,
} from '@/utils/antiUsage'

export interface QuotaProgressRowData {
  model: string
  limit: string
  remaining_pct: number
  resets_at?: string | null
}

const quotaResetFormat = new Intl.DateTimeFormat('zh-CN', {
  month: 'numeric',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
})

const COUNTDOWN_TICK_MS = 30_000

export function formatQuotaTime(raw?: string | null): string | null {
  const ms = parseQuotaResetMs(raw)
  if (ms === null) return null
  return quotaResetFormat.format(ms)
}

export function quotaTone(pct: number): string {
  if (pct >= 50) return 'text-quota-blue-text'
  if (pct >= 20) return 'text-status-warning-hot'
  return 'text-status-danger'
}

export function quotaBarTone(pct: number): string {
  if (pct >= 50) return 'bg-gradient-to-r from-quota-blue/85 to-quota-blue-soft'
  if (pct >= 20) return 'bg-gradient-to-r from-status-warning-hot/80 to-status-warning-hot'
  return 'bg-gradient-to-r from-status-danger/85 to-status-danger'
}

export function AntiQuotaProgressList({
  rows,
  ariaPrefix,
  className,
}: {
  rows: ReadonlyArray<QuotaProgressRowData>
  ariaPrefix?: string
  className?: string
}) {
  const visibleRows = filterDisplayQuotaRows(rows)
  const [nowMs, setNowMs] = useState(Date.now)
  const hasFutureReset = visibleRows.some(row => {
    const info = describeQuotaReset(row.resets_at, nowMs)
    return Boolean(info && !info.expired)
  })
  useEffect(() => {
    setNowMs(Date.now())
  }, [rows])
  useEffect(() => {
    if (!hasFutureReset) return
    const timer = window.setInterval(() => setNowMs(Date.now()), COUNTDOWN_TICK_MS)
    return () => window.clearInterval(timer)
  }, [hasFutureReset])
  if (!visibleRows.length) return null
  return (
    <ul className={clsx('space-y-2.5', className)} data-anti-quota-bars>
      {visibleRows.map((row) => {
        const pct = Math.max(0, Math.min(100, row.remaining_pct))
        const displayModel = formatQuotaModelName(row.model)
        const winTag = quotaWindowShortLabel(row.limit) ?? quotaLimitDisplayLabel(row.limit)
        const resetLabel = formatQuotaTime(row.resets_at)
        const resetInfo = describeQuotaReset(row.resets_at, nowMs)
        const ariaLabel = ariaPrefix
          ? `${ariaPrefix} ${displayModel} ${winTag} 额度`
          : `${displayModel} ${winTag} 额度`
        return (
          <li key={`${row.model}-${row.limit}`} className="space-y-1.5">
            <div className="flex items-center justify-between gap-2 text-[11px]">
              <div className="flex min-w-0 items-center gap-1.5">
                <span className="truncate font-medium text-ink" title={displayModel}>
                  {displayModel}
                </span>
                <span className="shrink-0 rounded-full bg-bg-soft/80 px-1.5 py-0.5 text-[10px] leading-none text-ink-faint">
                  {winTag}
                </span>
              </div>
              <div className="flex shrink-0 items-center gap-2 tabular-nums">
                {resetLabel && resetInfo ? (
                  resetInfo.expired ? (
                    <time
                      dateTime={row.resets_at ?? undefined}
                      title={`${resetLabel} 已到重置时间，请刷新检测`}
                      className="whitespace-nowrap text-[10px] text-status-warning"
                    >
                      已过重置 · 待刷新
                    </time>
                  ) : (
                    <time
                      dateTime={row.resets_at ?? undefined}
                      title={`${resetLabel} 重置`}
                      className="whitespace-nowrap text-[10px] text-ink-faint"
                    >
                      {resetInfo.countdownText}后重置 · {resetLabel}
                    </time>
                  )
                ) : (
                  <span className="whitespace-nowrap text-[10px] text-ink-faint">满额未消耗</span>
                )}
                <span className={clsx('w-10 text-right font-medium', quotaTone(pct))}>
                  {formatQuotaPct(pct)}
                </span>
              </div>
            </div>
            <div
              role="progressbar"
              aria-label={ariaLabel}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={pct}
              className="h-1 w-full overflow-hidden rounded-full bg-line/35"
            >
              <div
                className={clsx('h-full rounded-full transition-[width] duration-300 ease-out', quotaBarTone(pct))}
                style={{ width: `${pct}%` }}
              />
            </div>
          </li>
        )
      })}
    </ul>
  )
}
