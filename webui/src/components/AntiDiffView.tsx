import clsx from 'clsx'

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
  const lines = diff.replace(/\r\n/g, '\n').split('\n')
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
    </pre>
  )
}
