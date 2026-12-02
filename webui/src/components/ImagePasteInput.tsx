// Image-paste / drag-drop / file-picker enabled textarea.
//
// Desktop actions reference original paths; browser/blob inputs use /api/upload, exposing the
// resulting list of attachments via `value`/`onChange`. Parent passes the
// text input separately. Pressing Enter (without Shift, while not composing)
// triggers onSubmit.

import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import clsx from 'clsx'
import { LoaderCircle } from 'lucide-react'
import { CloseIconButton, ListPlus, Plus, RotateCw, SendHorizontal, X } from './ActionIcons'
import { ScheduleClockFace, scheduleClockButtonClass } from './ScheduleClockFace'
import { api } from '@/api/client'
import { AttachmentImage, isImageAttachment } from './AttachmentImage'
import type { PasteAttachment, UploadResult } from '@/api/types'
import { canReferenceLocalFiles, selectAttachmentPaths, clipboardAttachmentPaths, referenceAttachments } from '@/utils/desktop'
import { Z_LAYERS } from '@/config/zLayers'
import { useImeCompositionGuard } from '@/hooks/useImeCompositionGuard'
import { useOverlayRegistration } from '@/hooks/useOverlayRegistration'
import { hasActiveOverlay } from '@/utils/overlayStack'
import { errorMessageFromError } from '@/utils/sessionUi'
import {
  filterSlashCommands,
  handleSlashMenuKey,
  type SlashCommand,
} from '@/components/slashCommands'

export const MAX_ATTACHMENTS = 256
const ATTACHMENT_LIMIT_HINT = `一次最多添加${MAX_ATTACHMENTS}个附件，请移除多余附件后重试`

interface Props {
  text: string
  onText: (s: string) => void
  attachments: PasteAttachment[]
  onAttachments: (a: PasteAttachment[]) => void
  onSubmit: () => void
  onSchedule?: () => void
  onStop?: () => void
  stopActive?: boolean
  stopDisabled?: boolean
  stopTitle?: string
  stopState?: 'idle' | 'stopping' | 'force'
  activeSubmit?: {
    label: string
    title?: string
    icon?: 'send' | 'queue'
    /** Keyboard-only active submit (Enter / Ctrl+Enter) without rendering a composer button. */
    hideButton?: boolean
    disabled?: boolean
    onSubmit: () => void
    secondary?: {
      disabled?: boolean
      onSubmit: () => void
    }
  }
  submitLabel?: string
  submitAccessory?: ReactNode
  /** Session runtime used by /btw. Omit on non-session chat surfaces. */
  btwSessionId?: string
  onSlashCommand?: (command: Exclude<SlashCommand['name'], '/btw'>) => void
  slashAutocomplete?: {
    open: boolean
    itemCount: number
    activeIndex: number
    onActiveIndexChange: (index: number) => void
    onSelectIndex: (index: number) => void
    onClose: () => void
    ariaLabel?: string
    items?: readonly {
      name: string
      displayName?: string
      hint?: string | null
      description?: string | null
    }[]
    emptyMessage?: string
    footerHint?: string
  }
  placeholder?: string
  inputLabel?: string
  readOnly?: boolean
  maxLength?: number
  disabled?: boolean
  submitDisabled?: boolean
  /** Defaults to submitDisabled unless the caller permits scheduling while busy. */
  scheduleDisabled?: boolean
  acceptFiles?: boolean
  /** Auto-focus the textarea when mounted. Default true so chat-style
   *  surfaces (LiveChat reply box) start ready-to-type. */
  autoFocus?: boolean
}

interface PendingUpload {
  id: number
  file: File
  preview?: string
  controller?: AbortController
  error?: string
}

