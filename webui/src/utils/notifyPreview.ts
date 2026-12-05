// Plain-text preview extractors for desktop notifications.
// Turns Markdown / assistant transcript bodies or raw errors into a clean
// first-line preview suitable for a compact 2-line desktop notification card.

const PROTOCOL_LINE_RE = /^(?:\[(?:Info|Warn|Error|Status|Stdout|Stderr|系统)\]|LLM Running \(Turn \d+\))/i
const TABLE_SEP_RE = /^\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?$/
const HR_RE = /^[-*_]{3,}$/
const STACK_FRAME_RE = /^(?:Traceback \(most recent call last\):|File\s+".+?",\s+line\s+\d+|at\s+\S+\s*\(.+\))/i

function stripInlineMarkdown(line: string): string {
  return line
    // Images ![alt](url) -> alt
    .replace(/!\[([^\]]*)\]\([^)]+\)/g, '$1')
    // Links [label](url) -> label
    .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1')
    // Inline code `code` -> code
    .replace(/`([^`]+)`/g, '$1')
    // Bold / italic / strikethrough markers
    .replace(/(\*\*|__|~~)(.*?)\1/g, '$2')
    .replace(/([*_])([^*_]+)\1/g, '$2')
    // Remaining standalone formatting fences or leading heading/quote/list prefixes
    .replace(/^\s{0,3}(?:#{1,6}\s+|>\s+|[-*+]\s+|\d+[.)]\s+)/, '')
    // HTML tags
    .replace(/<[^>]+>/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
}

export function truncatePreview(text: string, maxChars: number): string {
  const clean = text.replace(/\s+/g, ' ').trim()
  if (!clean) return ''
  const chars = Array.from(clean)
  if (chars.length <= maxChars) return clean
  return `${chars.slice(0, Math.max(1, maxChars - 1)).join('').trimEnd()}…`
}

/**
 * Extracts a concise plain-text first-line preview from Markdown / assistant output.
 * Returns `undefined` when no meaningful human-readable line is found so cards can
 * omit the body cleanly instead of rendering boilerplate.
 */
export function extractPlainTextPreview(raw: unknown, maxChars = 76): string | undefined {
  if (typeof raw !== 'string') return undefined
  const withoutTags = raw
    .replace(/<thinking>[\s\S]*?<\/thinking>/gi, '\n')
    .replace(/<summary>[\s\S]*?<\/summary>/gi, '\n')
    .replace(/\r\n?/g, '\n')

  const collected: string[] = []
  let inFence = false
  for (const rawLine of withoutTags.split('\n')) {
    const trimmed = rawLine.trim()
    if (/^`{3,}|^~{3,}/.test(trimmed)) {
      inFence = !inFence
      continue
    }
    if (!trimmed) {
      if (collected.length > 0) break
      continue
    }
    if (inFence) continue
    if (PROTOCOL_LINE_RE.test(trimmed) || TABLE_SEP_RE.test(trimmed) || HR_RE.test(trimmed)) {
      continue
    }
    // Strip markdown table pipes into readable spacing
    const normalized = trimmed.startsWith('|') && trimmed.endsWith('|')
      ? trimmed.slice(1, -1).split('|').map((cell) => cell.trim()).filter(Boolean).join(' · ')
      : trimmed
    const plain = stripInlineMarkdown(normalized)
    if (!plain) continue
    collected.push(plain)
    if (Array.from(collected.join(' ')).length >= maxChars) break
  }

  // Fallback: if the entire message was inside a fenced code block (e.g. a shell command),
  // grab the first non-empty code line cleanly.
  if (collected.length === 0) {
    for (const rawLine of withoutTags.split('\n')) {
      const trimmed = rawLine.trim()
      if (!trimmed || /^`{3,}|^~{3,}/.test(trimmed) || PROTOCOL_LINE_RE.test(trimmed)) continue
      const plain = trimmed.replace(/\s+/g, ' ')
      if (plain) {
        collected.push(plain)
        break
      }
    }
  }

  const joined = truncatePreview(collected.join(' '), maxChars)
  return joined || undefined
}

/**
 * Extracts the first meaningful single-line summary from an error message, skipping
 * traceback headers and stack frames.
 */
export function extractErrorPreview(error: unknown, maxChars = 84): string | undefined {
  if (typeof error !== 'string') return undefined
  const lines = error
    .replace(/\r\n?/g, '\n')
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
  if (lines.length === 0) return undefined
  // For Python tracebacks, the final non-frame line usually holds the exception summary.
  const hasTraceback = lines.some((line) => /^Traceback \(most recent call last\):/i.test(line))
  const candidates = hasTraceback ? [...lines].reverse() : lines
  const chosen = candidates.find((line) => !STACK_FRAME_RE.test(line)) ?? lines[0]
  const preview = truncatePreview(chosen, maxChars)
  return preview || undefined
}

export function cleanNotificationTitle(raw: unknown, fallback: string, maxChars = 48): string {
  if (typeof raw !== 'string') return fallback
  const trimmed = raw.replace(/\s+/g, ' ').trim()
  if (!trimmed) return fallback
  return truncatePreview(trimmed, maxChars)
}
