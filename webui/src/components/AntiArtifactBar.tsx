import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Check, Copy, ExternalLink, FileText, Minimize2, RefreshCw } from 'lucide-react'
import clsx from 'clsx'
import { antiApi, api, type AntiArtifactContent, type AntiArtifactItem } from '@/api/client'
import { CloseIconButton } from '@/components/ActionIcons'
import { MarkdownView } from '@/components/MarkdownView'
import { ModalOverlay } from '@/components/ModalOverlay'
import { toast } from '@/stores/toastStore'
import { errorMessageFromError } from '@/utils/sessionUi'

export interface AntiArtifactBarProps {
  sessionId: string
  artifacts: AntiArtifactItem[]
  embedded?: boolean
  modalOnly?: boolean
  onMinimize?: () => void
  /** Controlled modal open trigger from compact chip strip. */
  externalOpenItem?: AntiArtifactItem | null
  onExternalOpenHandled?: () => void
}

export function AntiArtifactBar({
  sessionId,
  artifacts,
  embedded = false,
  modalOnly = false,
  onMinimize,
  externalOpenItem = null,
  onExternalOpenHandled,
}: AntiArtifactBarProps) {
  const [selectedName, setSelectedName] = useState<string | null>(null)
  const [loaded, setLoaded] = useState<AntiArtifactContent | null>(null)
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [copied, setCopied] = useState(false)
  const titleId = useId()
  const reqSeqRef = useRef(0)
  const abortRef = useRef<AbortController | null>(null)

  const closePreview = useCallback(() => {
    abortRef.current?.abort()
    abortRef.current = null
    reqSeqRef.current += 1
    setSelectedName(null)
    setLoading(false)
  }, [])

  const loadArtifact = useCallback(async (name: string) => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    const seq = ++reqSeqRef.current
    setSelectedName(name)
    setLoaded(null)
    setLoadError(null)
    setLoading(true)
    setCopied(false)
    try {
      const res = await antiApi.readArtifact(sessionId, name, controller.signal)
      if (reqSeqRef.current !== seq) return
      setLoaded(res)
    } catch (error) {
      if (controller.signal.aborted || reqSeqRef.current !== seq) return
      setLoadError(errorMessageFromError(error, '无法读取产物内容'))
    } finally {
      if (reqSeqRef.current === seq) {
        setLoading(false)
      }
    }
  }, [sessionId])

  useEffect(() => {
    closePreview()
  }, [sessionId, closePreview])

  useEffect(() => () => {
    abortRef.current?.abort()
  }, [])

  useEffect(() => {
    if (externalOpenItem) {
      void loadArtifact(externalOpenItem.name)
      onExternalOpenHandled?.()
    }
  }, [externalOpenItem, loadArtifact, onExternalOpenHandled])

  const revealLocal = async (path: string) => {
    try {
      await api.revealFile(path, 'open')
    } catch (error) {
      toast.error(errorMessageFromError(error, '打开本地文件失败'))
    }
  }

  const copyMarkdown = async () => {
    if (!loaded?.content) return
    try {
      await navigator.clipboard.writeText(loaded.content)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    } catch {
      toast.error('复制失败，请手动选中复制')
    }
  }

  const hasArtifacts = Boolean(artifacts && artifacts.length > 0)
  if (!hasArtifacts && !selectedName) return null

  return (
    <>
      {hasArtifacts && !modalOnly && (
        <div
          data-anti-artifact-bar
          role="region"
          aria-label="会话产物"
          className={clsx(
            'flex w-full flex-wrap items-center justify-between gap-1.5 rounded-xl border border-line/70 bg-bg-card/90 px-3 py-1.5 text-xs',
            !embedded && 'mx-auto mb-1.5 max-w-4xl',
          )}
        >
          <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
            <span className="inline-flex shrink-0 items-center gap-1 text-[11px] font-medium text-ink-muted">
              <FileText size={12} className="text-accent" aria-hidden="true" />
              <span>产物</span>
            </span>
            {artifacts.map((item) => (
              <button
                key={item.name}
                type="button"
                data-anti-artifact-pill={item.name}
                onClick={() => { void loadArtifact(item.name) }}
                className="inline-flex max-w-[220px] items-center gap-1 rounded-md border border-line/75 bg-bg-soft px-2 py-0.5 text-[11px] font-medium text-ink transition-colors hover:border-accent/45 hover:bg-accent-soft/35"
                title={item.path}
              >
                <span className="truncate">{item.name}</span>
              </button>
            ))}
          </div>
          {onMinimize && (
            <button
              type="button"
              data-anti-dock-minimize="artifacts"
              className="ga-btn-icon h-6 w-6 shrink-0 rounded-md text-ink-muted hover:text-ink"
              title="最小化会话产物栏"
              aria-label="最小化会话产物栏"
              onClick={onMinimize}
            >
              <Minimize2 size={12} aria-hidden="true" />
            </button>
          )}
        </div>
      )}

      {selectedName && createPortal(
        <ModalOverlay
          onClose={closePreview}
          labelledBy={titleId}
          panelClassName="flex max-h-[82vh] w-full max-w-3xl flex-col overflow-hidden rounded-2xl bg-bg-card"
        >
          <div data-anti-artifact-modal className="flex min-h-0 flex-1 flex-col overflow-hidden">
            <div className="flex items-center justify-between gap-2 border-b border-line/70 px-4 py-2.5">
              <div className="flex min-w-0 items-center gap-2">
                <FileText size={15} className="shrink-0 text-accent" aria-hidden="true" />
                <span id={titleId} className="truncate text-sm font-semibold text-ink">{selectedName}</span>
                {loaded?.truncated && (
                  <span className="shrink-0 rounded bg-status-warning-soft px-1.5 py-0.5 text-[10px] text-status-warning">
                    已截断预览
                  </span>
                )}
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                <button
                  type="button"
                  className="ga-btn-sm inline-flex items-center gap-1"
                  disabled={loading}
                  title="重新加载产物内容"
                  onClick={() => { void loadArtifact(selectedName) }}
                >
                  <RefreshCw size={12} className={loading ? 'animate-spin' : undefined} aria-hidden="true" />
                  <span>刷新</span>
                </button>
                {loaded?.content && (
                  <button
                    type="button"
                    className="ga-btn-sm inline-flex items-center gap-1"
                    onClick={() => { void copyMarkdown() }}
                  >
                    {copied
                      ? <Check size={12} className="text-status-success" aria-hidden="true" />
                      : <Copy size={12} aria-hidden="true" />}
                    <span>{copied ? '已复制' : '复制 Markdown'}</span>
                  </button>
                )}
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
                  title="关闭 (Esc)"
                  variant="compact"
                  onClick={closePreview}
                />
              </div>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4 text-sm">
              {loading && <p className="text-xs text-ink-muted">正在加载产物内容…</p>}
              {loadError && <p role="alert" className="text-xs text-status-danger">{loadError}</p>}
              {loaded && <MarkdownView mode="auto" cache={false}>{loaded.content}</MarkdownView>}
            </div>
          </div>
        </ModalOverlay>,
        document.body,
      )}
    </>
  )
}