export function ImagePasteInput({
  text, onText, attachments, onAttachments, onSubmit, onSchedule, onStop, stopActive = false, stopDisabled, stopTitle, stopState = 'idle', activeSubmit, submitLabel, submitAccessory, btwSessionId, onSlashCommand, slashAutocomplete,
  placeholder = '输入消息，可粘贴/拖放图片或文件…',
  inputLabel, readOnly, maxLength, disabled, submitDisabled, scheduleDisabled = submitDisabled, acceptFiles = true, autoFocus = true,
}: Props) {
  const taRef = useRef<HTMLTextAreaElement>(null)
  const {
    onCompositionStart,
    onCompositionEnd,
    isImeEnterOrComposing,
  } = useImeCompositionGuard(80)
  const [dragOver, setDragOver] = useState(false)
  const [pendingUploads, setPendingUploads] = useState<PendingUpload[]>([])
  const pendingUploadsRef = useRef<PendingUpload[]>([])
  const nextUploadId = useRef(0)
  const [referenceBusy, setReferenceBusy] = useState(false)
  const [referenceError, setReferenceError] = useState<string>()
  const referenceBusyRef = useRef(false)
  const alive = useRef(true)
  const actionRef = useRef(0)
  const addPathsRef = useRef<(paths: string[]) => Promise<void>>(async () => { })
  const attachmentLocked = Boolean(disabled || readOnly)
  const attachmentsOverLimit = attachments.length + pendingUploads.length > MAX_ATTACHMENTS
  const attachmentsBlocked = pendingUploads.length > 0 || referenceBusy || attachmentsOverLimit
  const attachmentHint = attachmentsOverLimit ? ATTACHMENT_LIMIT_HINT : pendingUploads.some((item) => item.error)
    ? '请重试或移除上传失败的附件'
    : attachmentsBlocked ? '请等待附件上传完成' : undefined
  const [btwOpen, setBtwOpen] = useState(false)
  const [slashActiveIndex, setSlashActiveIndex] = useState(0)
  const [dismissedSlashText, setDismissedSlashText] = useState<string | null>(null)
  const slashCommands = onSlashCommand && dismissedSlashText !== text
    ? filterSlashCommands(text).filter((command) => command.name !== '/btw' || !!btwSessionId)
    : []
  const externalMenuOpen = Boolean(slashAutocomplete?.open && (slashAutocomplete.items || slashAutocomplete.emptyMessage))
  const menuList = externalMenuOpen
    ? (slashAutocomplete?.items ?? []).map((item) => ({
      name: item.name,
      displayName: item.displayName ?? item.name,
      hint: item.hint,
      description: item.description,
    }))
    : slashCommands.map((command) => ({
      name: command.name,
      displayName: command.name,
      hint: null as string | null,
      description: command.description,
    }))
  const menuOpen = externalMenuOpen || slashCommands.length > 0
  const menuActiveIndex = externalMenuOpen ? (slashAutocomplete?.activeIndex ?? 0) : slashActiveIndex
  const menuAriaLabel = externalMenuOpen ? (slashAutocomplete?.ariaLabel ?? '快捷命令') : '快捷命令'

  useEffect(() => {
    if (slashCommands.length > 0) {
      setSlashActiveIndex((prev) => (prev === 0 ? prev : 0))
    }
  }, [text, slashCommands.length])

  useEffect(() => {
    if (!btwSessionId) setBtwOpen(false)
  }, [btwSessionId])

  const selectSlashCommand = (command: SlashCommand) => {
    setDismissedSlashText(null)
    setSlashActiveIndex(0)
    if (command.name === '/btw') {
      if (!btwSessionId) return
      onText('')
      setBtwOpen(true)
    } else {
      onSlashCommand?.(command.name)
    }
  }

  // Auto-resize the main chat textarea before paint without forcing a full-document
  // height='auto' collapse/reflow on ordinary same-line keystrokes.
  const prevTextShapeRef = useRef({ length: 0, newlines: 0 })
  const appliedHeightRef = useRef<number | null>(null)
  const minHeightRef = useRef<number | null>(null)
  useLayoutEffect(() => {
    const el = taRef.current
    if (!el) return
    let newlines = 0
    for (let i = 0; i < text.length; i += 1) {
      if (text.charCodeAt(i) === 10) newlines += 1
    }
    const prev = prevTextShapeRef.current
    prevTextShapeRef.current = { length: text.length, newlines }

    if (text.length === 0) {
      if (appliedHeightRef.current !== null || el.style.height !== '') {
        el.style.height = ''
        appliedHeightRef.current = null
      }
      return
    }

    if (minHeightRef.current === null && el.clientHeight > 0) {
      minHeightRef.current = el.clientHeight
    }
    const baseHeight = minHeightRef.current ?? el.clientHeight
    const currentApplied = appliedHeightRef.current
    const maybeShrunk = text.length < prev.length || newlines < prev.newlines

    if (maybeShrunk && currentApplied !== null && currentApplied > baseHeight) {
      el.style.height = 'auto'
      const nextHeight = Math.min(el.scrollHeight, 240)
      if (nextHeight <= baseHeight && baseHeight > 0) {
        el.style.height = ''
        appliedHeightRef.current = null
      } else {
        el.style.height = `${nextHeight}px`
        appliedHeightRef.current = nextHeight
      }
      return
    }

    const neededHeight = Math.min(el.scrollHeight, 240)
    if (currentApplied === null) {
      if (neededHeight > baseHeight) {
        el.style.height = `${neededHeight}px`
        appliedHeightRef.current = neededHeight
      }
    } else if (neededHeight > currentApplied) {
      el.style.height = `${neededHeight}px`
      appliedHeightRef.current = neededHeight
    }
  }, [text])

  // Auto-focus on mount + every time we re-enable. Mount focus matters
  // when the user navigates to /chat — the WebView may not have
  // promoted the window to key yet, so we also retry once a frame later.
  // The disabled→false trigger covers the case where the agent finishes
  // streaming: the textarea unlocks, and we want the cursor back so the
  // user can keep typing without clicking.
  const wasDisabled = useRef(disabled)
  useEffect(() => {
    if (!autoFocus) return
    const canStealFocus = (target: HTMLTextAreaElement) => {
      if (hasActiveOverlay()) return false
      const active = document.activeElement
      if (active instanceof Element && active !== target) {
        if (active.matches('input, textarea, select, [contenteditable="true"]') || (active as HTMLElement).isContentEditable) {
          return false
        }
      }
      return true
    }
    const justReEnabled = wasDisabled.current && !disabled
    wasDisabled.current = !!disabled
    if (disabled) return
    const el = taRef.current
    if (!el || !canStealFocus(el)) return
    el.focus()
    // Initial mount + re-enable both deserve the rAF retry; cheap.
    const r = requestAnimationFrame(() => {
      if (canStealFocus(el)) el.focus()
    })
    if (justReEnabled) {
      // Place caret at the end so re-focus doesn't lose typing position.
      const len = el.value.length
      try { el.setSelectionRange(len, len) } catch { }
    }
    return () => cancelAnimationFrame(r)
  }, [disabled, autoFocus])

  // Keep a live mirror of `attachments` so concurrent / rapid-fire uploads
  // (e.g. paste then drop before React re-renders) accumulate onto the latest
  // list instead of a stale closure value — otherwise the second upload would
  // overwrite the first batch.
  const attachmentsRef = useRef(attachments)
  useEffect(() => { attachmentsRef.current = attachments }, [attachments])

  const updatePending = (items: PendingUpload[]) => {
    pendingUploadsRef.current = items
    setPendingUploads(items)
  }

  const releaseUpload = (item: PendingUpload) => {
    item.controller?.abort()
    if (item.preview) URL.revokeObjectURL(item.preview)
  }

  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
      actionRef.current++
      for (const item of pendingUploadsRef.current) {
        item.controller?.abort()
        if (item.preview) URL.revokeObjectURL(item.preview)
      }
      // Invalidate late completions even if the transport ignores abort.
      pendingUploadsRef.current = []
    }
  }, [])

  const removePending = (id: number) => {
    const item = pendingUploadsRef.current.find((entry) => entry.id === id)
    if (!item) return
    updatePending(pendingUploadsRef.current.filter((entry) => entry.id !== id))
    releaseUpload(item)
  }

  const removeAttachment = (id: string) => {
    if (attachmentLocked) return
    const next = attachmentsRef.current.filter((item) => item.file_id !== id)
    attachmentsRef.current = next
    onAttachments(next)
  }

  const activeUploads = useRef(new Set<number>())
  const runUpload = async (item: PendingUpload) => {
    if (activeUploads.current.size >= 2 || activeUploads.current.has(item.id)) return
    activeUploads.current.add(item.id)
    const controller = new AbortController()
    updatePending(pendingUploadsRef.current.map((entry) => entry.id === item.id
      ? { ...entry, controller, error: undefined } : entry))
    try {
      const result = await api.upload(item.file, { signal: controller.signal })
      if (controller.signal.aborted || !pendingUploadsRef.current.some((entry) => entry.id === item.id)) return
      const attachment: PasteAttachment = {
        ...result,
        source: 'managed_upload',
        ...(result.mime.startsWith('image/') ? { preview: result.url } : {}),
      }
      const next = [...attachmentsRef.current, attachment]
      attachmentsRef.current = next
      onAttachments(next)
      removePending(item.id)
    } catch (error) {
      if (controller.signal.aborted || !alive.current) return
      updatePending(pendingUploadsRef.current.map((entry) => entry.id === item.id
        ? { ...entry, controller: undefined, error: errorMessageFromError(error, '上传失败') } : entry))
    } finally {
      activeUploads.current.delete(item.id)
      if (alive.current) {
        for (const next of pendingUploadsRef.current) {
          if (!next.controller && !next.error) void runUpload(next)
        }
      }
    }
  }

  // Include pending/failed uploads; refs close same-tick event races.
  const capacityExceeded = (additional: number) =>
    attachmentsRef.current.length + pendingUploadsRef.current.length + additional > MAX_ATTACHMENTS

  const upload = (files: File[]) => {
    if (attachmentLocked || !acceptFiles || !files.length) return
    if (capacityExceeded(files.length)) {
      setReferenceError(ATTACHMENT_LIMIT_HINT)
      return
    }
    setReferenceError(undefined)
    const added = files.map((file) => ({
      id: ++nextUploadId.current,
      file,
      preview: file.type.startsWith('image/') ? URL.createObjectURL(file) : undefined,
    }))
    updatePending([...pendingUploadsRef.current, ...added])
    for (const item of added) void runUpload(item)
  }

  const withReference = async (action: () => Promise<void>) => {
    if (attachmentLocked || !acceptFiles || referenceBusyRef.current) return
    referenceBusyRef.current = true
    setReferenceBusy(true)
    setReferenceError(undefined)
    try { await action() } catch (e) {
      if (alive.current) setReferenceError(errorMessageFromError(e, '文件引用失败'))
    } finally {
      referenceBusyRef.current = false
      if (alive.current) setReferenceBusy(false)
    }
  }
  const addPaths = async (paths: string[]) => {
    if (!paths.length) return
    const token = actionRef.current
    const items = await referenceAttachments(paths)
    if (!alive.current || token !== actionRef.current) return
    const next = [...attachmentsRef.current]
    for (const item of items) if (!next.some((a) => a.path === item.path)) next.push(item)
    // Recheck after async metadata lookup, deduplicating before counting.
    // Reject the whole batch instead of silently dropping selected files.
    if (next.length + pendingUploadsRef.current.length > MAX_ATTACHMENTS) {
      setReferenceError(ATTACHMENT_LIMIT_HINT)
      return
    }
    attachmentsRef.current = next
    onAttachments(next)
  }
  addPathsRef.current = async (paths) => withReference(() => addPaths(paths))
  useEffect(() => {
    if (!canReferenceLocalFiles() || !acceptFiles || disabled) return
    let disposed = false
    let stop: (() => void) | undefined
    void import('@tauri-apps/api/webviewWindow').then(async ({ getCurrentWebviewWindow }) => {
      const unlisten = await getCurrentWebviewWindow().onDragDropEvent((event) => {
        if (disposed) return
        const { payload } = event
        if (payload.type === 'leave') {
          setDragOver(false)
          return
        }
        const { x, y } = payload.position
        const bounds = taRef.current?.closest('[data-file-composer]')?.getBoundingClientRect()
        const scale = window.devicePixelRatio || 1
        // Explorer can drop into this webview without giving the document focus.
        const inside = !!bounds && x / scale >= bounds.left && x / scale <= bounds.right
          && y / scale >= bounds.top && y / scale <= bounds.bottom
        setDragOver(payload.type !== 'drop' && inside)
        if (payload.type === 'drop' && inside) void addPathsRef.current(payload.paths)
      })
      if (disposed) unlisten(); else stop = unlisten
    }).catch((e) => { if (!disposed) setReferenceError(errorMessageFromError(e, '文件拖放不可用')) })
    return () => { disposed = true; stop?.() }
  }, [acceptFiles, disabled])
  const pasteFiles = async (files: File[], clipboardVersion: number) => withReference(async () => {
    const paths = await clipboardAttachmentPaths()
    if (!alive.current || clipboardVersion !== actionRef.current) return
    if (paths.length) await addPaths(paths)
    else upload(files)
  })
  const canDispatchInput = () =>
    !disabled && pendingUploadsRef.current.length === 0 && !referenceBusyRef.current && !capacityExceeded(0)
    && (Boolean(text.trim()) || attachmentsRef.current.length > 0)
  const submit = () => {
    if (!canDispatchInput()) return
    if (stopActive) {
      if (activeSubmit && !activeSubmit.disabled) activeSubmit.onSubmit()
      return
    }
    if (!submitDisabled) onSubmit()
  }
  const submitSecondary = () => {
    if (!stopActive || !activeSubmit?.secondary || activeSubmit.secondary.disabled || !canDispatchInput()) return
    activeSubmit.secondary.onSubmit()
  }

  return (
    <div
      data-file-composer
      className={clsx(
        'relative rounded-xl bg-transparent transition-colors',
        dragOver ? 'bg-accent/10 ring-2 ring-accent/30' : '',
        disabled && 'opacity-60',
      )}
      onDragOver={(e) => {
        if (!acceptFiles) return
        e.preventDefault(); e.stopPropagation()
        setDragOver(true)
      }}
      onDragLeave={() => setDragOver(false)}
      onDrop={(e) => {
        if (!acceptFiles) return
        e.preventDefault(); e.stopPropagation()
        setDragOver(false)
        const files = Array.from(e.dataTransfer.files || [])
        if (!canReferenceLocalFiles() && files.length) upload(files)
      }}
    >
      {referenceBusy && <div role="status" className="px-3 pt-2 text-xs text-ink-muted">正在读取文件引用…</div>}
      {referenceError && <div role="alert" className="flex items-center gap-1.5 px-3 pt-2 text-xs text-status-danger"><span>{referenceError}</span><CloseIconButton label="关闭" variant="compact" iconSize={12} onClick={() => setReferenceError(undefined)} /></div>}
      {/* Align with the input: 4px row inset + 40px picker + 8px gap. */}
      {(attachments.length > 0 || attachmentsBlocked) && (
        <div className={clsx('flex flex-wrap items-start gap-1.5 pr-1 pt-2', acceptFiles ? 'pl-[3.25rem]' : 'pl-1')}>
          {attachments.map((a) => isImageAttachment(a) ? (
            <div
              key={a.file_id}
              className="group relative h-14 w-14 shrink-0"
              title={`${a.name} · ${a.source === 'local_ref' ? '本地引用' : '已保存'} · ${a.size} 字节\n${a.path}`}
              data-attachment-kind="image"
            >
              <AttachmentImage
                attachment={a}
                className="h-full w-full rounded-lg border border-line object-cover"
              />
              <CloseIconButton
                label={`移除 ${a.name}`}
                variant="badge"
                iconSize={11}
                disabled={attachmentLocked}
                onClick={() => removeAttachment(a.file_id)}
                className="absolute right-1 top-1 border-line bg-bg/90 text-ink hover:border-status-danger-line hover:text-status-danger disabled:pointer-events-none disabled:opacity-45"
              />
            </div>
          ) : (
            <div
              key={a.file_id}
              className="group relative inline-flex w-fit max-w-full items-center rounded-lg border border-line bg-bg-soft py-1.5 pl-2.5 pr-8"
              title={`${a.name} · ${a.source === 'local_ref' ? '本地引用' : '已保存'} · ${a.size} 字节\n${a.path}`}
              data-attachment-kind="file"
            >
              <span className="min-w-0 break-all text-xs leading-4 text-ink">{a.name}{a.source === 'local_ref' && <small className="ml-1 text-ink-muted">本地引用</small>}</span>
              <CloseIconButton
                label={`移除 ${a.name}`}
                variant="badge"
                iconSize={11}
                disabled={attachmentLocked}
                onClick={() => removeAttachment(a.file_id)}
                className="absolute right-1.5 top-1/2 -translate-y-1/2 border-transparent bg-transparent text-ink-muted hover:bg-bg-card hover:text-status-danger disabled:pointer-events-none disabled:opacity-45"
              />
            </div>
          ))}
          {pendingUploads.map((item) => (
            <div
              key={`upload-${item.id}`}
              data-upload-state={item.error ? 'failed' : 'uploading'}
              title={`${item.file.name}：${item.error ?? '上传中'}`}
              className={clsx('group relative', item.preview ? 'h-14 w-14 shrink-0' : 'inline-flex w-fit max-w-full items-center gap-1.5 rounded-lg border bg-bg-soft py-1.5 pl-2.5 pr-8', item.error ? 'border-status-danger-line' : 'border-line')}
            >
              {item.preview ? (
                <img src={item.preview} alt={item.file.name} className={clsx('h-full w-full rounded-lg border object-cover opacity-60', item.error ? 'border-status-danger-line' : 'border-line')} />
              ) : <span className="min-w-0 break-all text-xs leading-4 text-ink">{item.file.name}</span>}
              <span className={clsx('flex shrink-0 items-center text-xs', item.preview ? 'absolute bottom-0 left-0 right-0 justify-center rounded-b-lg bg-bg/90 py-0.5' : 'order-first', item.error ? 'text-status-danger' : 'text-ink-muted')}>
                {item.error ? (
                  <button type="button" disabled={disabled} onClick={() => { void runUpload(item) }} aria-label={`重试 ${item.file.name}`} title={item.error} className="flex items-center gap-1 disabled:opacity-40">
                    <RotateCw className="h-3.5 w-3.5" /><span>重试</span>
                  </button>
                ) : <LoaderCircle aria-label="上传中" className="h-3.5 w-3.5 animate-spin motion-reduce:animate-none" />}
              </span>
              <button
                type="button"
                onClick={() => removePending(item.id)}
                disabled={disabled}
                aria-label={`移除 ${item.file.name}`}
                title={`移除 ${item.file.name}`}
                className={clsx('absolute flex h-5 w-5 items-center justify-center rounded-full bg-bg/90 text-ink hover:text-status-danger disabled:opacity-40', item.preview ? 'right-1 top-1' : 'right-1.5 top-1/2 -translate-y-1/2')}
              ><X className="h-3 w-3" /></button>
            </div>
          ))}
        </div>
      )}
      {attachmentsBlocked && <span className={attachmentsOverLimit ? 'block px-3 text-xs text-status-danger' : 'sr-only'} role={attachmentsOverLimit || pendingUploads.some((item) => item.error) ? 'alert' : 'status'}>{attachmentHint}</span>}

      {menuOpen && (
        <div
          id="slash-command-menu"
          role="listbox"
          aria-label={menuAriaLabel}
          className="absolute bottom-[calc(100%+0.5rem)] left-3 right-3 sm:right-auto sm:w-[27rem] sm:max-w-[calc(100%-1.5rem)] z-30 max-h-56 overflow-y-auto rounded-xl border border-line bg-bg-card p-1 shadow-[0_-6px_22px_rgba(54,42,28,0.18)]"
        >
          {menuList.length > 0 ? (
            <>
              {menuList.map((command, index) => (
                <button
                  key={command.name}
                  id={`slash-command-${index}`}
                  type="button"
                  role="option"
                  aria-selected={index === menuActiveIndex}
                  onMouseDown={(event) => event.preventDefault()}
                  onClick={() => {
                    if (externalMenuOpen) {
                      slashAutocomplete?.onSelectIndex(index)
                    } else {
                      const builtin = slashCommands[index]
                      if (builtin) selectSlashCommand(builtin)
                    }
                  }}
                  onMouseEnter={() => {
                    if (externalMenuOpen) slashAutocomplete?.onActiveIndexChange(index)
                    else setSlashActiveIndex(index)
                  }}
                  className={clsx(
                    'flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left transition',
                    index === menuActiveIndex
                      ? 'bg-accent/15 text-ink'
                      : 'text-ink hover:bg-ink/5',
                  )}
                >
                  <span className="min-w-[5.75rem] shrink-0 font-mono text-xs font-medium leading-4 text-accent">{command.displayName}</span>
                  {command.hint && <span className="shrink-0 font-mono text-[10px] leading-4 text-ink-faint">{command.hint}</span>}
                  {command.description && (
                    <span className="min-w-0 truncate text-[11px] leading-4 text-ink-muted" title={command.description}>
                      {command.description}
                    </span>
                  )}
                </button>
              ))}
              {externalMenuOpen && slashAutocomplete?.footerHint && (
                <div className="mt-0.5 border-t border-line/60 px-2.5 py-1 text-[10px] leading-4 text-ink-faint">
                  {slashAutocomplete.footerHint}
                </div>
              )}
            </>
          ) : (
            <div className="px-2.5 py-1.5 text-[11px] leading-4 text-ink-faint">
              {slashAutocomplete?.emptyMessage}
            </div>
          )}
        </div>
      )}

      <div className="flex items-end gap-2 p-1">
        {acceptFiles && (
          <label
            role="button"
            tabIndex={attachmentLocked ? -1 : 0}
            aria-label="添加文件"
            aria-disabled={attachmentLocked || undefined}
            className={`mb-0.5 flex h-10 w-10 shrink-0 items-center justify-center rounded-xl text-accent transition ${
              attachmentLocked
                ? 'cursor-not-allowed opacity-45'
                : 'cursor-pointer hover:bg-accent/10 hover:text-accent'
            }`}
            title="添加文件"
            onKeyDown={(e) => {
              if (attachmentLocked) return
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault()
                e.currentTarget.click()
              }
            }}
            onClick={(e) => {
              if (attachmentLocked) {
                e.preventDefault()
                return
              }
              if (canReferenceLocalFiles()) {
                e.preventDefault()
                const token = actionRef.current
                void withReference(async () => {
                  const paths = await selectAttachmentPaths()
                  if (alive.current && token === actionRef.current) await addPaths(paths)
                })
              }
            }}
          >
            <Plus className="h-5 w-5" aria-hidden="true" />
            <input
              type="file"
              multiple
              disabled={attachmentLocked}
              className="hidden"
              onChange={(e) => {
                upload(Array.from(e.target.files || []))
                e.target.value = ''
              }}
            />
          </label>
        )}
        <textarea
          ref={taRef}
          value={text}
          disabled={disabled}
          readOnly={readOnly}
          maxLength={maxLength}
          aria-label={inputLabel}
          rows={1}
          placeholder={placeholder}
          onChange={(e) => onText(e.target.value)}
          onCompositionStart={onCompositionStart}
          onCompositionEnd={onCompositionEnd}
          onPaste={(e) => {
            if (attachmentLocked || !acceptFiles) return
            const items = Array.from(e.clipboardData.items || [])
            const files: File[] = []
            for (const it of items) {
              if (it.kind === 'file') {
                const f = it.getAsFile()
                if (f) files.push(f)
              }
            }
            if (canReferenceLocalFiles() && (files.length || e.clipboardData.types.includes('Files'))) {
              e.preventDefault()
              void pasteFiles(files, actionRef.current)
            } else if (files.length) {
              e.preventDefault()
              upload(files)
            }
          }}
          onKeyDown={(e) => {
            if (isImeEnterOrComposing(e)) return

            // Autocomplete must not intercept native modified Enter/Tab actions.
            if ((slashAutocomplete?.open || slashCommands.length > 0)
              && (e.key === 'Enter' || e.key === 'Tab')
              && (e.shiftKey || e.ctrlKey || e.altKey || e.metaKey)) return

            if (slashAutocomplete?.open && slashAutocomplete.itemCount > 0) {
              const extResult = handleSlashMenuKey(
                e.key,
                slashAutocomplete.activeIndex,
                slashAutocomplete.itemCount,
              )
              if (extResult.handled) {
                e.preventDefault()
                if (extResult.close) slashAutocomplete.onClose()
                else if (extResult.selectIndex != null) slashAutocomplete.onSelectIndex(extResult.selectIndex)
                else slashAutocomplete.onActiveIndexChange(extResult.activeIndex)
                return
              }
            } else if (slashAutocomplete?.open && e.key === 'Escape') {
              e.preventDefault()
              slashAutocomplete.onClose()
              return
            }

            const menuResult = handleSlashMenuKey(e.key, slashActiveIndex, slashCommands.length)
            if (menuResult.handled) {
              e.preventDefault()
              if (menuResult.close) {
                setDismissedSlashText(text)
              } else if (menuResult.selectIndex != null) {
                const command = slashCommands[menuResult.selectIndex]
                if (command) selectSlashCommand(command)
              } else {
                setSlashActiveIndex(menuResult.activeIndex)
              }
              return
            }

            if (e.key !== 'Enter' || e.shiftKey) return
            e.preventDefault()
            if (stopActive && activeSubmit?.secondary && (e.ctrlKey || e.metaKey)) {
              submitSecondary()
            } else {
              submit()
            }
          }}
          role="combobox"
          aria-autocomplete="list"
          aria-expanded={menuOpen}
          aria-controls={menuOpen ? 'slash-command-menu' : undefined}
          aria-activedescendant={menuOpen && menuList.length > 0 ? `slash-command-${menuActiveIndex}` : undefined}
          wrap="soft"
          className="flex-1 min-w-0 w-0 bg-transparent resize-none outline-none focus-visible:outline-none text-ink placeholder:text-ink-faint px-3 py-2 max-h-60 leading-7 overflow-y-auto overflow-x-hidden whitespace-pre-wrap break-words [overflow-wrap:anywhere]"
        />
        {/* Center the right controls on the last 44px of the textarea. */}
        {onSchedule && (
          <button
            type="button"
            onClick={() => {
              if (!disabled && !scheduleDisabled && pendingUploadsRef.current.length === 0
                && !referenceBusyRef.current && !capacityExceeded(0)
                && (text.trim() || attachmentsRef.current.length > 0)) onSchedule()
            }}
            disabled={disabled || scheduleDisabled || attachmentsBlocked || (!text.trim() && attachments.length === 0)}
            className={clsx(
              scheduleClockButtonClass,
              'mb-1 h-9 w-9 text-ink hover:bg-accent-soft/45 hover:text-accent disabled:cursor-not-allowed disabled:text-ink-muted disabled:opacity-60',
            )}
            title="设置定时发送"
            aria-label="设置定时发送"
          >
            <ScheduleClockFace />
          </button>
        )}
        {submitAccessory}
        {stopActive && activeSubmit && !activeSubmit.hideButton && (() => {
          const PrimaryActiveIcon = (activeSubmit.icon ?? 'send') === 'queue' ? ListPlus : SendHorizontal
          return (
            <button
              type="button"
              onClick={submit}
              disabled={disabled || activeSubmit.disabled || attachmentsBlocked || (!text.trim() && attachments.length === 0)}
              className={clsx(
                'mb-0.5 inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-xl transition-all active:scale-[0.98]',
                'border border-line/85 bg-bg-card/95 text-ink shadow-[inset_0_1px_0_var(--c-inset-highlight),0_1px_2px_rgba(28,25,23,0.06)]',
                'hover:border-accent/65 hover:bg-bg-soft hover:text-accent',
                'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/40',
                'disabled:cursor-not-allowed disabled:border-[var(--c-disabled-line)] disabled:bg-[var(--c-disabled-bg)] disabled:text-[var(--c-disabled-text)] disabled:opacity-65 disabled:shadow-none disabled:active:scale-100',
              )}
              aria-label={activeSubmit.label}
              title={attachmentHint ?? activeSubmit.title ?? activeSubmit.label}
            >
              <PrimaryActiveIcon className="h-[18px] w-[18px]" strokeWidth={1.85} aria-hidden="true" />
            </button>
          )
        })()}
        <button
          type="button"
          onClick={stopActive ? onStop : submit}
          disabled={disabled || (stopActive ? stopDisabled : submitDisabled || attachmentsBlocked || (!text.trim() && attachments.length === 0))}
          data-stop-state={stopActive ? stopState : undefined}
          className={clsx(
            'mb-0.5 inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-xl',
            stopActive
              ? (stopState === 'force'
                ? 'group border border-status-danger bg-status-danger/20 text-status-danger ring-1 ring-status-danger/35 transition-colors hover:bg-status-danger/25 hover:text-status-danger-strong disabled:cursor-not-allowed disabled:opacity-60'
                : stopState === 'stopping'
                  ? 'group border border-status-danger/35 bg-status-danger/10 text-status-danger transition-colors disabled:cursor-wait disabled:opacity-80'
                  : 'group border border-status-danger/40 bg-status-danger/10 text-status-danger transition-colors hover:border-status-danger/65 hover:bg-status-danger/15 hover:text-status-danger-strong disabled:cursor-not-allowed disabled:border-[var(--c-disabled-line)] disabled:bg-[var(--c-disabled-bg)] disabled:text-[var(--c-disabled-text)] disabled:opacity-100')
              : 'ga-solid-primary',
          )}
          aria-label={stopActive ? '停止' : (submitLabel ?? '发送')}
          title={stopActive ? (stopTitle ?? (stopDisabled ? '正在停止当前任务…' : '停止当前会话任务')) : attachmentHint ?? submitLabel ?? '发送消息'}
        >{stopActive ? (
          stopState === 'stopping' ? (
            <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden="true" />
          ) : (
            <svg viewBox="0 0 24 24" className="h-[18px] w-[18px] transition-transform group-hover:scale-105 group-disabled:scale-100" aria-hidden="true">
              <circle cx="12" cy="12" r="8.5" stroke="currentColor" strokeWidth="1.75" fill="none" />
              <circle cx="12" cy="12" r="3.2" fill="currentColor" />
            </svg>
          )
        ) : (
          <SendHorizontal className="h-4 w-4" aria-hidden="true" />
        )}</button>
      </div>

      {btwOpen && btwSessionId && (
        <BtwDialog key={btwSessionId} sessionId={btwSessionId} onClose={() => {
          setBtwOpen(false)
          requestAnimationFrame(() => taRef.current?.focus())
        }} />
      )}


      {dragOver && (
        <div className="pointer-events-none absolute inset-0 rounded-3xl border-2 border-dashed border-accent bg-accent/5 flex items-center justify-center text-accent text-sm">
          松开以上传
        </div>
      )}
    </div>
  )
}

