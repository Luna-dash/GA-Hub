import { useEffect, useMemo, useState } from 'react'
import { ChevronDown, Languages, RotateCw } from 'lucide-react'
import clsx from 'clsx'
import {
  needsThoughtTranslation,
  splitThoughtParagraphs,
  translationCacheKey,
  useThoughtTranslationStore,
  type ThoughtDisplayMode,
} from '@/stores/thoughtTranslationStore'

const MODE_OPTIONS: Array<{ value: ThoughtDisplayMode; label: string; title: string }> = [
  { value: 'summary', label: '精简译文', title: '将大段英文思考压缩提炼为精简中文，可按需展开原文' },
  { value: 'bilingual', label: '双语对照', title: '逐段展示英文思考与中文沉浸式对照翻译' },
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
}: {
  description: string
  active: boolean
}) {
  const paragraphs = useMemo(() => splitThoughtParagraphs(description), [description])
  const translatable = useMemo(() => needsThoughtTranslation(description), [description])
  const mode = useThoughtTranslationStore((state) => state.mode)
  const ensureTranslation = useThoughtTranslationStore((state) => state.ensureTranslation)
  const cacheKey = translatable && mode !== 'original' ? translationCacheKey(mode, description) : null
  const entry = useThoughtTranslationStore((state) => (cacheKey ? state.entries[cacheKey] : undefined))
  const [rawExpanded, setRawExpanded] = useState(false)

  useEffect(() => {
    setRawExpanded(false)
  }, [description])

  useEffect(() => {
    if (!translatable || active || mode === 'original') return
    ensureTranslation(description, mode)
  }, [active, description, ensureTranslation, mode, translatable])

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
          思考生成中，完成后将自动译为{mode === 'summary' ? '精简中文' : '双语对照'}…
        </p>
      </div>
    )
  }

  if (mode === 'summary') {
    const summaryParagraphs = entry?.summaryText ? splitThoughtParagraphs(entry.summaryText) : []
    const isStreaming = entry?.status === 'streaming'
    const isError = entry?.status === 'error'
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

  // mode === 'bilingual'
  const translatedList = entry?.paragraphs ?? []
  const isStreaming = entry?.status === 'streaming'
  const isError = entry?.status === 'error'

  return (
    <div data-step-description data-thought-view="bilingual" className="mt-1 space-y-2 leading-snug text-ink">
      {paragraphs.map((paragraph, idx) => {
        const translated = translatedList[idx]?.trim() ?? ''
        return (
          <div key={idx} data-thought-bilingual-pair={idx} className="space-y-1">
            <p className="whitespace-pre-wrap text-ink-muted">{paragraph}</p>
            {translated ? (
              <p
                data-thought-bilingual-zh={idx}
                className="whitespace-pre-wrap border-l-2 border-accent/45 pl-2 text-ink"
              >
                {translated}
              </p>
            ) : isStreaming ? (
              <p className="border-l-2 border-line/60 pl-2 text-[11px] text-ink-faint">
                翻译中…
              </p>
            ) : null}
          </div>
        )
      })}
      {isError && (
        <div data-thought-error className="flex flex-wrap items-center gap-2 text-[11px] text-ink-faint">
          <span>部分或全部段落翻译失败{entry?.errorMessage ? `（${entry.errorMessage}）` : ''}</span>
          <button
            type="button"
            data-thought-retry
            onClick={() => ensureTranslation(description, 'bilingual', true)}
            className="ga-btn-link inline-flex items-center gap-1 text-[11px] text-accent"
          >
            <RotateCw size={10} aria-hidden="true" />
            <span>重试</span>
          </button>
        </div>
      )}
    </div>
  )
}
