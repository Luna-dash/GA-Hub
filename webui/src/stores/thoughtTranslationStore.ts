import { create } from 'zustand'
import { antiApi, type AntiThoughtTranslateMode, type AntiThoughtTranslateStreamEvent } from '@/api/client'
import { storageKeys } from '@/config/storageKeys'
import { syncUiSetting, UI_SETTINGS_HYDRATED_EVENT } from '@/stores/uiSettingsStore'

export type ThoughtDisplayMode = 'summary' | 'bilingual' | 'original'

export interface ThoughtTranslationEntry {
  status: 'streaming' | 'done' | 'error'
  summaryText: string
  paragraphs: string[]
  errorMessage: string | null
}

const VALID_MODES = new Set<ThoughtDisplayMode>(['summary', 'bilingual', 'original'])
const DEFAULT_MODE: ThoughtDisplayMode = 'summary'
const MAX_CACHE_ENTRIES = 200
const MAX_PERSISTED_ENTRIES = 120
const MAX_PROGRESS_CACHE_ENTRIES = 300
const MAX_PROGRESS_PERSISTED_ENTRIES = 200
const PROGRESS_BATCH_LIMIT = 40
const PROGRESS_FAILURE_COOLDOWN_MS = 60_000
const TICKER_MAX_RECENT_STEPS = 3

