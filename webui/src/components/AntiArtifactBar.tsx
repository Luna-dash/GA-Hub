import { useState } from 'react'
import { createPortal } from 'react-dom'
import { ExternalLink, FileText } from 'lucide-react'
import { antiApi, api, type AntiArtifactContent, type AntiArtifactItem } from '@/api/client'
import { CloseIconButton } from '@/components/ActionIcons'
import { MarkdownView } from '@/components/MarkdownView'
import { Z_LAYERS } from '@/config/zLayers'
import { toast } from '@/stores/toastStore'
import { errorMessageFromError } from '@/utils/sessionUi'

export interface AntiArtifactBarProps {
  sessionId: string
  artifacts: AntiArtifactItem[]
}

export function AntiArtifactBar({ sessionId, artifacts }: AntiArtifactBarProps) {
  const [selectedName, setSelectedName] = useState<string | null>(null)
  const [loaded, setLoaded] = useState<AntiArtifactContent | null>(null)
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)

  if (!artifacts || artifacts.length === 0) return null

  const openArtifact = async (item: AntiArtifactItem) => {
    setSelectedName(item.name)
    setLoaded(null)
    setLoadError(null)
    setLoading(true)
    try {
      const res = await antiApi.readArtifact(sessionId, item.name)
      setLoaded(res)
    } catch (error) {
      setLoadError(errorMessageFromError(error, '无法读取产物内容'))
    } finally {
      setLoading(false)
    }
  }

  const revealLocal = async (path: string) => {
    try {
      await api.revealFile(path, 'open')
    } catch (error) {
      toast.error(errorMessageFromError(error, '打开本地文件失败'))
    }
  }

  return (
    <>
      <div
        data-anti-artifact-bar
        role="region"
        aria-label="会话产物"
        className="mx-auto mb-1.5 flex w-full max-w-4xl flex-wrap items-center gap-1.5 rounded-lg border border-line/70 bg-bg-card/85 px-3 py-1.5 text-xs"
      >
        <span className="inline-flex shrink-0 items-center gap-1 text-[11px] font-medium text-ink-muted">
          <FileText size={12} className="text-accent" aria-hidden="true" />
          <span>产物</span>
        </span>
        {artifacts.map((item) => (
          <button
            key={item.name}
            type="button"
            data-anti-artifact-pill={item.name}
            onClick={() => { void openArtifact(item) }}
            className="inline-flex max-w-[220px] items-center gap-1 rounded-md border border-line/75 bg-bg-soft px-2 py-0.5 text-[11px] font-medium text-ink transition-colors hover:border-accent/45 hover:bg-accent-soft/35"
            title={item.path}
          >
            <span className="truncate">{item.name}</span>
          </button>
        ))}
      </div>

      {selectedName && createPortal(
        <div
          data-anti-artifact-modal
          role="dialog"
          aria-modal="true"
          aria-label={`产物预览：${selectedName}`}
          style={{ zIndex: Z_LAYERS.modal }}
          className="fixed inset-0 flex items-center justify-center bg-black/45 p-4 backdrop-blur-[1px]"
          onClick={(e) => {
            if (e.target === e.currentTarget) setSelectedName(null)
          }}
        >
          <div className="flex max-h-[82vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl border border-line bg-bg-card shadow-2xl">
            <div className="flex items-center justify-between gap-2 border-b border-line/70 px-4 py-2.5">
              <div className="flex min-w-0 items-center gap-2">
                <FileText size={15} className="shrink-0 text-accent" aria-hidden="true" />
                <span className="truncate text-sm font-semibold text-ink">{selectedName}</span>
                {loaded?.truncated && (
                  <span className="shrink-0 rounded bg-status-warning-soft px-1.5 py-0.5 text-[10px] text-status-warning">
                    已截断预览
                  </span>
                )}
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                {loaded?.path && (
                  <button
                    type="button"
                    className="ga-btn-sm inline-flex items-center gap-1"
                    onClick={() => { void revealLocal(loaded.path) }}
                  >
                    <ExternalLink size={12} aria-hidden="true" />
                    <span>本地打开</span>
                  </button>
                )}
                <CloseIconButton
                  label="关闭产物预览"
                  title="关闭"
                  variant="compact"
                  onClick={() => setSelectedName(null)}
                />
              </div>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4 text-sm">
              {loading && <p className="text-xs text-ink-muted">正在加载产物内容…</p>}
              {loadError && <p role="alert" className="text-xs text-status-danger">{loadError}</p>}
              {loaded && <MarkdownView mode="auto" cache={false}>{loaded.content}</MarkdownView>}
            </div>
          </div>
        </div>,
        document.body,
      )}
    </>
  )
}
