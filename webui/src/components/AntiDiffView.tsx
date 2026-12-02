import { useMemo, useState } from 'react'
import clsx from 'clsx'

const INITIAL_DIFF_LINES = 300

export interface AntiDiffViewProps {
  diff: string
  className?: string
  maxHeightClass?: string
}

export function AntiDiffView({
  diff,
  className,
  maxHeightClass = 'max-h-60',
}: AntiDiffViewProps) {
  const [expanded, setExpanded] = useState(false)
  const allLines = useMemo(() => diff.replace(/\r\n/g, '\n').split('\n'), [diff])
  const truncated = !expanded && allLines.length > INITIAL_DIFF_LINES
  const lines = truncated ? allLines.slice(0, INITIAL_DIFF_LINES) : allLines
  return (
    <pre
      data-anti-diff-view
      className={clsx(
        'overflow-auto rounded-lg border border-line/65 bg-bg-soft/85 p-2 font-mono text-[11px] leading-relaxed whitespace-pre-wrap break-all',
        maxHeightClass,
        className,
      )}
    >
      {lines.map((line, idx) => {
        const isMeta = line.startsWith('--- ') || line.startsWith('+++ ') || line.startsWith('diff --git ')
        const isHunk = line.startsWith('@@')
        const isAdd = !isMeta && line.startsWith('+')
        const isDel = !isMeta && line.startsWith('-')
        return (
          <div
            key={idx}
            className={clsx(
              'px-1 -mx-1 rounded-[2px]',
              isHunk && 'bg-accent-soft/45 text-accent font-medium',
              isMeta && 'text-ink-faint',
              isAdd && 'bg-status-success-soft/55 text-status-success',
              isDel && 'bg-status-danger-soft/55 text-status-danger',
              !isHunk && !isMeta && !isAdd && !isDel && 'text-ink-muted',
            )}
          >
            {line || ' '}
          </div>
        )
      })}
      {truncated && (
        <div className="mt-1.5 border-t border-line/50 pt-1.5 font-sans">
          <button
            type="button"
            onClick={() => setExpanded(true)}
            className="ga-btn-link text-[11px] text-accent"
          >
            展开剩余 {allLines.length - INITIAL_DIFF_LINES} 行差异（共 {allLines.length} 行）
          </button>
        </div>
      )}
    </pre>
  )
}