const PROSE_WORD_RE = /^[A-Za-z]+(?:['’-][A-Za-z]+)*[.,!?;:)]*$/
const PROGRESS_WORD_RE = /^[A-Za-z]+(?:['’-][A-Za-z]+)*$/
const PROGRESS_TOKEN_TRIM_RE = /^[\s`"'\(\[\{<.,!?;:]+|[\s`"'\)\]\}>.,!?;:]+$/g
const LOWERCASE_ASCII_RE = /[a-z]/
const CJK_CHAR_RE = /[\u4e00-\u9fff]/g

export interface SealedThoughtSegment {
  id: string
  stepIndex: number
  text: string
}

/**
 * Split thought steps into whole paragraphs ready for compressed live translation.
 * Emits completed paragraphs once closed by `\n\n` during ACTIVE streaming, and
 * flushes the trailing paragraph once the thought step finishes (`state !== 'ACTIVE'`).
 */
export function extractSealedThoughtSegments(
  steps: ReadonlyArray<{ index: number; kind?: string | null; state?: string | null; description?: string | null }>,
  maxSteps = TICKER_MAX_RECENT_STEPS,
): SealedThoughtSegment[] {
  const thoughtSteps = steps
    .filter((step) => step.kind === 'thought' && typeof step.description === 'string' && step.description.trim().length > 0)
    .slice(-maxSteps)

  const result: SealedThoughtSegment[] = []
  for (const step of thoughtSteps) {
    const raw = (step.description ?? '').replace(/\r\n?/g, '\n')
    const stepDone = step.state !== 'ACTIVE'
    const blocks = raw.split(/\n[ \t]*\n+/)
    let segIdx = 0

    for (let b = 0; b < blocks.length; b += 1) {
      const block = blocks[b].trim()
      if (!block) continue
      const isLastBlock = b === blocks.length - 1
      if ((!isLastBlock || stepDone) && needsThoughtTranslation(block)) {
        result.push({ id: `${step.index}:${segIdx}`, stepIndex: step.index, text: block })
        segIdx += 1
      }
    }
  }
  return result
}

export function splitThoughtParagraphs(text: string): string[] {
  return text
    .replace(/\r\n?/g, '\n')
    .trim()
    .split(/\n[ \t]*\n+/)
    .map((p) => p.trim())
    .filter(Boolean)
}

export function needsThoughtTranslation(text: string): boolean {
  const stripped = text.trim()
  if (!stripped) return false
  const cjkMatches = stripped.match(CJK_CHAR_RE)
  const cjkCount = cjkMatches ? cjkMatches.length : 0
  if (cjkCount > 0 && cjkCount >= Math.max(3, Math.floor(stripped.length * 0.15))) {
    return false
  }
  const proseWords = stripped.split(/\s+/).filter((token) => PROSE_WORD_RE.test(token))
  return proseWords.length >= 3
}

export function needsProgressTranslation(text: string): boolean {
  const stripped = text.trim()
  if (!stripped) return false
  const cjkMatches = stripped.match(CJK_CHAR_RE)
  const cjkCount = cjkMatches ? cjkMatches.length : 0
  const proseWords: string[] = []
  for (const rawToken of stripped.split(/\s+/)) {
    const cleaned = rawToken.replace(PROGRESS_TOKEN_TRIM_RE, '')
    if (cleaned.length >= 2 && PROGRESS_WORD_RE.test(cleaned)) {
      proseWords.push(cleaned)
    }
  }
  if (cjkCount >= 1 && proseWords.length <= 1) return false
  if (cjkCount >= 2 && proseWords.length <= 2) return false
  if (cjkCount > 0 && cjkCount >= Math.max(3, Math.floor(stripped.length * 0.15))) {
    return false
  }
  if (proseWords.length >= 2) return true
  return proseWords.some((word) => LOWERCASE_ASCII_RE.test(word))
}

function readStoredMode(): ThoughtDisplayMode {
  try {
    const raw = window.localStorage.getItem(storageKeys.agyThoughtTranslationMode)
    if (raw && VALID_MODES.has(raw as ThoughtDisplayMode)) {
      return raw as ThoughtDisplayMode
    }
  } catch {
    // Storage unavailable: fall back to default.
  }
  return DEFAULT_MODE
}

function writeStoredMode(mode: ThoughtDisplayMode): void {
  try {
    window.localStorage.setItem(storageKeys.agyThoughtTranslationMode, mode)
  } catch {
    // Ignore storage write failures.
  }
}

function readStoredEntries(): { entries: Record<string, ThoughtTranslationEntry>; order: string[] } {
  try {
    const raw = window.localStorage.getItem(storageKeys.agyThoughtTranslations)
    if (!raw) return { entries: {}, order: [] }
    const parsed = JSON.parse(raw) as {
      order?: unknown
      entries?: Record<string, { summaryText?: unknown; paragraphs?: unknown }>
    } | null
    if (!parsed || typeof parsed !== 'object' || !parsed.entries || typeof parsed.entries !== 'object') {
      return { entries: {}, order: [] }
    }
    const entries: Record<string, ThoughtTranslationEntry> = {}
    const rawOrder = Array.isArray(parsed.order) ? parsed.order : Object.keys(parsed.entries)
    const order: string[] = []
    for (const key of rawOrder) {
      if (typeof key !== 'string' || key.startsWith('ticker:') || Object.hasOwn(entries, key)) continue
      const item = parsed.entries[key]
      if (!item || typeof item !== 'object') continue
      const summaryText = typeof item.summaryText === 'string' ? item.summaryText : ''
      const paragraphs = Array.isArray(item.paragraphs)
        ? item.paragraphs.filter((p): p is string => typeof p === 'string')
        : []
      if (!summaryText.trim() && !paragraphs.some((p) => p.trim())) continue
      entries[key] = { status: 'done', summaryText, paragraphs, errorMessage: null }
      order.push(key)
    }
    while (order.length > MAX_PERSISTED_ENTRIES) {
      const evicted = order.shift()
      if (evicted) delete entries[evicted]
    }
    return { entries, order }
  } catch {
    return { entries: {}, order: [] }
  }
}

function writeStoredEntries(entries: Record<string, ThoughtTranslationEntry>, order: string[]): void {
  try {
    const persistedOrder: string[] = []
    const persistedEntries: Record<string, { summaryText?: string; paragraphs?: string[] }> = {}
    for (const key of order) {
      if (key.startsWith('ticker:')) continue
      const item = entries[key]
      if (!item || item.status !== 'done') continue
      const hasSummary = Boolean(item.summaryText.trim())
      const hasParas = item.paragraphs.some((p) => p.trim())
      if (!hasSummary && !hasParas) continue
      persistedOrder.push(key)
      persistedEntries[key] = hasParas
        ? { paragraphs: item.paragraphs }
        : { summaryText: item.summaryText }
    }
    while (persistedOrder.length > MAX_PERSISTED_ENTRIES) {
      const evicted = persistedOrder.shift()
      if (evicted) delete persistedEntries[evicted]
    }
    window.localStorage.setItem(
      storageKeys.agyThoughtTranslations,
      JSON.stringify({ order: persistedOrder, entries: persistedEntries }),
    )
  } catch {
    // Ignore storage quota or privacy-mode failures.
  }
}

function readStoredProgressTranslations(): { entries: Record<string, string>; order: string[] } {
  try {
    const raw = window.localStorage.getItem(storageKeys.agyProgressTranslations)
    if (!raw) return { entries: {}, order: [] }
    const parsed = JSON.parse(raw) as {
      order?: unknown
      entries?: Record<string, unknown>
    } | null
    if (!parsed || typeof parsed !== 'object' || !parsed.entries || typeof parsed.entries !== 'object') {
      return { entries: {}, order: [] }
    }
    const entries: Record<string, string> = {}
    const rawOrder = Array.isArray(parsed.order) ? parsed.order : Object.keys(parsed.entries)
    const order: string[] = []
    for (const key of rawOrder) {
      if (typeof key !== 'string' || !key.startsWith('progress:') || Object.hasOwn(entries, key)) continue
      const val = parsed.entries[key]
      if (typeof val !== 'string' || !val.trim()) continue
      entries[key] = val.trim()
      order.push(key)
    }
    while (order.length > MAX_PROGRESS_PERSISTED_ENTRIES) {
      const evicted = order.shift()
      if (evicted) delete entries[evicted]
    }
    return { entries, order }
  } catch {
    return { entries: {}, order: [] }
  }
}

function writeStoredProgressTranslations(entries: Record<string, string>, order: string[]): void {
  try {
    const persistedOrder: string[] = []
    const persistedEntries: Record<string, string> = {}
    for (const key of order) {
      if (!key.startsWith('progress:')) continue
      const val = entries[key]
      if (typeof val !== 'string' || !val.trim()) continue
      persistedOrder.push(key)
      persistedEntries[key] = val.trim()
    }
    while (persistedOrder.length > MAX_PROGRESS_PERSISTED_ENTRIES) {
      const evicted = persistedOrder.shift()
      if (evicted) delete persistedEntries[evicted]
    }
    window.localStorage.setItem(
      storageKeys.agyProgressTranslations,
      JSON.stringify({ order: persistedOrder, entries: persistedEntries }),
    )
  } catch {
    // Ignore storage quota or privacy-mode failures.
  }
}

function hashText(text: string): string {
  // Deterministic 64-bit FNV-1a pair to avoid retaining raw large strings in map keys.
  let h1 = 0x811c9dc5
  let h2 = 0x811c9dc5
  for (let i = 0; i < text.length; i += 1) {
    const ch = text.charCodeAt(i)
    h1 ^= ch
    h1 = Math.imul(h1, 0x01000193)
    h2 ^= ch ^ (i & 0xff)
    h2 = Math.imul(h2, 0x01000193)
  }
  return `${(h1 >>> 0).toString(36)}-${(h2 >>> 0).toString(36)}-${text.length}`
}

export function translationCacheKey(mode: AntiThoughtTranslateMode, text: string): string {
  return `${mode}:${hashText(text.trim())}`
}

export function progressTranslationKey(text: string): string {
  return `progress:${hashText(text.trim())}`
}

export function getProgressTranslation(
  progressTranslations: Record<string, string>,
  rawText: string | null | undefined,
): string | null {
  const cleaned = typeof rawText === 'string' ? rawText.trim() : ''
  if (!cleaned || !needsProgressTranslation(cleaned)) return null
  const hit = progressTranslations[progressTranslationKey(cleaned)]
  return typeof hit === 'string' && hit.trim() ? hit.trim() : null
}

const inFlightRequests = new Map<string, Promise<void>>()
const inFlightProgressKeys = new Set<string>()
const progressCooldownUntil = new Map<string, number>()
let tickerQueueTail: Promise<void> = Promise.resolve()

interface ThoughtTranslationStoreState {
  mode: ThoughtDisplayMode
  entries: Record<string, ThoughtTranslationEntry>
  order: string[]
  progressTranslations: Record<string, string>
  progressOrder: string[]
  setMode: (next: ThoughtDisplayMode) => void
  syncModeFromStorage: () => void
  ensureTranslation: (text: string, mode: AntiThoughtTranslateMode, forceRetry?: boolean) => void
  enqueueTickerTranslation: (text: string, signal?: AbortSignal) => void
  ensureProgressTranslations: (texts: ReadonlyArray<string>) => Promise<void>
  resetCacheForTests: () => void
}

export const useThoughtTranslationStore = create<ThoughtTranslationStoreState>((set, get) => {
  const initialStored = readStoredEntries()
  const initialProgress = readStoredProgressTranslations()
  return {
  mode: readStoredMode(),
  entries: initialStored.entries,
  order: initialStored.order,
  progressTranslations: initialProgress.entries,
  progressOrder: initialProgress.order,
  setMode: (next) => {
    if (!VALID_MODES.has(next)) return
    writeStoredMode(next)
    syncUiSetting(storageKeys.agyThoughtTranslationMode, next)
    set({ mode: next })
  },
  syncModeFromStorage: () => {
    const stored = readStoredMode()
    if (get().mode !== stored) {
      set({ mode: stored })
    }
  },
  ensureTranslation: (rawText, mode, forceRetry = false) => {
    const text = rawText.trim()
    if (!text || !needsThoughtTranslation(text)) return
    const key = translationCacheKey(mode, text)
    const existing = get().entries[key]
    if (!forceRetry && existing && (existing.status === 'streaming' || existing.status === 'done')) {
      return
    }
    if (inFlightRequests.has(key)) return

    const upsert = (updater: (prev: ThoughtTranslationEntry | undefined) => ThoughtTranslationEntry) => {
      set((state) => {
        const nextEntry = updater(state.entries[key])
        const nextOrder = state.order.filter((k) => k !== key)
        nextOrder.push(key)
        const nextEntries = { ...state.entries, [key]: nextEntry }
        while (nextOrder.length > MAX_CACHE_ENTRIES) {
          const evicted = nextOrder.shift()
          if (evicted) delete nextEntries[evicted]
        }
        if (nextEntry.status === 'done' && !key.startsWith('ticker:')) {
          writeStoredEntries(nextEntries, nextOrder)
        }
        return { entries: nextEntries, order: nextOrder }
      })
    }

    const initialParagraphs = mode === 'bilingual'
      ? splitThoughtParagraphs(text).map(() => '')
      : []

    upsert(() => ({
      status: 'streaming',
      summaryText: '',
      paragraphs: initialParagraphs,
      errorMessage: null,
    }))

    const run = (async () => {
      let finished = false
      let receivedError: string | null = null
      const handleEvent = (event: AntiThoughtTranslateStreamEvent) => {
        if (event.type === 'delta') {
          upsert((prev) => ({
            status: 'streaming',
            summaryText: (prev?.summaryText ?? '') + event.delta,
            paragraphs: prev?.paragraphs ?? [],
            errorMessage: null,
          }))
          return
        }
        if (event.type === 'paragraph_delta') {
          upsert((prev) => {
            const nextParagraphs = [...(prev?.paragraphs ?? initialParagraphs)]
            while (nextParagraphs.length <= event.index) nextParagraphs.push('')
            nextParagraphs[event.index] = (nextParagraphs[event.index] ?? '') + event.delta
            return {
              status: 'streaming',
              summaryText: prev?.summaryText ?? '',
              paragraphs: nextParagraphs,
              errorMessage: null,
            }
          })
          return
        }
        if (event.type === 'paragraph_done') {
          upsert((prev) => {
            const nextParagraphs = [...(prev?.paragraphs ?? initialParagraphs)]
            while (nextParagraphs.length <= event.index) nextParagraphs.push('')
            nextParagraphs[event.index] = event.translation
            return {
              status: 'streaming',
              summaryText: prev?.summaryText ?? '',
              paragraphs: nextParagraphs,
              errorMessage: null,
            }
          })
          return
        }
        if (event.type === 'done') {
          finished = true
          if (event.mode === 'bilingual') {
            const paragraphs = event.paragraphs
            upsert(() => ({
              status: 'done',
              summaryText: '',
              paragraphs,
              errorMessage: null,
            }))
          } else {
            const translated = event.translation
            upsert(() => ({
              status: 'done',
              summaryText: translated,
              paragraphs: [],
              errorMessage: null,
            }))
          }
          return
        }
        if (event.type === 'error') {
          receivedError = event.message || '思考翻译失败'
        }
      }

      try {
        await antiApi.translateThoughtStream({ text, mode }, { onEvent: handleEvent })
        if (receivedError) {
          upsert((prev) => ({
            status: 'error',
            summaryText: prev?.summaryText ?? '',
            paragraphs: prev?.paragraphs ?? initialParagraphs,
            errorMessage: receivedError,
          }))
          return
        }
        if (!finished) {
          upsert((prev) => {
            const hasContent = mode !== 'bilingual'
              ? Boolean(prev?.summaryText.trim())
              : Boolean(prev?.paragraphs.some((p) => p.trim()))
            if (hasContent) {
              return {
                status: 'done',
                summaryText: prev?.summaryText ?? '',
                paragraphs: prev?.paragraphs ?? initialParagraphs,
                errorMessage: null,
              }
            }
            return {
              status: 'error',
              summaryText: '',
              paragraphs: initialParagraphs,
              errorMessage: '翻译服务未返回内容',
            }
          })
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : '思考翻译请求失败'
        upsert((prev) => ({
          status: 'error',
          summaryText: prev?.summaryText ?? '',
          paragraphs: prev?.paragraphs ?? initialParagraphs,
          errorMessage: msg,
        }))
      } finally {
        inFlightRequests.delete(key)
      }
    })()

    inFlightRequests.set(key, run)
  },
  enqueueTickerTranslation: (rawText, signal) => {
    const text = rawText.trim()
    if (!text || !needsThoughtTranslation(text)) return
    const key = translationCacheKey('ticker', text)
    const existing = get().entries[key]
    if (existing && (existing.status === 'streaming' || existing.status === 'done')) return
    if (inFlightRequests.has(key)) return

    const queued = tickerQueueTail
      .catch(() => undefined)
      .then(async () => {
        if (signal?.aborted) return
        const latest = get().entries[key]
        if (latest && latest.status === 'done') return
        get().ensureTranslation(text, 'ticker')
        const activePromise = inFlightRequests.get(key)
        if (activePromise) await activePromise
      })
    tickerQueueTail = queued
  },
  ensureProgressTranslations: async (texts) => {
    if (typeof antiApi.translateProgress !== 'function') return
    const now = Date.now()
    const currentMap = get().progressTranslations
    const toFetch: Array<{ text: string; key: string }> = []
    const seen = new Set<string>()
    for (const raw of texts) {
      if (typeof raw !== 'string') continue
      const cleaned = raw.trim()
      if (!cleaned || seen.has(cleaned) || !needsProgressTranslation(cleaned)) continue
      seen.add(cleaned)
      const key = progressTranslationKey(cleaned)
      if (Object.hasOwn(currentMap, key)) continue
      if (inFlightProgressKeys.has(key)) continue
      const cooldown = progressCooldownUntil.get(key)
      if (cooldown !== undefined && cooldown > now) continue
      toFetch.push({ text: cleaned, key })
    }
    if (toFetch.length === 0) return

    for (const item of toFetch) {
      inFlightProgressKeys.add(item.key)
    }

    for (let start = 0; start < toFetch.length; start += PROGRESS_BATCH_LIMIT) {
      const chunk = toFetch.slice(start, start + PROGRESS_BATCH_LIMIT)
      try {
        const res = await antiApi.translateProgress(chunk.map((item) => item.text))
        const translations = res && typeof res === 'object' && res.translations && typeof res.translations === 'object'
          ? res.translations
          : {}
        const resolved: Array<{ key: string; value: string }> = []
        const failedAt = Date.now() + PROGRESS_FAILURE_COOLDOWN_MS
        for (const item of chunk) {
          const rawZh = translations[item.text]
          const zh = typeof rawZh === 'string' ? rawZh.trim() : ''
          if (zh) {
            progressCooldownUntil.delete(item.key)
            resolved.push({ key: item.key, value: zh })
          } else {
            progressCooldownUntil.set(item.key, failedAt)
          }
        }
        if (resolved.length > 0) {
          set((state) => {
            const nextMap = { ...state.progressTranslations }
            let nextOrder = state.progressOrder.filter((k) => !resolved.some((r) => r.key === k))
            for (const { key, value } of resolved) {
              nextMap[key] = value
              nextOrder.push(key)
            }
            while (nextOrder.length > MAX_PROGRESS_CACHE_ENTRIES) {
              const evicted = nextOrder.shift()
              if (evicted) delete nextMap[evicted]
            }
            writeStoredProgressTranslations(nextMap, nextOrder)
            return { progressTranslations: nextMap, progressOrder: nextOrder }
          })
        }
      } catch {
        const failedAt = Date.now() + PROGRESS_FAILURE_COOLDOWN_MS
        for (const item of chunk) {
          progressCooldownUntil.set(item.key, failedAt)
        }
      } finally {
        for (const item of chunk) {
          inFlightProgressKeys.delete(item.key)
        }
      }
    }
  },
  resetCacheForTests: () => {
    inFlightRequests.clear()
    inFlightProgressKeys.clear()
    progressCooldownUntil.clear()
    tickerQueueTail = Promise.resolve()
    try {
      window.localStorage.removeItem(storageKeys.agyThoughtTranslations)
      window.localStorage.removeItem(storageKeys.agyProgressTranslations)
    } catch {
      // Ignore storage cleanup failures.
    }
    set({ entries: {}, order: [], progressTranslations: {}, progressOrder: [], mode: readStoredMode() })
  },
}})

if (typeof window !== 'undefined') {
  window.addEventListener(UI_SETTINGS_HYDRATED_EVENT, () => {
    useThoughtTranslationStore.getState().syncModeFromStorage()
  })
}
