import { api } from '@/api/client'
import type {
  ConversationMessage,
  ConversationSource,
  ConversationSummary,
  MessageProcessTurn,
  TranscriptOutlineItem,
} from '@/api/types'
import { parseAssistantTranscript, stripAssistantTranscriptTags } from '@/utils/assistantTranscript'
import { previewText } from '@/utils/foldTurns'

export type ConversationViewMode = 'round' | 'flat'

export type ArchiveMessage = ConversationMessage & {
  ordinal?: number
  summary_mode?: boolean
  stopped?: boolean | null
  process_turns?: MessageProcessTurn[] | null
  process_turn_count?: number
}

export type ConversationSourceFilter = 'all' | ConversationSource

export type TurnSummary = {
  turn: number
  summary: string
}

export type ConversationRound = {
  index: number
  user: ArchiveMessage | null
  assistants: ArchiveMessage[]
  others: ArchiveMessage[]
  turnSummaries: TurnSummary[]
  conclusion: string
  detail: string
  preview: string
  assistantOrdinal?: number
  processTurnCount?: number
  summaryMode?: boolean
  loadingPlaceholder?: boolean
}

export type NormalizedConversationDetail = {
  id: string
  title: string
  bound_session_id?: string | null
  source?: ConversationSource
  revision?: string | null
  total: number
  has_more: boolean
  next_before: number | null
  outline: TranscriptOutlineItem[]
  items: ArchiveMessage[]
}

const CONV_PROCESS_CACHE_LIMIT = 200
const convProcessCache = new Map<string, Promise<MessageProcessTurn[]>>()

export function loadConversationProcess(convId: string, ordinal: number): Promise<MessageProcessTurn[]> {
  const key = `${convId}:${ordinal}`
  const existing = convProcessCache.get(key)
  if (existing) return existing
  const fetcher = typeof api.conversationProcess === 'function'
    ? api.conversationProcess(convId, ordinal).then((res) => res.turns ?? [])
    : Promise.resolve([] as MessageProcessTurn[])
  const wrapped = fetcher.catch((err) => {
    convProcessCache.delete(key)
    throw err
  })
  if (convProcessCache.size >= CONV_PROCESS_CACHE_LIMIT) {
    const oldest = convProcessCache.keys().next().value
    if (oldest !== undefined) convProcessCache.delete(oldest)
  }
  convProcessCache.set(key, wrapped)
  return wrapped
}

// Source vocabulary, shared by the row badge and the filter chips. Only the
// bound state carries a tone — it is the one that decides the row's action
// ("打开该会话" vs "导入为会话"); the two unbound origins stay quiet neutrals
// that differ by label alone.
export const SOURCE_META: Record<ConversationSource, { label: string; chipClass: string }> = {
  session: {
    label: '本机会话',
    chipClass: 'border-status-info-line/80 bg-status-info-soft text-status-info',
  },
  im: { label: '外部接入', chipClass: 'border-line/70 bg-bg-soft/90 text-ink-muted' },
  local: { label: '本地', chipClass: 'border-line/65 bg-bg-soft/80 text-ink-faint' },
}

export const SOURCE_FILTERS: { value: ConversationSourceFilter; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'session', label: '本机会话' },
  { value: 'im', label: '外部接入' },
  { value: 'local', label: '本地' },
]

/** A backend without `source` (mid-upgrade) reads as 本地, never a blank chip. */
export function sourceMeta(source: ConversationSummary['source'] | undefined) {
  return (source && SOURCE_META[source]) || SOURCE_META.local
}

export function cleanArchiveUserText(raw: string): string {
  if (!raw) return ''
  const cleaned = raw
    .replace(/^\[?用户发送文件:[^\]\n]*\]?\s*$/gm, '')
    .replace(/\[FILE:[^\]\n]+\]/g, '')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
  return cleaned || raw
}

