import { Check, Download, Trash2 } from 'lucide-react'
import type { FontPackInfo, FontRole } from '@/api/client'
import { buildCardSpecimenFontFamily } from '@/utils/fontLoader'

export function formatMegabytes(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B'
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

export function packRole(pack: FontPackInfo): FontRole {
  if (pack.role === 'latin' || pack.role === 'mono') return pack.role
  return pack.mode === 'latin-enhanced' ? 'latin' : 'cjk'
}

type FontPackCardBase = {
  roleTab: FontRole
  isPreviewing: boolean
  isActiveInSlot: boolean
  anyDownloading: boolean
  busyOrLocked: boolean
  busyId: string | null
  onSelectPreview: () => void
  onActivate: () => void
}

export type FontPackCardProps =
  | (FontPackCardBase & {
      kind: 'system'
      title: string
      summary: string
    })
  | (FontPackCardBase & {
      kind: 'pack'
      pack: FontPackInfo
      specimenFamily: string | null
      isDownloading: boolean
      onDownload: () => void
      onDelete: () => void
    })

export function FontPackCard(props: FontPackCardProps) {
  const { roleTab, isPreviewing, isActiveInSlot, anyDownloading, busyOrLocked, busyId, onSelectPreview, onActivate } = props
  const cardId = props.kind === 'system' ? 'system' : props.pack.id
  const title = props.kind === 'system' ? props.title : props.pack.name
  const summary = props.kind === 'system' ? props.summary : props.pack.summary
  const role = props.kind === 'system' ? roleTab : packRole(props.pack)
  const cardFontFamily = buildCardSpecimenFontFamily(
    role,
    props.kind === 'system' ? null : props.specimenFamily,
  )

  return (
    <div
      data-font-card={cardId}
      className={`rounded-xl border p-3 flex flex-wrap items-center justify-between gap-3 transition-colors ${
        isPreviewing
          ? 'border-accent bg-accent-soft/35 ring-1 ring-accent/30'
          : isActiveInSlot
            ? 'border-accent/55 bg-accent-soft/20'
            : 'border-line/45 bg-bg-soft/55 hover:border-accent/45'
      }`}
    >
      <button
        type="button"
        aria-pressed={isPreviewing}
        onClick={onSelectPreview}
        className="min-w-0 flex-1 space-y-1 text-left focus-visible:outline-none"
      >
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium text-ink">{title}</span>
          {props.kind === 'system' ? (
            <span className="rounded-md bg-bg-card px-1.5 py-0.5 text-[11px] text-ink-muted ring-1 ring-line/45">
              零下载
            </span>
          ) : (
            <>
              {props.pack.variable && (
                <span className="rounded-md bg-accent-soft/80 border border-accent/35 px-1.5 py-0.5 text-[11px] font-medium text-accent">
                  无级字重 {props.pack.weight_range || '100 900'}
                </span>
              )}
              {!props.pack.variable && props.pack.category && (
                <span className="rounded-md bg-bg-card px-1.5 py-0.5 text-[11px] text-ink-muted ring-1 ring-line/45">
                  {props.pack.category}
                </span>
              )}
              <span className="rounded-md bg-bg-card px-1.5 py-0.5 text-[11px] text-ink-muted ring-1 ring-line/45">
                {props.pack.license}
              </span>
              <span className="text-[11px] font-mono tabular-nums text-ink-faint">
                {props.pack.installed
                  ? `已下载 ${formatMegabytes(props.pack.installed_bytes)}`
                  : `约 ${formatMegabytes(props.pack.approx_bytes)}`}
              </span>
            </>
          )}
          {isActiveInSlot && (
            <span className="rounded-md bg-status-success-soft border border-status-success-line px-1.5 py-0.5 text-[11px] font-medium text-status-success">
              使用中
            </span>
          )}
          {isPreviewing && !isActiveInSlot && (
            <span className="inline-flex items-center gap-1 rounded-md bg-accent text-[var(--c-accent-fg)] px-1.5 py-0.5 text-[11px] font-medium">
              <Check className="h-3 w-3" aria-hidden="true" />
              <span>预览中</span>
            </span>
          )}
        </div>

        {summary && (
          <p
            data-font-card-summary={cardId}
            {...(props.kind === 'pack'
              ? { 'data-card-specimen-loaded': props.specimenFamily ? 'true' : 'false' }
              : {})}
            style={{
              fontFamily: cardFontFamily,
              fontWeight: 400,
              WebkitTextStroke: '0px',
            }}
            className="text-[13px] leading-5 text-ink/85"
          >
            {summary}
          </p>
        )}
      </button>

      <div className="flex shrink-0 items-center gap-2">
        {props.kind === 'system' ? (
          !isActiveInSlot && (
            <button
              type="button"
              disabled={busyOrLocked}
              onClick={onActivate}
              className="ga-btn-sm-primary"
            >
              {busyId === `activate:system:${roleTab}` ? '启用中…' : '启用'}
            </button>
          )
        ) : !props.pack.installed ? (
          <button
            type="button"
            disabled={anyDownloading || busyOrLocked}
            onClick={props.onDownload}
            className="ga-btn-sm-primary"
          >
            <Download className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{props.isDownloading ? '下载中…' : '下载并启用'}</span>
          </button>
        ) : (
          <>
            {!isActiveInSlot && (
              <button
                type="button"
                disabled={anyDownloading || busyOrLocked}
                onClick={onActivate}
                className="ga-btn-sm-primary"
              >
                {busyId === `activate:${props.pack.id}:${roleTab}` ? '启用中…' : '启用'}
              </button>
            )}
            {props.pack.removable && (
              <button
                type="button"
                disabled={anyDownloading || busyOrLocked}
                onClick={props.onDelete}
                title="删除已下载字体文件"
                className="ga-btn-sm-danger"
              >
                <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{busyId === `delete:${props.pack.id}` ? '移除中…' : '移除'}</span>
              </button>
            )}
          </>
        )}
      </div>
    </div>
  )
}
