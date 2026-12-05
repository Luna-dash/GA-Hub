// Desktop-only themed notification entry backed by the native CPUI overlay.
// Browser mode intentionally suppresses desktop popup notifications.
import { create } from 'zustand'
import {
  dismissDesktopNotification,
  requestDialog,
  type NotificationStatus,
  type NotificationTheme,
} from '@/stores/dialogStore'
import { storageKeys } from '@/config/storageKeys'
import { syncUiSetting, UI_SETTINGS_HYDRATED_EVENT } from '@/stores/uiSettingsStore'

const LS_KEY = storageKeys.desktopNotifications

export function isDesktopNotificationSupported(): boolean {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window
}

function readOptIn(): boolean {
  try { return localStorage.getItem(LS_KEY) !== '0' } catch { return true }
}

function resolveNotificationBackendName(): string {
  return isDesktopNotificationSupported() ? 'CPUI 桌面通知' : '仅桌面端可用'
}

function resolveActiveTheme(): NotificationTheme {
  if (typeof document !== 'undefined' && document.documentElement.dataset.theme === 'dark-forest') {
    return 'dark'
  }
  return 'light'
}

interface NotifyStore {
  optedIn: boolean
  backendName: string
  setOptIn: (v: boolean) => void
  refresh: () => Promise<void>
}

export const useNotifyStore = create<NotifyStore>((set) => ({
  optedIn: readOptIn(),
  backendName: resolveNotificationBackendName(),
  refresh: async () => { set({ optedIn: readOptIn(), backendName: resolveNotificationBackendName() }) },
  setOptIn: (v) => {
    const serialized = v ? '1' : '0'
    try { localStorage.setItem(LS_KEY, serialized) } catch { /* storage unavailable */ }
    syncUiSetting(LS_KEY, serialized)
    set({ optedIn: v })
  },
}))

if (typeof window !== 'undefined') {
  window.addEventListener(UI_SETTINGS_HYDRATED_EVENT, () => {
    useNotifyStore.setState({ optedIn: readOptIn(), backendName: resolveNotificationBackendName() })
  })
}

export interface NotifyOptions {
  body?: string
  eyebrow?: string
  status?: NotificationStatus
  tag?: string
  force?: boolean
  onOpen?: () => void
  confirmText?: string
}

// Per-event throttling: simultaneous completions of different sessions are retained.
const lastByTag = new Map<string, number>()

export async function notify(
  title: string,
  opts: NotifyOptions = {},
): Promise<boolean> {
  if (!isDesktopNotificationSupported()) return false
  if (!useNotifyStore.getState().optedIn) return false
  if (!opts.force && document.visibilityState === 'visible' && document.hasFocus()) return false
  const tag = opts.tag ?? title
  const now = Date.now()
  if (!opts.force && now - (lastByTag.get(tag) ?? -Infinity) < 800) return false
  lastByTag.set(tag, now)
  for (const [key, time] of lastByTag) if (now - time > 60_000) lastByTag.delete(key)
  const opened = await requestDialog<boolean | null>({
    kind: 'notification',
    title: title.slice(0, 100),
    message: opts.body,
    eyebrow: opts.eyebrow,
    status: opts.status ?? 'info',
    tag,
    theme: resolveActiveTheme(),
    confirmText: opts.confirmText ?? (opts.onOpen ? '查看会话' : '知道了'),
    cancelText: '稍后',
  })
  if (opened && opts.onOpen) opts.onOpen()
  return true
}

export async function dismissNotification(tag: string): Promise<void> {
  if (!isDesktopNotificationSupported()) return
  await dismissDesktopNotification(tag)
}
