import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ChevronDown, Languages, RotateCw, Sparkles } from 'lucide-react'
import clsx from 'clsx'
import {
  hasChineseThoughtText,
  needsThoughtTranslation,
  splitThoughtParagraphs,
  translationCacheKey,
  useThoughtTranslationStore,
  type ThoughtDisplayMode,
} from '@/stores/thoughtTranslationStore'

const MODE_OPTIONS: Array<{ value: ThoughtDisplayMode; label: string; title: string }> = [
  { value: 'summary', label: '精简译文', title: '将大段英文思考压缩提炼为精简中文，可按需展开原文' },
  { value: 'original', label: '原文', title: '仅显示原始英文思考内容' },
]

export function AntiThoughtModeControls({
  text,
}: {
  text: string
}) {
  const mode = useThoughtTranslationStore((state) => state.mode)
  const setMode = useThoughtTranslationStore((state) => state.setMode)
  if (!needsThoughtTranslation(text)) return null

  return (
    <div
      data-thought-mode-controls
      role="group"
      aria-label="思考内容翻译模式"
      className="ml-auto inline-flex items-center rounded-full border border-line/70 bg-bg-soft/80 p-0.5 text-[10px]"
    >
      <Languages size={10} className="ml-1 mr-0.5 shrink-0 text-ink-faint" aria-hidden="true" />
      {MODE_OPTIONS.map((opt) => {
        const selected = mode === opt.value
        return (
          <button
            key={opt.value}
            type="button"
            data-thought-mode={opt.value}
            aria-pressed={selected}
            title={opt.title}
            onClick={() => setMode(opt.value)}
            className={clsx(
              'rounded-full px-1.5 py-0.5 leading-none transition-colors',
              selected
                ? 'bg-accent-soft text-accent font-medium'
                : 'text-ink-faint hover:text-ink',
            )}
          >
            {opt.label}
          </button>
        )
      })}
    </div>
  )
}

