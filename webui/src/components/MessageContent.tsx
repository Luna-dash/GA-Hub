// MessageContent — the single place that decides how message *text* becomes
// visible nodes. Pages keep their own bubble/card chrome, alignment, labels
// and virtualization; they choose only a content format:
//   text     → literal pre-wrapped text (user prompts everywhere)
//   markdown → MarkdownView with an explicit mode + cache policy
//   pre      → literal <pre> (GoalHive's intentionally raw output)
import { memo, useMemo } from 'react'
import clsx from 'clsx'
import { MarkdownView, type MarkdownMode } from './MarkdownView'
import { useSmoothStreamText } from '@/utils/useSmoothStreamText'

export type MessageContentFormat = 'text' | 'markdown' | 'pre'

const UNSAFE_SPLIT_LINE_RE = /^\s*(?:[-*+]\s|\d+[.)]\s|>|\||\[[^\]]+\]:)/
const STREAM_SPLIT_MIN_CHARS = 600

/**
 * Split long streaming Markdown into immutable completed top-level blocks plus the live tail.
 * Completed blocks hit MarkdownView's React.memo + LRU render cache in O(1), so only the
 * actively streaming tail paragraph is re-parsed on each SSE chunk.
 */
export function splitStreamingMarkdownBlocks(source: string): string[] {
  if (source.length < STREAM_SPLIT_MIN_CHARS || !source.includes('\n\n')) {
    return [source]
  }
  const lines = source.split('\n')
  const blocks: string[] = []
  let blockStart = 0
  let fenceChar: '`' | '~' | null = null
  let fenceLen = 0
  let inMathBlock = false

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i]
    const trimmed = line.trim()

    if (fenceChar) {
      if (trimmed.startsWith(fenceChar.repeat(fenceLen)) && trimmed.replace(new RegExp(`^\\${fenceChar}+`), '').trim() === '') {
        fenceChar = null
        fenceLen = 0
      }
      continue
    }

    const fenceMatch = /^(`{3,}|~{3,})/.exec(trimmed)
    if (fenceMatch) {
      fenceChar = fenceMatch[1][0] as '`' | '~'
      fenceLen = fenceMatch[1].length
      continue
    }

    if (trimmed === '$$') {
      inMathBlock = !inMathBlock
      continue
    }

    if (inMathBlock) continue

    // Safe split point: blank line separating two top-level non-list/table/blockquote paragraphs.
    if (trimmed === '' && i > blockStart && i + 1 < lines.length) {
      const prevLine = lines[i - 1]
      const nextLine = lines[i + 1]
      if (
        prevLine.trim() !== ''
        && nextLine.trim() !== ''
        && !UNSAFE_SPLIT_LINE_RE.test(prevLine)
        && !UNSAFE_SPLIT_LINE_RE.test(nextLine)
      ) {
        blocks.push(lines.slice(blockStart, i).join('\n'))
        blockStart = i + 1
      }
    }
  }

  if (blocks.length === 0) return [source]
  blocks.push(lines.slice(blockStart).join('\n'))
  return blocks
}

export const MessageContent = memo(function MessageContent({
  content,
  format,
  markdownMode = 'auto',
  cache = true,
  className,
}: {
  content: string
  format: MessageContentFormat
  markdownMode?: MarkdownMode
  /** Streaming content changes every chunk and must not enter the LRU. */
  cache?: boolean
  className?: string
}) {
  const isStreamingMarkdown = format === 'markdown' && !cache
  const visibleContent = useSmoothStreamText(content || '', isStreamingMarkdown)
  const streamingBlocks = useMemo(
    () => (isStreamingMarkdown && visibleContent.length >= STREAM_SPLIT_MIN_CHARS
      ? splitStreamingMarkdownBlocks(visibleContent)
      : null),
    [isStreamingMarkdown, visibleContent],
  )

  if (format === 'markdown') {
    if (streamingBlocks && streamingBlocks.length > 1) {
      const lastIdx = streamingBlocks.length - 1
      return (
        <div className={clsx('space-y-2', className)}>
          {streamingBlocks.map((block, idx) => (
            <MarkdownView key={idx} mode={markdownMode} cache={idx < lastIdx}>
              {block}
            </MarkdownView>
          ))}
        </div>
      )
    }
    return (
      <div className={clsx(isStreamingMarkdown && 'space-y-2', className)}>
        <MarkdownView mode={markdownMode} cache={cache}>{visibleContent}</MarkdownView>
      </div>
    )
  }
  // Unlike break-word, anywhere also reduces min-content width in flex layouts.
  const literalClassName = clsx('min-w-0 max-w-full whitespace-pre-wrap [overflow-wrap:anywhere]', className)
  if (format === 'pre') {
    return <pre className={literalClassName}>{content || ''}</pre>
  }
  return <div className={literalClassName}>{content || ''}</div>
})
