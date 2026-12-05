// Themed alert / confirm / prompt — replaces native window.{alert,confirm,prompt}.
//
// Imperative API (`dialog.confirm(...)`) returns a Promise so callers can
// `await` it just like the native versions; behind the scenes a single
// <DialogHost> reads state from this store and renders the modal.

import { create } from 'zustand'

export type DialogTone = 'default' | 'danger'
export type NotificationStatus = 'success' | 'warning' | 'danger' | 'info'
export type NotificationTheme = 'light' | 'dark'

export interface DialogConfig {
  kind: 'alert' | 'confirm' | 'prompt' | 'notification'
  title: string
  message?: string                // body text (rendered with whitespace preserved)
  eyebrow?: string                // notification top eyebrow (e.g. "Gyra · Agy 等待审批")
  status?: NotificationStatus     // notification semantic dot & action tint
  tag?: string                    // notification dedupe / replace / auto-dismiss key
  theme?: NotificationTheme       // notification visual theme ('light' | 'dark')
  defaultValue?: string           // prompt initial value
  placeholder?: string            // prompt placeholder
  confirmText?: string            // primary button label
  cancelText?: string             // secondary button label (omit on alert)
  tone?: DialogTone               // 'danger' colors the primary button red
  multiline?: boolean             // prompt: textarea vs input
  detail?: string                  // optional expandable diagnostics
}

export type DialogResult = boolean | string | null | void
export const cancelResult = (cfg: DialogConfig): DialogResult => cfg.kind === 'confirm' ? false : null
interface PendingDialog { config: DialogConfig; resolve: (v: DialogResult) => void }

interface DialogState {
  open: boolean
  config: DialogConfig | null
  resolve: ((v: DialogResult) => void) | null
  queue: PendingDialog[]
  notificationConfig: DialogConfig | null
  notificationResolve: ((v: DialogResult) => void) | null
  notificationQueue: PendingDialog[]

  show: <T = unknown>(cfg: DialogConfig) => Promise<T>
  resolveCurrent: (v: DialogResult) => void
  resolveNotification: (v: DialogResult) => void
}

export const useDialogStore = create<DialogState>((set, get) => ({
  open: false,
  config: null,
  resolve: null,
  queue: [],
  notificationConfig: null,
  notificationResolve: null,
  notificationQueue: [],

  show: <T = unknown>(cfg: DialogConfig) =>
    new Promise<T>((resolve) => {
      const entry = { config: cfg, resolve: resolve as (v: DialogResult) => void }
      const state = get()
      if (cfg.kind === 'notification') {
        if (state.notificationConfig) set({ notificationQueue: [...state.notificationQueue, entry] })
        else set({ open: true, notificationConfig: cfg, notificationResolve: entry.resolve })
        return
      }
      if (state.config) set({ queue: [...state.queue, entry] })
      else set({ open: true, config: cfg, resolve: entry.resolve })
    }),

  resolveCurrent: (v: DialogResult) => {
    const { config, resolve, queue, notificationConfig } = get()
    if (!config && notificationConfig) {
      get().resolveNotification(v)
      return
    }
    const [next, ...rest] = queue
    const nextConfig = next?.config ?? null
    set({
      open: Boolean(nextConfig || notificationConfig),
      config: nextConfig,
      resolve: next?.resolve ?? null,
      queue: next ? rest : [],
    })
    resolve?.(v)
  },

  resolveNotification: (v: DialogResult) => {
    const { config, notificationResolve, notificationQueue } = get()
    const [next, ...rest] = notificationQueue
    const nextNotification = next?.config ?? null
    set({
      open: Boolean(config || nextNotification),
      notificationConfig: nextNotification,
      notificationResolve: next?.resolve ?? null,
      notificationQueue: next ? rest : [],
    })
    notificationResolve?.(v)
  },
}))

// Keep desktop modal requests serialized so owned modal dialogs never collide.
// Notifications dispatch concurrently to the native CPUI notification stack.
let desktopModalLane: Promise<unknown> = Promise.resolve()
let tauriCorePromise: Promise<typeof import('@tauri-apps/api/core')> | null = null

function loadTauriCore() {
  if (!tauriCorePromise) {
    tauriCorePromise = import('@tauri-apps/api/core').catch((error) => {
      tauriCorePromise = null
      throw error
    })
  }
  return tauriCorePromise
}

export function requestDialog<T>(config: DialogConfig): Promise<T> {
  if (typeof window === 'undefined' || !('__TAURI_INTERNALS__' in window)) {
    return useDialogStore.getState().show<T>(config)
  }
  const isNotification = config.kind === 'notification'
  if (isNotification) {
    return loadTauriCore()
      .then(({ invoke }) => invoke<T>('show_message_dialog', { config }))
      .catch((error) => {
        console.warn('Desktop notification unavailable', error)
        return null as T
      })
  }
  const request = desktopModalLane.then(async () => {
    try {
      const { invoke } = await loadTauriCore()
      return await invoke<T>('show_message_dialog', { config })
    } catch (error) {
      console.warn('Desktop message window unavailable; using in-page dialog', error)
      // The Rust error path re-enables main before rejecting. Preserve safe
      // focus and prompt semantics rather than auto-confirming via OS defaults.
      return useDialogStore.getState().show<T>(config)
    }
  })
  desktopModalLane = request.catch(() => undefined)
  return request
}

export async function dismissDesktopNotification(tag: string): Promise<void> {
  if (!tag || typeof window === 'undefined' || !('__TAURI_INTERNALS__' in window)) return
  try {
    const { invoke } = await loadTauriCore()
    await invoke('dismiss_desktop_notification', { tag })
  } catch {
    /* notification may already be closed or host unavailable */
  }
}

// ── Imperative helpers (use these from anywhere) ──────────────────
export const dialog = {
  alert: (title: string, message?: string, opts?: { detail?: string }) =>
    requestDialog<void>({
      kind: 'alert',
      title,
      message,
      detail: opts?.detail,
      confirmText: '知道了',
    }),

  confirm: (
    title: string,
    message?: string,
    opts?: { confirmText?: string; cancelText?: string; tone?: DialogTone; detail?: string },
  ) =>
    requestDialog<boolean>({
      kind: 'confirm',
      title,
      message,
      confirmText: opts?.confirmText ?? '确认',
      cancelText: opts?.cancelText ?? '取消',
      tone: opts?.tone,
      detail: opts?.detail,
    }),

  prompt: (
    title: string,
    opts?: {
      message?: string
      defaultValue?: string
      placeholder?: string
      confirmText?: string
      cancelText?: string
      multiline?: boolean
      detail?: string
    },
  ) =>
    requestDialog<string | null>({
      kind: 'prompt',
      title,
      message: opts?.message,
      defaultValue: opts?.defaultValue ?? '',
      placeholder: opts?.placeholder,
      confirmText: opts?.confirmText ?? '确认',
      cancelText: opts?.cancelText ?? '取消',
      multiline: opts?.multiline,
      detail: opts?.detail,
    }),
}
