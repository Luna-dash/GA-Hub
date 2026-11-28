/**
 * Desktop integration helpers. Tauri is the production shell and the only
 * desktop entry; plain browser mode falls back to standard web behavior.
 */
import { openUrl } from '@tauri-apps/plugin-opener'
import { getRuntimeConfig } from '@/runtime/runtimeConfig'

export interface DesktopDirectorySelection {
  ok: boolean
  path?: string
  cancelled?: boolean
  error?: string
}

export interface DesktopExportResult {
  ok: boolean
  path?: string
  cancelled?: boolean
  error?: string
}

/** True only inside the Tauri desktop shell. */
export function isTauriDesktop(): boolean {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window
}

/** Native paths are valid only for the shell's authenticated local sidecar. */
export function canReferenceLocalFiles(): boolean {
  if (!isTauriDesktop()) return false
  const runtime = getRuntimeConfig()
  if (!runtime.desktop || !runtime.instanceToken || !runtime.apiOrigin) return false
  const url = new URL(runtime.apiOrigin)
  return url.protocol === 'http:' && ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)
}

/**
 * Ask the Tauri shell to stop and respawn the Python sidecar in place.
 * Port/instance-token stay identical, so the SPA can simply re-poll and reload.
 */
export async function restartDesktopBackend(): Promise<void> {
  const { invoke } = await import('@tauri-apps/api/core')
  await invoke('restart_backend')
}

/** Open an http(s) URL with the OS handler without leaving the WebView. */
export async function openExternalUrl(url: string): Promise<void> {
  if (isTauriDesktop()) {
    await openUrl(url)
    return
  }
  fallbackOpen(url)
}

/** Select a directory through the desktop shell's native dialog. */
export async function selectDirectory(): Promise<DesktopDirectorySelection> {
  if (!isTauriDesktop()) return { ok: false, error: 'not-desktop' }
  const { open } = await import('@tauri-apps/plugin-dialog')
  const selected = await open({ directory: true, multiple: false })
  if (selected === null) return { ok: false, cancelled: true }
  return { ok: true, path: selected }
}

/** Select an executable file through the desktop shell's native dialog. */
export async function selectExecutable(): Promise<DesktopDirectorySelection> {
  if (!isTauriDesktop()) return { ok: false, error: 'not-desktop' }
  const { open } = await import('@tauri-apps/plugin-dialog')
  const isWin = typeof navigator !== 'undefined' && /windows/i.test(navigator.userAgent)
  const selected = await open({
    directory: false,
    multiple: false,
    filters: isWin ? [{ name: 'Executable', extensions: ['exe', 'cmd', 'bat'] }] : undefined,
  })
  if (selected === null) return { ok: false, cancelled: true }
  return { ok: true, path: selected }
}

/** Save text through the desktop shell's native save dialog. */
export async function saveTextExport(
  filename: string,
  content: string,
): Promise<DesktopExportResult> {
  if (isTauriDesktop()) {
    const { invoke } = await import('@tauri-apps/api/core')
    const savedPath = await invoke<string | null>('save_text_export', {
      filename,
      contents: content,
    })
    if (!savedPath) return { ok: false, cancelled: true }
    return { ok: true, path: savedPath }
  }

  fallbackDownload(filename, content)
  return { ok: true }
}

function fallbackOpen(url: string): void {
  const opened = window.open(url, '_blank', 'noopener,noreferrer')
  if (opened) return

  const anchor = document.createElement('a')
  anchor.href = url
  anchor.target = '_blank'
  anchor.rel = 'noopener noreferrer'
  anchor.style.display = 'none'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
}

function fallbackDownload(filename: string, content: string): void {
  const blob = new Blob([content], { type: 'application/octet-stream' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

/** Original paths are obtained only by an explicit desktop user action. */
export async function selectAttachmentPaths(): Promise<string[]> {
  const { open } = await import('@tauri-apps/plugin-dialog')
  const selected = await open({ directory: false, multiple: true })
  return selected === null ? [] : typeof selected === 'string' ? [selected] : selected
}
export async function clipboardAttachmentPaths(): Promise<string[]> {
  const { invoke } = await import('@tauri-apps/api/core')
  return invoke<string[]>('clipboard_file_paths')
}
export async function referenceAttachments(paths: string[]): Promise<import('@/api/types').PasteAttachment[]> {
  const { invoke } = await import('@tauri-apps/api/core')
  const files = await invoke<import('@/api/types').UploadResult[]>('reference_files', { paths })
  return files.map((file) => ({ ...file, source: 'local_ref',
    mime: /\.(png|jpe?g|gif|webp)$/i.test(file.name) ? `image/${file.name.split('.').pop()?.toLowerCase().replace('jpg', 'jpeg')}` : file.mime }))
}

/** In-memory preview only: no copy/upload and no persisted blob URL. */
export async function localAttachmentImageUrl(path: string): Promise<string> {
  if (!canReferenceLocalFiles()) throw new Error('本地图片预览仅限本机桌面')
  const { invoke } = await import('@tauri-apps/api/core')
  // Windows IPC may fall back to a JSON byte array instead of an ArrayBuffer.
  // Blob([number[]]) stringifies it ("137,80,..."), corrupting the image.
  const bytes = await invoke<ArrayBuffer | number[]>('attachment_image_preview', { path })
  const payload = Array.isArray(bytes) ? new Uint8Array(bytes) : bytes
  return URL.createObjectURL(new Blob([payload]))
}