function boundedContentFingerprint(content: string): string {
  const source = `${content.length}|${content.slice(0, 96)}|${content.slice(-96)}`
  let hash = 2_166_136_261
  for (let index = 0; index < source.length; index += 1) {
    hash ^= source.charCodeAt(index)
    hash = Math.imul(hash, 16_777_619)
  }
  return (hash >>> 0).toString(36)
}

export function roundItemKey(round: ConversationRound): string {
  if (round.loadingPlaceholder) return `round:${round.index}:placeholder`
  return `round:${round.index}:${boundedContentFingerprint(round.user?.content || '')}:${boundedContentFingerprint(round.detail)}`
}

export function flatMessageKey(message: ArchiveMessage, index: number): string {
  const ord = typeof message.ordinal === 'number' ? message.ordinal : index
  return `${ord}:${message.role || 'message'}:${boundedContentFingerprint(message.content || '')}`
}

function estimatedLines(content: string, columns = 90): number {
  if (!content) return 0
  const wrapped = Math.ceil(content.length / columns)
  if (wrapped >= 48) return 48
  let lineBreaks = 0
  for (let index = 0; index < content.length && lineBreaks < 48; index += 1) {
    if (content.charCodeAt(index) === 10) lineBreaks += 1
  }
  return Math.min(48, wrapped + lineBreaks)
}

export function estimateRoundSize(round: ConversationRound): number {
  const userLines = estimatedLines(round.user?.content || '', 72)
  const detailLines = estimatedLines(round.detail || round.conclusion, 90)
  const otherLines = round.others.reduce(
    (total, message) => total + estimatedLines(message.content || '', 90),
    0,
  )
  return Math.min(1_600, 190 + userLines * 24 + detailLines * 22 + otherLines * 22)
}

export function estimateFlatMessageSize(message: ArchiveMessage): number {
  return Math.min(1_400, 92 + estimatedLines(message.content || '', 90) * 22)
}

function appendAssistantMessageToRound(box: ConversationRound, m: ArchiveMessage) {
  box.assistants.push(m)
  if (m.summary_mode) {
    box.summaryMode = true
    if (typeof m.ordinal === 'number') box.assistantOrdinal = m.ordinal
    const pt = (m.process_turns ?? []).filter((t) => t.summary).map((t) => ({ turn: t.turn, summary: t.summary }))
    if (pt.length > 0) {
      const summariesByTurn = new Map(box.turnSummaries.map((item) => [item.turn, item]))
      for (const s of pt) summariesByTurn.set(s.turn, s)
      box.turnSummaries = [...summariesByTurn.values()].sort((a, b) => a.turn - b.turn)
    }
    box.processTurnCount = (box.processTurnCount ?? 0) + (m.process_turn_count ?? pt.length)
    const detail = (m.content || '').trim()
    if (detail) {
      box.detail = detail
      box.conclusion = detail
    } else if (box.turnSummaries.length > 0) {
      box.conclusion = box.turnSummaries[box.turnSummaries.length - 1].summary
    }
    box.preview = previewText(box.user?.content || box.conclusion || box.detail || '', 240) || '（空）'
    return
  }

  const transcript = parseAssistantTranscript(m.content || '', false, m.turn_segs)
  const turnSummaries = transcript.turns
    .filter((turn) => turn.summary)
    .map(({ turn, summary }) => ({ turn, summary }))
  const detail = transcript.finalBody
  if (detail && detail !== '（暂无最终正文）') box.detail = detail
  if (turnSummaries.length) {
    // Archived conversations can contain more than one assistant snapshot of
    // the same transcript. Keep one row per turn; later snapshots contain
    // the most complete summary for that turn.
    const summariesByTurn = new Map(box.turnSummaries.map((item) => [item.turn, item]))
    for (const summary of turnSummaries) summariesByTurn.set(summary.turn, summary)
    box.turnSummaries = [...summariesByTurn.values()].sort((a, b) => a.turn - b.turn)
    const lastSummary = box.turnSummaries[box.turnSummaries.length - 1].summary
    box.conclusion = lastSummary
  } else {
    const fallback = previewText(
      detail || stripAssistantTranscriptTags(m.content || ''),
      180,
    )
    if (fallback && fallback !== '（暂无结论）') {
      box.turnSummaries.push({ turn: box.turnSummaries.length + 1, summary: fallback })
      box.conclusion = fallback
    }
    if (!box.detail || box.detail === '（暂无最终正文）') box.detail = fallback || box.detail
  }
  box.preview = previewText(box.user?.content || box.conclusion || box.detail || '', 240) || '（空）'
}