interface BtwTurn {
  id: number
  q: string
  a?: string
  error?: string
}

const BTW_VIEWPORT_MARGIN = 8

function clampBtwPosition(
  rawX: number,
  rawY: number,
  baseLeft: number,
  baseTop: number,
  width: number,
  height: number,
): { x: number; y: number } {
  const vw = window.innerWidth
  const vh = window.innerHeight
  const minX = BTW_VIEWPORT_MARGIN - baseLeft
  const maxX = Math.max(minX, vw - width - BTW_VIEWPORT_MARGIN - baseLeft)
  const minY = BTW_VIEWPORT_MARGIN - baseTop
  const maxY = Math.max(minY, vh - height - BTW_VIEWPORT_MARGIN - baseTop)
  return {
    x: Math.max(minX, Math.min(maxX, rawX)),
    y: Math.max(minY, Math.min(maxY, rawY)),
  }
}

function BtwDialog({ sessionId, onClose }: { sessionId: string; onClose: () => void }) {
  const [text, setText] = useState('')
  const [turns, setTurns] = useState<BtwTurn[]>([])
  const [loading, setLoading] = useState(false)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const btwIme = useImeCompositionGuard(80)
  const [position, setPosition] = useState({ x: 0, y: 0 })
  const [dragging, setDragging] = useState(false)
  const dragOriginRef = useRef<{
    clientX: number
    clientY: number
    posX: number
    posY: number
    baseLeft: number
    baseTop: number
    width: number
    height: number
  } | null>(null)
  const dialogRef = useRef<HTMLDivElement>(null)

  useOverlayRegistration({
    active: true,
    zIndex: Z_LAYERS.popover,
    getPanel: () => dialogRef.current,
    onEscape: onClose,
    trapFocus: false,
  })

  useEffect(() => {
    const t = window.setTimeout(() => inputRef.current?.focus(), 0)
    return () => window.clearTimeout(t)
  }, [])

  useLayoutEffect(() => {
    const el = inputRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 240)}px`
  }, [text])

  const handleMouseDown = (e: React.MouseEvent) => {
    if ((e.target as HTMLElement).closest('button, textarea')) return
    const rect = dialogRef.current?.getBoundingClientRect()
    dragOriginRef.current = {
      clientX: e.clientX,
      clientY: e.clientY,
      posX: position.x,
      posY: position.y,
      baseLeft: (rect?.left ?? 0) - position.x,
      baseTop: (rect?.top ?? 0) - position.y,
      width: rect?.width ?? 0,
      height: rect?.height ?? 0,
    }
    setDragging(true)
  }

  useEffect(() => {
    if (!dragging) return
    const handleMouseMove = (e: MouseEvent) => {
      const origin = dragOriginRef.current
      if (!origin) return
      setPosition(clampBtwPosition(
        origin.posX + (e.clientX - origin.clientX),
        origin.posY + (e.clientY - origin.clientY),
        origin.baseLeft,
        origin.baseTop,
        origin.width,
        origin.height,
      ))
    }
    const handleMouseUp = () => {
      dragOriginRef.current = null
      setDragging(false)
    }
    document.addEventListener('mousemove', handleMouseMove)
    document.addEventListener('mouseup', handleMouseUp)
    return () => {
      document.removeEventListener('mousemove', handleMouseMove)
      document.removeEventListener('mouseup', handleMouseUp)
    }
  }, [dragging])

  useEffect(() => {
    const handleResize = () => {
      setPosition((prev) => {
        const rect = dialogRef.current?.getBoundingClientRect()
        if (!rect || (rect.width === 0 && rect.height === 0)) return prev
        const baseLeft = rect.left - prev.x
        const baseTop = rect.top - prev.y
        const next = clampBtwPosition(prev.x, prev.y, baseLeft, baseTop, rect.width, rect.height)
        return next.x === prev.x && next.y === prev.y ? prev : next
      })
    }
    window.addEventListener('resize', handleResize)
    return () => window.removeEventListener('resize', handleResize)
  }, [])

  const ask = async () => {
    const q = text.trim()
    if (!q || loading) return
    const id = Date.now()
    setTurns((xs) => [...xs, { id, q }])
    setText('')
    setLoading(true)
    try {
      const r = await api.sessionBtw(sessionId, q)
      setTurns((xs) => xs.map((x) => x.id === id ? { ...x, a: r.ok ? r.content : '', error: r.ok ? '' : (r.error || 'BTW 请求失败') } : x))
    } catch (e: any) {
      setTurns((xs) => xs.map((x) => x.id === id ? { ...x, error: errorMessageFromError(e, 'BTW 请求失败') } : x))
    } finally {
      setLoading(false)
      window.setTimeout(() => inputRef.current?.focus(), 0)
    }
  }

  return (
    <div
      ref={dialogRef}
      role="dialog"
      aria-label="BTW 旁路提问"
      onMouseDown={handleMouseDown}
      style={{
        transform: `translate(${position.x}px, ${position.y}px)`,
        cursor: dragging ? 'grabbing' : 'grab',
        zIndex: Z_LAYERS.popover,
      }}
      className="absolute bottom-full right-2 mb-2 w-[min(520px,calc(100vw-2rem))] rounded-2xl border border-status-warning-line bg-status-warning-soft backdrop-blur-sm shadow-2xl shadow-black/40 overflow-hidden">
      <div className="flex items-center justify-between border-b border-status-warning-line px-3 py-2 bg-status-warning-soft">
        <div>
          <div className="text-sm font-medium text-status-warning">BTW 旁路提问</div>
          <div className="text-[11px] text-status-warning-strong">不打断主任务，答案只显示在这个小窗里</div>
        </div>
        <CloseIconButton
          label="关闭 BTW"
          variant="ghost"
          iconSize={15}
          onClick={onClose}
          className="h-7 w-7 text-ink-muted hover:bg-bg-soft hover:text-ink"
        />
      </div>

      <div className="max-h-80 overflow-y-auto p-3 space-y-3 text-sm">
        {turns.length === 0 && (
          <div className="text-xs text-ink-muted leading-relaxed">
            可以问：当前做到哪一步？为什么要这样做？有没有风险？
          </div>
        )}
        {turns.map((t) => (
          <div key={t.id} className="space-y-2">
            <div className="ml-auto max-w-[85%] rounded-xl bg-status-warning-soft border border-status-warning-line px-3 py-2 text-status-warning whitespace-pre-wrap break-words">
              {t.q}
            </div>
            <div className="max-w-[92%] rounded-xl bg-bg-soft border border-line px-3 py-2 text-ink whitespace-pre-wrap break-words">
              {t.error ? <span className="text-status-danger">{t.error}</span> : (t.a ?? '思考中…')}
            </div>
          </div>
        ))}
      </div>

      <div className="border-t border-line p-2 flex items-end gap-2">
        <textarea
          ref={inputRef}
          value={text}
          rows={2}
          disabled={loading}
          placeholder="输入旁路问题…"
          onChange={(e) => setText(e.target.value)}
          onCompositionStart={btwIme.onCompositionStart}
          onCompositionEnd={btwIme.onCompositionEnd}
          onKeyDown={(e) => {
            if (btwIme.isImeEnterOrComposing(e)) return
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault()
              ask()
            }
          }}
          className="flex-1 resize-none overflow-y-auto rounded-xl border border-line bg-bg px-3 py-2 text-sm text-ink outline-none placeholder:text-ink-faint focus:border-status-warning-strong disabled:opacity-60"
        />
        <button
          type="button"
          onClick={ask}
          disabled={loading || !text.trim()}
          aria-label="提问"
          title="发送旁路提问"
          className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-xl bg-status-warning text-[var(--c-accent-fg)] transition-colors hover:bg-status-warning-strong disabled:bg-[var(--c-disabled-bg)] disabled:text-[var(--c-disabled-text)] disabled:border disabled:border-[var(--c-disabled-line)] disabled:opacity-100 disabled:cursor-not-allowed"
        ><SendHorizontal className="h-4 w-4" aria-hidden="true" /></button>
      </div>
    </div>
  )
}

