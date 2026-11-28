// @vitest-environment jsdom

import { act, type ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import Settings from './Settings'
import { queryKeys } from '@/queries/queryKeys'
import { MYKEY_SHOW_UPLOAD_KEY } from '@/utils/mykeySyncUi'

const apiMock = vi.hoisted(() => ({
  setupStatus: vi.fn(),
  setupValidate: vi.fn(),
  setupSave: vi.fn(),
  chatRetryConfig: vi.fn(),
  saveChatRetryConfig: vi.fn(),
  myKeySyncConfig: vi.fn(),
  saveMyKeySyncConfig: vi.fn(),
  myKeySyncKey: vi.fn(),
  saveMyKeySyncKey: vi.fn(),
}))

const updateApiMock = vi.hoisted(() => ({
  proxy: vi.fn(),
  saveProxy: vi.fn(),
}))

const antiApiMock = vi.hoisted(() => ({
  acpConfig: vi.fn(),
  discoverAcp: vi.fn(),
  saveAcpConfig: vi.fn(),
}))

vi.mock('@/api/client', () => ({ api: apiMock, antiApi: antiApiMock, updateApi: updateApiMock }))
vi.mock('@/utils/notify', () => ({
  notify: vi.fn(async () => true),
  useNotifyStore: (sel: (s: { optedIn: boolean; backendName: string; setOptIn: () => void; refresh: () => void }) => unknown) =>
    sel({ optedIn: false, backendName: 'mock', setOptIn: vi.fn(), refresh: vi.fn() }),
}))
vi.mock('@/components/PageShell', () => ({
  PageShell: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}))
vi.mock('@/components/NovaSettingsPanel', () => ({ NovaSettingsPanel: () => <div /> }))
vi.mock('@/components/StorageSettingsPanel', () => ({ StorageSettingsPanel: () => <div /> }))
vi.mock('@/components/UpdateSettingsPanel', () => ({ UpdateSettingsPanel: () => <div /> }))
vi.mock('@/components/FontAppearancePanel', () => ({ FontAppearancePanel: () => <div /> }))
vi.mock('@/components/ThemeAppearancePanel', () => ({ ThemeAppearancePanel: () => <div /> }))

;(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true

describe('Settings sync domain panel', () => {
  let host: HTMLDivElement
  let root: Root
  let client: QueryClient

  beforeEach(() => {
    localStorage.removeItem(MYKEY_SHOW_UPLOAD_KEY)
    apiMock.setupStatus.mockResolvedValue({ configured: true, ga_root: 'D:/ga', python_path: 'python' })
    apiMock.chatRetryConfig.mockResolvedValue({ enabled: true, max_attempts: 2 })
    apiMock.myKeySyncConfig.mockResolvedValue({ sync_url: '', effective_url: '', env_override: false })
    apiMock.saveMyKeySyncConfig.mockImplementation(async (url: string) => ({
      sync_url: url ? `https://${url.replace(/^https?:\/\//, '').replace(/\/+$/, '')}` : '',
      effective_url: url ? `https://${url.replace(/^https?:\/\//, '').replace(/\/+$/, '')}` : '',
      env_override: false,
    }))
    apiMock.myKeySyncKey.mockResolvedValue({
      key_configured: true,
      key_source: 'builtin',
      key_preview: 'demo***key1',
      has_custom_key: false,
      has_builtin_key: true,
    })
    apiMock.saveMyKeySyncKey.mockImplementation(async (payload: { sync_key?: string; clear?: boolean }) => (
      payload.clear
        ? {
            key_configured: true,
            key_source: 'builtin',
            key_preview: 'demo***key1',
            has_custom_key: false,
            has_builtin_key: true,
          }
        : {
            key_configured: true,
            key_source: 'config',
            key_preview: 'cust***9999',
            has_custom_key: true,
            has_builtin_key: true,
          }
    ))
    updateApiMock.proxy.mockResolvedValue({
      proxy: '',
      effective_proxy: '',
      env_override: false,
    })
    updateApiMock.saveProxy.mockImplementation(async (proxy: string) => ({
      proxy: proxy ? (proxy.includes('://') ? proxy : `http://${proxy}`) : '',
      effective_proxy: proxy ? (proxy.includes('://') ? proxy : `http://${proxy}`) : '',
      env_override: false,
    }))
    antiApiMock.acpConfig.mockResolvedValue({
      saved_path: null,
      saved_exists: true,
      resolved_path: 'C:/bin/agy.exe',
      resolved_source: 'home',
      env_override: false,
      version: '1.5.18',
      supports_steering: true,
      recorded: null,
    })
    antiApiMock.discoverAcp.mockResolvedValue({
      candidates: [
        {
          path: 'C:/bin/agy.exe',
          source: 'home',
          exists: true,
          valid: true,
          version: '1.5.18',
          supports_steering: true,
          error: null,
        },
      ],
      config: {
        saved_path: 'C:/bin/agy.exe',
        saved_exists: true,
        resolved_path: 'C:/bin/agy.exe',
        resolved_source: 'config',
        env_override: false,
        version: '1.5.18',
        supports_steering: true,
        recorded: { version: '1.5.18', supports_steering: true, checked_at: '2026-11-28T05:30:00Z' },
      },
    })
    antiApiMock.saveAcpConfig.mockImplementation(async (agyPath: string) => ({
      saved_path: agyPath || null,
      saved_exists: true,
      resolved_path: agyPath || 'C:/bin/agy.exe',
      resolved_source: agyPath ? 'config' : 'home',
      env_override: false,
      version: '1.5.18',
      supports_steering: true,
      recorded: agyPath ? { version: '1.5.18', supports_steering: true, checked_at: '2026-11-28T05:30:00Z' } : null,
    }))
    host = document.createElement('div')
    document.body.appendChild(host)
    root = createRoot(host)
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  })

  afterEach(async () => {
    await act(async () => { root.unmount() })
    host.remove()
    client.clear()
    vi.restoreAllMocks()
  })

  const settle = async () => { await act(async () => { await new Promise((r) => setTimeout(r, 40)) }) }
  const waitUntil = async (check: () => boolean) => {
    for (let i = 0; i < 30; i += 1) {
      if (check()) return
      await settle()
    }
  }

  it('loads, saves, and clears the local sync domain from Settings', async () => {
    client.setQueryData(queryKeys.setup, { configured: true, ga_root: 'D:/ga', python_path: 'python' })
    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <Settings />
        </QueryClientProvider>,
      )
      await settle()
    })

    const syncTab = host.querySelector('#settings-tab-sync') as HTMLButtonElement
    expect(syncTab).toBeTruthy()
    await act(async () => { syncTab.click(); await settle() })

    const panel = host.querySelector('#settings-panel-sync')!
    expect(panel.textContent).toContain('未配置')

    const input = panel.querySelector('input[aria-label="同步服务域名"]') as HTMLInputElement
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    await act(async () => {
      setter.call(input, 'sync.example.com')
      input.dispatchEvent(new Event('input', { bubbles: true }))
      input.dispatchEvent(new Event('change', { bubbles: true }))
    })

    const form = panel.querySelector('form')!
    await act(async () => {
      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await settle()
    })

    expect(apiMock.saveMyKeySyncConfig).toHaveBeenCalledWith('sync.example.com')
    expect(panel.textContent).toContain('已配置')

    const clearBtn = Array.from(panel.querySelectorAll('button')).find((b) => b.textContent === '清空')!
    await act(async () => { clearBtn.click(); await settle() })
    expect(apiMock.saveMyKeySyncConfig).toHaveBeenLastCalledWith('')
    expect(panel.textContent).toContain('未配置')
  })

  it('shows built-in sync key status, allows custom key override, and configures dedicated download proxy', async () => {
    client.setQueryData(queryKeys.setup, { configured: true, ga_root: 'D:/ga', python_path: 'python' })
    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <Settings />
        </QueryClientProvider>,
      )
      await settle()
    })

    await act(async () => { (host.querySelector('#settings-tab-sync') as HTMLButtonElement).click(); await settle() })
    const syncPanel = host.querySelector('#settings-panel-sync')!
    expect(syncPanel.textContent).toContain('已内置')
    expect(syncPanel.textContent).toContain('demo***key1')

    const keyInput = syncPanel.querySelector('input[aria-label="同步密钥"]') as HTMLInputElement
    const proxyInput = syncPanel.querySelector('input[aria-label="下载专属代理"]') as HTMLInputElement
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    await act(async () => {
      setter.call(keyInput, 'custom-secret-9999')
      keyInput.dispatchEvent(new Event('input', { bubbles: true }))
      setter.call(proxyInput, 'http://127.0.0.1:7890')
      proxyInput.dispatchEvent(new Event('input', { bubbles: true }))
    })

    await act(async () => {
      keyInput.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      proxyInput.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await settle()
    })

    expect(apiMock.saveMyKeySyncKey).toHaveBeenCalledWith({ sync_key: 'custom-secret-9999' })
    expect(updateApiMock.saveProxy).toHaveBeenCalledWith('http://127.0.0.1:7890')
    expect(syncPanel.textContent).toContain('已自定义覆盖')
    expect(syncPanel.textContent).toContain('已启用专属代理')

    const restoreDefaultBtn = Array.from(syncPanel.querySelectorAll('button')).find((b) => b.textContent === '恢复默认')!
    await act(async () => { restoreDefaultBtn.click(); await settle() })
    expect(apiMock.saveMyKeySyncKey).toHaveBeenLastCalledWith({ clear: true })

    await act(async () => { (host.querySelector('#settings-tab-updates') as HTMLButtonElement).click(); await settle() })
    const updatesPanel = host.querySelector('#settings-panel-updates')!
    expect(updatesPanel.textContent).toContain('下载专属代理')
    expect((updatesPanel.querySelector('input[aria-label="下载专属代理"]') as HTMLInputElement).value).toBe('http://127.0.0.1:7890')
  })

  it('discovers, records, and clears Agy ACP executable from general settings', async () => {
    client.setQueryData(queryKeys.setup, { configured: true, ga_root: 'D:/ga', python_path: 'python' })
    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <Settings />
        </QueryClientProvider>,
      )
      await settle()
    })

    const panel = host.querySelector('#settings-panel-general')!
    await waitUntil(() => panel.textContent?.includes('自动发现') ?? false)
    expect(panel.textContent).toContain('Agy ACP 可执行文件')
    expect(panel.textContent).toContain('自动发现')
    expect(panel.textContent).toContain('v1.5.18')

    const scanBtn = Array.from(panel.querySelectorAll('button')).find((b) => b.textContent?.includes('扫描发现'))!
    await act(async () => { scanBtn.click(); await settle() })
    await waitUntil(() => panel.textContent?.includes('本机扫描结果') ?? false)
    expect(antiApiMock.discoverAcp).toHaveBeenCalledWith(true)
    expect(panel.textContent).toContain('已记录')
    expect(panel.textContent).toContain('本机扫描结果（1 项）')

    const clearBtn = Array.from(panel.querySelectorAll('button')).find((b) => b.textContent === '清除记录')!
    await act(async () => { clearBtn.click(); await settle() })
    expect(antiApiMock.saveAcpConfig).toHaveBeenLastCalledWith('')
  })
})
