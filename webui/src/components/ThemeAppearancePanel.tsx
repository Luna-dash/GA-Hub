import { useEffect, useState } from 'react'
import { Check } from 'lucide-react'
import clsx from 'clsx'
import { RotateCcw } from '@/components/ActionIcons'
import { UI_SETTINGS_HYDRATED_EVENT } from '@/stores/uiSettingsStore'
import {
  DEFAULT_PAPER_TEXTURE,
  DEFAULT_UI_THEME,
  getPaperTexture,
  getUiTheme,
  PAPER_TEXTURE_OPTIONS,
  setPaperTexture,
  setUiTheme,
  UI_THEME_CHANGED_EVENT,
  UI_THEME_PRESETS,
  type PaperTextureId,
  type UiThemeId,
} from '@/utils/themeAppearance'

export function ThemeAppearancePanel() {
  const [theme, setThemeState] = useState<UiThemeId>(getUiTheme)
  const [paperTexture, setPaperTextureState] = useState<PaperTextureId>(getPaperTexture)

  useEffect(() => {
    const sync = () => {
      setThemeState(getUiTheme())
      setPaperTextureState(getPaperTexture())
    }
    window.addEventListener(UI_THEME_CHANGED_EVENT, sync)
    window.addEventListener(UI_SETTINGS_HYDRATED_EVENT, sync)
    return () => {
      window.removeEventListener(UI_THEME_CHANGED_EVENT, sync)
      window.removeEventListener(UI_SETTINGS_HYDRATED_EVENT, sync)
    }
  }, [])

  const isDefault = theme === DEFAULT_UI_THEME && paperTexture === DEFAULT_PAPER_TEXTURE

  const handleSelectTheme = (id: UiThemeId) => {
    setThemeState(setUiTheme(id))
  }

  const handleSelectTexture = (id: PaperTextureId) => {
    setPaperTextureState(setPaperTexture(id))
  }

  const handleReset = () => {
    setThemeState(setUiTheme(DEFAULT_UI_THEME))
    setPaperTextureState(setPaperTexture(DEFAULT_PAPER_TEXTURE))
  }

  return (
    <div className="ga-paper-card p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-sm font-semibold text-ink">主题风格</div>
        <button
          type="button"
          onClick={handleReset}
          disabled={isDefault}
          className="ga-btn-sm shrink-0"
        >
          <RotateCcw className="h-3 w-3" aria-hidden="true" />
          <span>恢复默认</span>
        </button>
      </div>

      <div className="grid grid-cols-2 lg:grid-cols-3 gap-2">
        {UI_THEME_PRESETS.map((preset) => {
          const selected = preset.id === theme
          return (
            <button
              key={preset.id}
              type="button"
              data-theme-option={preset.id}
              aria-pressed={selected}
              title={preset.description}
              onClick={() => handleSelectTheme(preset.id)}
              className={clsx(
                'flex flex-col gap-1.5 rounded-lg border px-2.5 py-2 text-left transition-all',
                selected
                  ? 'border-accent bg-accent-soft/45 ring-1 ring-accent/35 shadow-sm'
                  : 'border-line/75 bg-bg-soft/45 hover:border-accent/55 hover:bg-bg-soft/80',
              )}
            >
              <div className="flex items-center justify-between gap-1.5">
                <div className="inline-flex items-center gap-1" aria-hidden="true">
                  {[
                    preset.swatches.canvas,
                    preset.swatches.card,
                    preset.swatches.userBubble,
                    preset.swatches.accent,
                  ].map((color, index) => (
                    <span
                      key={index}
                      className="h-3 w-3 rounded-full border border-line/80"
                      style={{ backgroundColor: color }}
                    />
                  ))}
                </div>
                <span
                  className={clsx(
                    'inline-flex items-center gap-0.5 rounded-full px-1.5 py-0.5 text-[10px] font-medium leading-none shrink-0',
                    selected ? 'bg-accent text-[var(--c-accent-fg)]' : 'bg-bg-card text-ink-muted border border-line/60',
                  )}
                >
                  {selected && <Check size={10} aria-hidden="true" />}
                  <span>{preset.tag}</span>
                </span>
              </div>
              <div className="truncate text-xs font-semibold text-ink">{preset.name}</div>
            </button>
          )
        })}
      </div>

      <div className="space-y-1.5 border-t border-line/45 pt-2.5">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div className="text-xs font-semibold text-ink">纸面纹理</div>
          {theme === 'dark-forest' && (
            <span className="text-[11px] text-ink-faint">
              深色主题下自动关闭浅色纸纹
            </span>
          )}
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
          {PAPER_TEXTURE_OPTIONS.map((option) => {
            const selected = option.id === paperTexture
            return (
              <button
                key={option.id}
                type="button"
                data-texture-option={option.id}
                aria-pressed={selected}
                title={option.description}
                onClick={() => handleSelectTexture(option.id)}
                className={clsx(
                  'flex items-center justify-between gap-2 rounded-lg border px-2.5 py-2 text-left transition-all',
                  selected
                    ? 'border-accent bg-accent-soft/45 ring-1 ring-accent/35 shadow-sm'
                    : 'border-line/75 bg-bg-soft/45 hover:border-accent/55 hover:bg-bg-soft/80',
                )}
              >
                <span className="truncate text-xs font-medium text-ink">{option.name}</span>
                <span
                  className={clsx(
                    'inline-flex items-center gap-0.5 rounded-full px-1.5 py-0.5 text-[10px] font-medium leading-none shrink-0',
                    selected ? 'bg-accent text-[var(--c-accent-fg)]' : 'bg-bg-card text-ink-muted border border-line/60',
                  )}
                >
                  {selected && <Check size={10} aria-hidden="true" />}
                  <span>{option.tag}</span>
                </span>
              </button>
            )
          })}
        </div>
      </div>

      <div className="ga-paper-canvas rounded-lg border border-line/75 p-2.5 space-y-1.5">
        <div className="flex items-center justify-between gap-2">
          <div className="rounded-md border px-2.5 py-1 text-xs leading-snug bg-[var(--c-user-bubble-bg)] text-[var(--c-user-bubble-fg)] border-[var(--c-user-bubble-border)]">
            帮我核对当前配色的可读性与对比度。
          </div>
          <span className="shrink-0 text-[10px] font-medium text-ink-faint">实时预览</span>
        </div>
        <div className="ga-surface-card rounded-md border border-line bg-bg-card px-2.5 py-1.5 text-xs text-ink flex flex-wrap items-center justify-between gap-2 shadow-sm">
          <div className="prose-chat min-w-0 leading-snug">
            正文墨色示例：<span className="path-link">styles/index.css</span> ·{' '}
            <code>themeAppearance</code>
          </div>
          <div className="flex shrink-0 items-center gap-1.5 text-[10px]">
            <span className="rounded border border-status-success-line bg-status-success-soft px-1.5 py-0.5 font-medium text-status-success">
              对比已优化
            </span>
            <span className="ga-btn-sm-primary pointer-events-none px-2 py-0.5 text-[10px]">主要动作</span>
          </div>
        </div>
      </div>
    </div>
  )
}