export function AntiThoughtView({
  description,
  active,
  summary,
}: {
  description: string
  active: boolean
  summary?: string | null
}) {
  const paragraphs = useMemo(() => splitThoughtParagraphs(description), [description])
  const translatable = useMemo(() => needsThoughtTranslation(description), [description])
  const mode = useThoughtTranslationStore((state) => state.mode)
  const ensureTranslation = useThoughtTranslationStore((state) => state.ensureTranslation)
  const syncedSummary = typeof summary === 'string' ? summary.trim() : ''
  const hasSyncedSummary = mode === 'summary' && Boolean(syncedSummary)
  const cacheKey = translatable && mode !== 'original' ? translationCacheKey('summary', description) : null
  const entry = useThoughtTranslationStore((state) => (cacheKey ? state.entries[cacheKey] : undefined))
  const [rawExpanded, setRawExpanded] = useState(false)

  useEffect(() => {
    setRawExpanded(false)
  }, [description])

  useEffect(() => {
    if (!translatable || active || mode === 'original' || hasSyncedSummary) return
    ensureTranslation(description, 'summary')
  }, [active, description, ensureTranslation, hasSyncedSummary, mode, translatable])

  if (paragraphs.length === 0) return null

  if (!translatable || mode === 'original') {
    return (
      <div data-step-description className="mt-1 space-y-1 leading-snug text-ink">
        {paragraphs.map((paragraph, idx) => (
          <p key={idx} className="whitespace-pre-wrap">{paragraph}</p>
        ))}
      </div>
    )
  }

  if (active) {
    return (
      <div data-step-description className="mt-1 space-y-1 leading-snug text-ink">
        {paragraphs.map((paragraph, idx) => (
          <p key={idx} className="whitespace-pre-wrap">{paragraph}</p>
        ))}
        <p data-thought-translating-pending className="text-[11px] text-ink-faint">
          思考生成中，完成后将自动译为精简中文…
        </p>
      </div>
    )
  }

  const effectiveSummary = syncedSummary || entry?.summaryText || ''
  const summaryParagraphs = effectiveSummary ? splitThoughtParagraphs(effectiveSummary) : []
  const isStreaming = !hasSyncedSummary && entry?.status === 'streaming'
  const isError = !hasSyncedSummary && entry?.status === 'error'
  const showFallbackOriginal = isError && summaryParagraphs.length === 0

  return (
    <div data-step-description data-thought-view="summary" className="mt-1 space-y-1.5 leading-snug text-ink">
      {summaryParagraphs.length > 0 ? (
        <div className="space-y-1 border-l-2 border-accent/40 pl-2 text-ink">
          {summaryParagraphs.map((para, idx) => (
            <p key={idx} className="whitespace-pre-wrap">{para}</p>
          ))}
        </div>
      ) : isStreaming ? (
        <p data-thought-translating className="text-[11px] text-ink-faint">
          正在提炼翻译思考过程…
        </p>
      ) : null}

      {isStreaming && summaryParagraphs.length > 0 && (
        <p className="text-[10px] text-ink-faint">正在精简翻译…</p>
      )}

      {isError && (
        <div data-thought-error className="flex flex-wrap items-center gap-2 text-[11px] text-ink-faint">
          <span>翻译暂不可用{entry?.errorMessage ? `（${entry.errorMessage}）` : ''}，已显示原文</span>
          <button
            type="button"
            data-thought-retry
            onClick={() => ensureTranslation(description, 'summary', true)}
            className="ga-btn-link inline-flex items-center gap-1 text-[11px] text-accent"
          >
            <RotateCw size={10} aria-hidden="true" />
            <span>重试</span>
          </button>
        </div>
      )}

      {showFallbackOriginal ? (
        <div className="space-y-1 text-ink-muted">
          {paragraphs.map((paragraph, idx) => (
            <p key={idx} className="whitespace-pre-wrap">{paragraph}</p>
          ))}
        </div>
      ) : (
        <div>
          <button
            type="button"
            data-thought-original-toggle
            aria-expanded={rawExpanded}
            onClick={() => setRawExpanded((prev) => !prev)}
            className="inline-flex items-center gap-1 text-[11px] text-ink-faint transition-colors hover:text-ink"
          >
            <ChevronDown
              size={11}
              aria-hidden="true"
              className={clsx('transition-transform duration-150', !rawExpanded && '-rotate-90')}
            />
            <span>{rawExpanded ? '收起英文原文' : '展开英文原文'}</span>
          </button>
          {rawExpanded && (
            <div
              data-thought-original-panel
              className="mt-1 space-y-1 rounded border border-line/60 bg-bg-panel/65 px-2.5 py-1.5 text-[11px] leading-relaxed text-ink-muted"
            >
              {paragraphs.map((paragraph, idx) => (
                <p key={idx} className="whitespace-pre-wrap">{paragraph}</p>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

export interface LiveThoughtStepInput {
  index: number
  kind?: string | null
  state?: string | null
  description?: string | null
  thought_ticker?: ReadonlyArray<string> | null
}

const MAX_TICKER_RECENT_STEPS = 3
const MARKDOWN_BOLD_HEADING_RE = /^\*\*([^*\n]+)\*\*$/

interface TickerSlot {
  id: string
  rawText: string
  serverText: string | null
}

function formatNativeThoughtText(text: string): string {
  return text.replace(/\*\*([^*\n]+)\*\*/g, '$1').replace(/\s+/g, ' ').trim()
}

function buildTickerSlotsForStep(step: LiveThoughtStepInput): TickerSlot[] {
  const serverTickers = (step.thought_ticker ?? [])
    .map((t) => (typeof t === 'string' ? t.trim() : ''))
    .filter(Boolean)
  const raw = typeof step.description === 'string' ? step.description.replace(/\r\n?/g, '\n') : ''
  const stepDone = step.state !== 'ACTIVE'
  const blocks = raw ? raw.split(/\n[ \t]*\n+/) : []
  const sealedCount = stepDone ? blocks.length : Math.max(0, blocks.length - 1)

  const slots: TickerSlot[] = []
  let englishIdx = 0
  let i = 0
  while (i < sealedCount) {
    const block = blocks[i].trim()
    if (!block) {
      i += 1
      continue
    }
    if (needsThoughtTranslation(block)) {
      slots.push({
        id: `${step.index}:en:${englishIdx}`,
        rawText: block,
        serverText: serverTickers[englishIdx] ?? null,
      })
      englishIdx += 1
      i += 1
      continue
    }
    if (hasChineseThoughtText(block)) {
      const headingMatch = block.match(MARKDOWN_BOLD_HEADING_RE)
      if (headingMatch) {
        if (i + 1 < sealedCount) {
          const nextBlock = blocks[i + 1].trim()
          if (
            nextBlock
            && !needsThoughtTranslation(nextBlock)
            && hasChineseThoughtText(nextBlock)
            && !MARKDOWN_BOLD_HEADING_RE.test(nextBlock)
          ) {
            slots.push({
              id: `${step.index}:zh:${i}`,
              rawText: '',
              serverText: `${headingMatch[1].trim()}：${formatNativeThoughtText(nextBlock)}`,
            })
            i += 2
            continue
          }
        } else if (!stepDone && i + 1 < blocks.length && blocks[i + 1].trim()) {
          // Wait for the paired body paragraph to seal so heading + body render once without flicker.
          i += 1
          continue
        }
      }
      slots.push({
        id: `${step.index}:zh:${i}`,
        rawText: '',
        serverText: formatNativeThoughtText(block),
      })
    }
    i += 1
  }

  while (englishIdx < serverTickers.length) {
    slots.push({
      id: `${step.index}:en:${englishIdx}`,
      rawText: '',
      serverText: serverTickers[englishIdx],
    })
    englishIdx += 1
  }
  return slots
}

export function AntiLiveThoughtTicker({
  steps,
  active,
}: {
  steps: ReadonlyArray<LiveThoughtStepInput>
  active: boolean
}) {
  const mode = useThoughtTranslationStore((state) => state.mode)
  const entries = useThoughtTranslationStore((state) => state.entries)
  const enqueueTickerTranslation = useThoughtTranslationStore((state) => state.enqueueTickerTranslation)
  const [collapsed, setCollapsed] = useState(false)
  const scrollRef = useRef<HTMLDivElement>(null)
  const stickBottomRef = useRef(true)

  const recentThoughtSteps = useMemo(() => {
    if (!active) return []
    return steps
      .filter((step) => step.kind === 'thought' && (
        (typeof step.description === 'string' && step.description.trim().length > 0)
        || (Array.isArray(step.thought_ticker) && step.thought_ticker.some((t) => typeof t === 'string' && t.trim().length > 0))
      ))
      .slice(-MAX_TICKER_RECENT_STEPS)
  }, [active, steps])

  const tickerSlots = useMemo<TickerSlot[]>(() => {
    const slots: TickerSlot[] = []
    for (const step of recentThoughtSteps) {
      slots.push(...buildTickerSlotsForStep(step))
    }
    return slots
  }, [recentThoughtSteps])

  const fallbackTexts = useMemo(
    () => tickerSlots
      .filter((slot) => !slot.serverText && slot.rawText)
      .map((slot) => slot.rawText),
    [tickerSlots],
  )

  const hasActiveThought = useMemo(
    () => active && steps.some((step) => (
      step.kind === 'thought'
      && step.state === 'ACTIVE'
      && typeof step.description === 'string'
      && step.description.trim().length > 0
    )),
    [active, steps],
  )

  const activeAbortRef = useRef<AbortController | null>(null)
  useEffect(() => {
    if (!active || mode === 'original') {
      activeAbortRef.current?.abort()
      activeAbortRef.current = null
      return
    }
    const controller = new AbortController()
    activeAbortRef.current = controller
    return () => {
      controller.abort()
      if (activeAbortRef.current === controller) {
        activeAbortRef.current = null
      }
    }
  }, [active, mode])

  useEffect(() => {
    if (!active || mode === 'original' || fallbackTexts.length === 0) return
    const signal = activeAbortRef.current?.signal
    for (const text of fallbackTexts) {
      enqueueTickerTranslation(text, signal)
    }
  }, [active, enqueueTickerTranslation, fallbackTexts, mode])

  const renderedItems = useMemo(() => (
    tickerSlots.map((slot) => {
      if (slot.serverText) {
        return {
          id: slot.id,
          status: 'done' as const,
          text: slot.serverText,
          rawText: slot.rawText,
        }
      }
      const entry = slot.rawText ? entries[translationCacheKey('ticker', slot.rawText)] : undefined
      return {
        id: slot.id,
        status: entry?.status ?? ('queued' as const),
        text: entry?.summaryText.trim() ?? '',
        rawText: slot.rawText,
      }
    })
  ), [entries, tickerSlots])

  const scrollSignature = renderedItems.map((item) => `${item.id}:${item.status}:${item.text.length}`).join('|')

  useLayoutEffect(() => {
    const el = scrollRef.current
    if (!el || collapsed || !stickBottomRef.current) return
    el.scrollTop = el.scrollHeight
  }, [collapsed, scrollSignature, hasActiveThought])

  if (!active || mode === 'original') return null
  if (renderedItems.length === 0 && !hasActiveThought) return null

  const readyCount = renderedItems.filter((item) => Boolean(item.text)).length

  if (collapsed) {
    return (
      <div className="mt-2 flex justify-start">
        <button
          type="button"
          data-anti-live-thought-expand
          onClick={() => {
            stickBottomRef.current = true
            setCollapsed(false)
          }}
          className="inline-flex items-center gap-1.5 rounded-full border border-line/70 bg-bg-soft/80 px-2.5 py-1 text-[11px] text-ink-muted transition-colors hover:border-accent/45 hover:text-ink"
        >
          <Sparkles size={11} className="shrink-0 text-accent" aria-hidden="true" />
          <span>实时思考译报</span>
          {readyCount > 0 && <span className="tabular-nums text-[10px] text-ink-faint">· {readyCount} 条</span>}
        </button>
      </div>
    )
  }

  return (
    <section
      data-anti-live-thought-ticker
      aria-label="实时思考译报"
      className="mt-2.5 rounded-lg border border-line/65 bg-bg-soft/55 px-2.5 py-2 text-xs text-ink-muted shadow-[inset_0_1px_0_rgba(255,250,232,0.4)]"
    >
      <div className="mb-1 flex items-center justify-between gap-2 text-[11px] font-medium text-ink-faint">
        <span className="inline-flex items-center gap-1.5">
          <Sparkles size={11} className="shrink-0 text-accent" aria-hidden="true" />
          <span>实时思考</span>
          {hasActiveThought && (
            <span aria-hidden="true" className="h-1.5 w-1.5 animate-pulse rounded-full bg-accent" />
          )}
        </span>
        <button
          type="button"
          data-anti-live-thought-collapse
          onClick={() => setCollapsed(true)}
          className="ga-btn-link text-[11px] text-ink-faint hover:text-ink"
        >
          收起
        </button>
      </div>
      <div
        ref={scrollRef}
        data-anti-live-thought-scroll
        onScroll={(event) => {
          const el = event.currentTarget
          stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 24
        }}
        className="max-h-32 space-y-1.5 overflow-y-auto pr-1 text-[12px] leading-relaxed"
      >
        {renderedItems.map((item) => {
          if (item.text) {
            return (
              <p
                key={item.id}
                data-anti-live-thought-item={item.status}
                className="flex items-start gap-1.5 text-ink"
              >
                <span aria-hidden="true" className="mt-1.5 h-1 w-1 shrink-0 rounded-full bg-accent/65" />
                <span className="min-w-0 whitespace-pre-wrap [overflow-wrap:anywhere]">{item.text}</span>
              </p>
            )
          }
          if (item.status === 'error') {
            return (
              <p
                key={item.id}
                data-anti-live-thought-item="error"
                className="flex items-start gap-1.5 text-[11px] text-ink-faint"
              >
                <span aria-hidden="true" className="mt-1.5 h-1 w-1 shrink-0 rounded-full bg-line" />
                <span className="min-w-0 truncate">{item.rawText}</span>
              </p>
            )
          }
          return (
            <p
              key={item.id}
              data-anti-live-thought-item={item.status}
              className="flex items-center gap-1.5 text-[11px] text-ink-faint"
            >
              <span aria-hidden="true" className="h-1 w-1 shrink-0 animate-pulse rounded-full bg-accent/55" />
              <span>{item.status === 'streaming' ? '正在精简提炼…' : '等待翻译队列…'}</span>
            </p>
          )
        })}
        {renderedItems.length === 0 && hasActiveThought && (
          <p data-anti-live-thought-pending className="flex items-center gap-1.5 text-[11px] text-ink-faint">
            <span aria-hidden="true" className="h-1 w-1 shrink-0 animate-pulse rounded-full bg-accent/55" />
            <span>思考中，摘要即将输出…</span>
          </p>
        )}
      </div>
    </section>
  )
}
