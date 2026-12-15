import type { CSSProperties } from 'react'
import type { FontRole } from '@/api/client'
import { computeFontWeightCssVars, type PreviewFontSpec } from '@/utils/fontLoader'

export interface FontPreviewCanvasProps {
  roleTab: FontRole
  previewByRole: Record<FontRole, string>
  activeByRole: Record<FontRole, string>
  previewInstalled: boolean
  previewLoadingRole: FontRole | null
  previewError: string | null
  draftBodyWeight: number
  draftBoldWeight: number
  composedPreview: PreviewFontSpec
  anyDownloading: boolean
  busyOrLocked: boolean
  shortNameById: (id: string) => string
  onResetAll: () => void
  onActivate: (packId: string, role?: FontRole) => void
  onDownload: (packId: string) => void
}

const CHROME_RESET_STYLE = {
  '--ga-body-weight': '400',
  '--ga-medium-weight': '500',
  '--ga-bold-weight': '600',
  '--ga-static-body-stroke': '0px',
  '--ga-static-medium-stroke': '0px',
  '--ga-static-bold-stroke': '0px',
} as CSSProperties

export function FontPreviewCanvas({
  roleTab,
  previewByRole,
  activeByRole,
  previewInstalled,
  previewLoadingRole,
  previewError,
  draftBodyWeight,
  draftBoldWeight,
  composedPreview,
  anyDownloading,
  busyOrLocked,
  shortNameById,
  onResetAll,
  onActivate,
  onDownload,
}: FontPreviewCanvasProps) {
  const currentTabPreviewId = previewByRole[roleTab]
  const currentTabActiveId = activeByRole[roleTab]
  const previewIsModified =
    previewByRole.cjk !== activeByRole.cjk ||
    previewByRole.latin !== activeByRole.latin ||
    previewByRole.mono !== activeByRole.mono

  const previewVars = computeFontWeightCssVars({
    mode: composedPreview.mode,
    bodyWeight: draftBodyWeight,
    boldWeight: draftBoldWeight,
  })
  const previewMediumWeight = Number(previewVars['--ga-medium-weight']) || 500
  const previewCanvasStyle = {
    ...previewVars,
    '--ga-font-sans': composedPreview.sansFamily,
    '--ga-font-mono': composedPreview.monoFamily,
  } as CSSProperties

  return (
    <section
      aria-label="字体效果展示"
      data-font-preview-canvas={currentTabPreviewId}
      data-preview-cjk={previewByRole.cjk}
      data-preview-latin={previewByRole.latin}
      data-preview-mono={previewByRole.mono}
      data-preview-font-pack={composedPreview.mode}
      style={previewCanvasStyle}
      className="ga-paper-canvas rounded-xl border border-line/80 p-3.5 space-y-2.5"
    >
      <div
        style={CHROME_RESET_STYLE}
        className="flex h-7 items-center justify-between gap-2 text-[11px]"
      >
        <div className="flex min-w-0 flex-1 items-center gap-2 overflow-hidden">
          <span className="shrink-0 rounded-md bg-bg-soft px-1.5 py-0.5 text-[10px] font-medium leading-none text-ink-muted ring-1 ring-line/45">
            会话区方案
          </span>
          {!previewIsModified ? (
            <span className="shrink-0 rounded-md bg-status-success-soft border border-status-success-line px-1.5 py-0.5 text-[10px] font-medium leading-none text-status-success">
              当前生效中
            </span>
          ) : (
            <span className="shrink-0 rounded-md bg-accent-soft/70 border border-accent/40 px-1.5 py-0.5 text-[10px] font-medium leading-none text-accent">
              试看中 · 尚未应用到全局
            </span>
          )}
          <span
            className="min-w-0 truncate text-ink-muted"
            title={`中文 ${shortNameById(previewByRole.cjk)} · 英文 ${shortNameById(previewByRole.latin)} · 代码 ${shortNameById(previewByRole.mono)}`}
          >
            中 {shortNameById(previewByRole.cjk)} · 英 {shortNameById(previewByRole.latin)} · 码 {shortNameById(previewByRole.mono)}
          </span>
          {previewLoadingRole && (
            <span className="shrink-0 text-[10px] text-status-info">加载切片中…</span>
          )}
        </div>

        <div className="flex h-7 shrink-0 items-center gap-1.5">
          {previewIsModified && (
            <>
              <button
                type="button"
                onClick={onResetAll}
                className="ga-btn-sm px-2 py-0.5 text-[11px]"
              >
                回到当前字体
              </button>
              {currentTabPreviewId !== currentTabActiveId && (
                currentTabPreviewId === 'system' ? (
                  <button
                    type="button"
                    disabled={busyOrLocked}
                    onClick={() => onActivate('system', roleTab)}
                    className="ga-btn-sm-primary px-2.5 py-0.5 text-[11px]"
                  >
                    应用系统默认
                  </button>
                ) : previewInstalled ? (
                  <button
                    type="button"
                    disabled={anyDownloading || busyOrLocked}
                    onClick={() => onActivate(currentTabPreviewId, roleTab)}
                    className="ga-btn-sm-primary px-2.5 py-0.5 text-[11px]"
                  >
                    应用此字体
                  </button>
                ) : (
                  <button
                    type="button"
                    disabled={anyDownloading || busyOrLocked}
                    onClick={() => onDownload(currentTabPreviewId)}
                    className="ga-btn-sm-primary px-2.5 py-0.5 text-[11px]"
                  >
                    下载并应用
                  </button>
                )
              )}
            </>
          )}
        </div>
      </div>

      {previewError && (
        <div className="rounded-md border border-status-warning-line bg-status-warning-soft px-2.5 py-1.5 text-[11px] text-status-warning">
          预览字体切片加载失败（{previewError}），暂时以回退字体展示；仍可直接下载安装。
        </div>
      )}

      <div
        data-font-preview-sample
        className="rounded-lg border border-line/70 bg-bg-card px-3.5 py-2.5 space-y-1.5 text-ink"
      >
        <div className="flex h-6 items-center overflow-hidden text-sm leading-6">
          <p className="m-0 whitespace-nowrap truncate">
            汉字阅读质感与 Western Typography 混排对照（Gyra 2026）
          </p>
        </div>
        <div className="flex h-6 items-center gap-3 overflow-hidden whitespace-nowrap text-xs leading-6 tabular-nums">
          <span>正文 Regular ({draftBodyWeight})</span>
          <span className="text-ink-faint">·</span>
          <span className="font-medium">次标题 Medium ({previewMediumWeight})</span>
          <span className="text-ink-faint">·</span>
          <strong>粗体 Bold ({draftBoldWeight})</strong>
          <span className="text-ink-faint">·</span>
          <span className="italic text-ink-muted">Italic 斜体</span>
        </div>
        <div className="flex h-7 items-center overflow-hidden whitespace-nowrap text-xs leading-6">
          <code className="font-mono text-[11px] px-2 py-0.5 rounded bg-bg-soft border border-line/70 tabular-nums">
            0123456789 · fn preview(a, b) =&gt; a !== b
          </code>
        </div>
      </div>
    </section>
  )
}