export function buildSparseRounds(
  outline: TranscriptOutlineItem[],
  loadedByOrdinal: Map<number, ArchiveMessage>,
  totalCount: number,
): ConversationRound[] {
  return outline.map((item, idx) => {
    const startOrd = item.ordinal
    const endOrd = idx + 1 < outline.length ? outline[idx + 1].ordinal - 1 : Math.max(startOrd, totalCount - 1)
    const user = loadedByOrdinal.get(startOrd)
    if (!user) {
      const label = previewText(cleanArchiveUserText(item.label || ''), 240) || `第 ${idx + 1} 轮`
      return {
        index: idx + 1,
        user: null,
        assistants: [],
        others: [],
        turnSummaries: [],
        conclusion: '',
        detail: '',
        preview: label,
        loadingPlaceholder: true,
      }
    }
    const round: ConversationRound = {
      index: idx + 1,
      user,
      assistants: [],
      others: [],
      turnSummaries: [],
      conclusion: '（该 round 暂无 Agent 结论）',
      detail: '（暂无最终正文）',
      preview: previewText(stripAssistantTranscriptTags(user.content || ''), 240) || previewText(item.label || '', 240) || '（空）',
    }
    for (let ord = startOrd + 1; ord <= endOrd; ord += 1) {
      const msg = loadedByOrdinal.get(ord)
      if (!msg) continue
      const role = String(msg.role || '').toLowerCase()
      if (role === 'assistant') appendAssistantMessageToRound(round, msg)
      else round.others.push(msg)
    }
    return round
  })
}

export function buildRounds(messages: ArchiveMessage[]): ConversationRound[] {
  const rounds: ConversationRound[] = []
  let current: ConversationRound | null = null

  const ensureCurrent = () => {
    if (!current) {
      current = {
        index: rounds.length + 1,
        user: null,
        assistants: [],
        others: [],
        turnSummaries: [],
        conclusion: '（暂无结论）',
        detail: '（暂无最终正文）',
        preview: '（无用户输入）',
      }
      rounds.push(current)
    }
    return current
  }

  for (const m of messages) {
    const role = String(m.role || '').toLowerCase()
    if (role === 'user') {
      current = {
        index: rounds.length + 1,
        user: m,
        assistants: [],
        others: [],
        turnSummaries: [],
        conclusion: '（该 round 暂无 Agent 结论）',
        detail: '（暂无最终正文）',
        preview: previewText(stripAssistantTranscriptTags(m.content || ''), 240) || '（空）',
      }
      rounds.push(current)
      continue
    }

    const box = ensureCurrent()
    if (role === 'assistant') {
      appendAssistantMessageToRound(box, m)
    } else {
      box.others.push(m)
    }
  }

  return rounds
}

export function conversationDisplayTitle(detail: { title?: string; messages?: ArchiveMessage[] }): string {
  const customTitle = detail.title?.trim()
  if (customTitle) return customTitle
  const originalQuestion = detail.messages?.find((message) => message.role === 'user')?.content
  return previewText(originalQuestion || '') || '未命名会话'
}

export function summaryDisplayTitle(conversation: ConversationSummary): string {
  return conversation.title.trim()
    || previewText(cleanArchiveUserText(conversation.original_user_preview || ''))
    || '未命名会话'
}

export function trimDetailScrollPositions(
  positions: Record<string, number>,
  limit = 60,
): Record<string, number> {
  const entries = Object.entries(positions)
  if (entries.length <= limit) return positions
  return Object.fromEntries(entries.slice(entries.length - limit))
}
