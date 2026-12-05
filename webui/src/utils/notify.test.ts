// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
const m = vi.hoisted(() => ({ request: vi.fn(), dismiss: vi.fn() }))
vi.mock('@/stores/dialogStore', () => ({
  requestDialog: m.request,
  dismissDesktopNotification: m.dismiss,
}))
import { dismissNotification, notify, useNotifyStore } from './notify'
import { storageKeys } from '@/config/storageKeys'

function setDesktopMode(enabled: boolean) {
  if (enabled) {
    Object.assign(window, { __TAURI_INTERNALS__: {} })
  } else {
    delete (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__
  }
}

describe('unified notification entry', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    delete document.documentElement.dataset.theme
    setDesktopMode(true)
    useNotifyStore.getState().setOptIn(true)
    m.request.mockResolvedValue(null)
    vi.spyOn(document, 'hasFocus').mockReturnValue(false)
  })

  afterEach(() => {
    setDesktopMode(false)
  })

  it('suppresses desktop popup notifications in browser mode', async () => {
    setDesktopMode(false)
    await useNotifyStore.getState().refresh()
    expect(useNotifyStore.getState().backendName).toBe('仅桌面端可用')
    expect(await notify('会话完成', { body: '预览', force: true })).toBe(false)
    expect(m.request).not.toHaveBeenCalled()
    await dismissNotification('tag-1')
    expect(m.dismiss).not.toHaveBeenCalled()
  })

  it('uses CPUI desktop notification with structured fields and opens only on confirm', async () => {
    document.documentElement.dataset.theme = 'dark-forest'
    await useNotifyStore.getState().refresh()
    expect(useNotifyStore.getState().backendName).toBe('CPUI 桌面通知')

    const open = vi.fn()
    m.request.mockResolvedValue(true)
    await notify('CPUI 框架架构分析', {
      eyebrow: 'Gyra · GA 已完成',
      status: 'success',
      body: '已完成适用范围分析并给出建议。',
      tag: 's1:r1',
      onOpen: open,
      force: true,
    })
    expect(m.request).toHaveBeenCalledWith({
      kind: 'notification',
      title: 'CPUI 框架架构分析',
      message: '已完成适用范围分析并给出建议。',
      eyebrow: 'Gyra · GA 已完成',
      status: 'success',
      tag: 's1:r1',
      theme: 'dark',
      confirmText: '查看会话',
      cancelText: '稍后',
    })
    expect(open).toHaveBeenCalledOnce()

    m.request.mockResolvedValue(null)
    await notify('CPUI 框架架构分析', { onOpen: open, force: true })
    expect(open).toHaveBeenCalledOnce()
  })

  it('persists opt-out and respects it even for tests', async () => {
    useNotifyStore.getState().setOptIn(false)
    expect(localStorage.getItem(storageKeys.desktopNotifications)).toBe('0')
    await useNotifyStore.getState().refresh()
    expect(useNotifyStore.getState().optedIn).toBe(false)
    expect(await notify('测试', { force: true })).toBe(false)
    expect(m.request).not.toHaveBeenCalled()
  })

  it('skips foreground automatic reminders but allows test', async () => {
    vi.spyOn(document, 'hasFocus').mockReturnValue(true)
    await notify('foreground', { tag: 'foreground' })
    expect(m.request).not.toHaveBeenCalled()
    await notify('测试', { force: true })
    expect(m.request).toHaveBeenCalledOnce()
  })

  it('does not open a session when postponed or dismissed', async () => {
    const onOpen = vi.fn()
    m.request.mockResolvedValueOnce(false).mockResolvedValueOnce(null)
    await notify('结果', { tag: 'later', onOpen })
    await notify('结果', { tag: 'dismiss', onOpen })
    expect(onOpen).not.toHaveBeenCalled()
  })

  it('keeps concurrent notifications bound to their own targets', async () => {
    const pending: Array<(value: boolean) => void> = []
    m.request.mockImplementation(() => new Promise<boolean>((resolve) => pending.push(resolve)))
    const first = vi.fn()
    const second = vi.fn()
    const a = notify('结果 A', { tag: 'queue-a', onOpen: first })
    const b = notify('结果 B', { tag: 'queue-b', onOpen: second })
    pending[1](true)
    await b
    expect(second).toHaveBeenCalledOnce()
    expect(first).not.toHaveBeenCalled()
    pending[0](true)
    await a
    expect(first).toHaveBeenCalledOnce()
    expect(second).toHaveBeenCalledOnce()
  })

  it('forwards dismissNotification in desktop mode and deduplicates by tag', async () => {
    await dismissNotification('anti-approval:a1:ap1')
    expect(m.dismiss).toHaveBeenCalledWith('anti-approval:a1:ap1')

    await notify('结果', { tag: 'one' })
    await notify('结果', { tag: 'one' })
    await notify('结果', { tag: 'two' })
    expect(m.request).toHaveBeenCalledTimes(2)
  })
})
