// @vitest-environment jsdom

import { act, type ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import Settings from './Settings'
import { queryKeys } from '@/queries/queryKeys'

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
  saveMyKeyWriteKey: vi.fn(),
  myKeyAutoSync: vi.fn(),
  setMyKeyAutoSync: vi.fn(),
  testMyKeySyncConnection: vi.fn(),
  exportMyKeyOnboarding: vi.fn(),
  importMyKeyOnboarding: vi.fn(),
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

const networkApiMock = vi.hoisted(() => ({
  status: vi.fn(),
  save: vi.fn(),
  probeAgy: vi.fn(),
}))

vi.mock('@/api/client', () => ({ api: apiMock, antiApi: antiApiMock, networkApi: networkApiMock, updateApi: updateApiMock }))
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
    networkApiMock.status.mockResolvedValue({
      system_proxy: '',
      system_proxy_source: null,
      system_pac_detected: false,
      download_proxy: '',
      effective_download_proxy: '',
      download_env_override: false,
      agy_mode: 'system',
      agy_proxy: '',
      effective_agy_proxy: '',
      agy_env_override: false,
      agy_probe: {
        ok: false,
        reason: 'proxy_missing',
        source: null,
        mode: 'system',
        display: '',
        message: '未开启代理',
      },
      mykey_sync_mode: 'direct',
      nova_mode: 'direct',
      channels: [],
    })
    apiMock.setupStatus.mockResolvedValue({ configured: true, ga_root: 'D:/ga', python_path: 'python' })
    apiMock.chatRetryConfig.mockResolvedValue({ enabled: true, max_attempts: 2 })
    apiMock.myKeySyncConfig.mockResolvedValue({ sync_url: '', effective_url: '', env_override: false })
    apiMock.saveMyKeySyncConfig.mockImplementation(async (url: string) => ({
      sync_url: url ? `https://${url.replace(/^https?:\/\//, '').replace(/\/+$/, '')}` : '',
      effective_url: url ? `https://${url.replace(/^https?:\/\//, '').replace(/\/+$/, '')}` : '',
      env_override: false,
    }))
    apiMock.myKeySyncKey.mockResolvedValue({
      key_configured: false,
      key_source: 'none',
      key_preview: '',
      has_custom_key: false,
      has_builtin_key: false,
      write_key_configured: false,
      write_key_source: 'none',
      write_key_preview: '',
      has_custom_write_key: false,
      can_upload: false,
    })
    apiMock.saveMyKeySyncKey.mockImplementation(async (payload: { sync_key?: string; clear?: boolean }) => (
      payload.clear
        ? {
            key_configured: false,
            key_source: 'none',
            key_preview: '',
            has_custom_key: false,
            has_builtin_key: false,
            write_key_configured: false,
            write_key_source: 'none',
            write_key_preview: '',
            has_custom_write_key: false,
            can_upload: false,
          }
        : {
            key_configured: true,
            key_source: 'wincred',
            key_preview: 'cust***9999',
            has_custom_key: true,
            has_builtin_key: false,
            write_key_configured: false,
            write_key_source: 'none',
            write_key_preview: '',
            has_custom_write_key: false,
            can_upload: false,
          }
    ))
    apiMock.saveMyKeyWriteKey.mockImplementation(async (payload: { write_token?: string; clear?: boolean }) => (
      payload.clear
        ? {
            key_configured: true,
            key_source: 'wincred',
            key_preview: 'cust***9999',
            has_custom_key: true,
            has_builtin_key: false,
            write_key_configured: false,
            write_key_source: 'none',
            write_key_preview: '',
            has_custom_write_key: false,
            can_upload: false,
          }
        : {
            key_configured: true,
            key_source: 'wincred',
            key_preview: 'cust***9999',
            has_custom_key: true,
            has_builtin_key: false,
            write_key_configured: true,
            write_key_source: 'wincred',
            write_key_preview: 'admi***7777',
            has_custom_write_key: true,
            can_upload: true,
          }
    ))
    apiMock.myKeyAutoSync.mockResolvedValue({
      enabled: false,
      mode: 'auto',
      running: false,
      schedule: '每天 12:00（本机时间）',
      message: '尚未检查',
    })
    apiMock.setMyKeyAutoSync.mockImplementation(async (enabled: boolean, mode?: 'auto' | 'notify') => ({
      enabled,
      mode: mode ?? 'auto',
      running: false,
      schedule: '每天 12:00（本机时间）',
      message: enabled ? '每日自动同步已开启' : '已关闭',
    }))
    apiMock.testMyKeySyncConnection.mockResolvedValue({
      ok: true,
      can_upload: true,
      steps: [
        { id: 'url', label: '同步地址', ok: true, detail: 'https://sync.example.com' },
        { id: 'network', label: '连接与 TLS', ok: true, detail: '直连可达（120 ms，源站 sv）' },
      ],
    })
    apiMock.exportMyKeyOnboarding.mockResolvedValue({ code: 'gamk1:test-onboarding-payload' })
    apiMock.importMyKeyOnboarding.mockResolvedValue({
      config: { sync_url: 'https://sync.imported.example', effective_url: 'https://sync.imported.example', env_override: false },
      key: {
        key_configured: true,
        key_source: 'wincred',
        key_preview: 'impo***1234',
        has_custom_key: true,
        has_builtin_key: false,
        write_key_configured: false,
        write_key_source: 'none',
        write_key_preview: '',
        has_custom_write_key: false,
        can_upload: false,
      },
    })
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
      candidates: [],
      config: {
        saved_path: 'C:/bin/agy.exe',
        saved_exists: true,
        resolved_path: 'C:/bin/agy.exe',
        resolved_source: 'config',
        env_override: false,
        version: '1.5.18',
        supports_steering: true,
        recorded: null,
      },
    })
    antiApiMock.saveAcpConfig.mockResolvedValue({
      saved_path: null,
      saved_exists: true,
      resolved_path: 'C:/bin/agy.exe',
      resolved_source: 'home',
      env_override: false,
      version: '1.5.18',
      supports_steering: true,
      recorded: null,
    })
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
  const setInput = async (input: HTMLInputElement, value: string) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    await act(async () => {
      setter.call(input, value)
      input.dispatchEvent(new Event('input', { bubbles: true }))
      input.dispatchEvent(new Event('change', { bubbles: true }))
    })
  }

  it('keeps download proxy in Updates only and supports read/write keys, connection test, and single onboarding code', async () => {
    client.setQueryData(queryKeys.setup, { configured: true, ga_root: 'D:/ga', python_path: 'python' })
    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <Settings />
        </QueryClientProvider>,
      )
      await settle()
    })

    await act(async () => { (host.querySelector('#settings-tab-sync') as HTMLButtonElement).click() })
    await settle()
    const syncPanel = host.querySelector('#settings-panel-sync')!
    expect(syncPanel.querySelector('input[aria-label="下载专属代理"]')).toBeNull()
    expect(syncPanel.textContent).not.toContain('已内置')

    // Save domain + run connection test
    const urlInput = syncPanel.querySelector('input[aria-label="同步服务域名"]') as HTMLInputElement
    await setInput(urlInput, 'sync.example.com')
    await act(async () => {
      urlInput.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await settle()
    })
    expect(apiMock.saveMyKeySyncConfig).toHaveBeenCalledWith('sync.example.com')

    const testBtn = Array.from(syncPanel.querySelectorAll('button')).find((b) => b.textContent?.includes('测试连接'))!
    await act(async () => { testBtn.click(); await settle() })
    expect(apiMock.testMyKeySyncConnection).toHaveBeenCalledTimes(1)
    expect(syncPanel.textContent).toContain('直连可达（120 ms，源站 sv）')

    // Save read key -> read-only permission
    const keyInput = syncPanel.querySelector('input[aria-label="同步密钥"]') as HTMLInputElement
    await setInput(keyInput, 'custom-secret-9999')
    await act(async () => {
      keyInput.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await settle()
    })
    expect(apiMock.saveMyKeySyncKey).toHaveBeenCalledWith({ sync_key: 'custom-secret-9999' })
    expect(syncPanel.textContent).toContain('Windows 凭据管理器')
    expect(syncPanel.textContent).toContain('只读权限（仅下载）')

    // Save write token -> read-write permission
    const writeInput = syncPanel.querySelector('input[aria-label="高级上传口令"]') as HTMLInputElement
    await setInput(writeInput, 'admin-write-7777')
    await act(async () => {
      writeInput.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await settle()
    })
    expect(apiMock.saveMyKeyWriteKey).toHaveBeenCalledWith({ write_token: 'admin-write-7777' })
    expect(syncPanel.textContent).toContain('读写权限（可上传）')

    // Single read-only onboarding code export + import
    const exportBtn = Array.from(syncPanel.querySelectorAll('button')).find((b) => b.textContent?.includes('复制只读接入码'))!
    await act(async () => { exportBtn.click(); await settle() })
    expect(apiMock.exportMyKeyOnboarding).toHaveBeenCalledTimes(1)
    expect((syncPanel.querySelector('input[aria-label="已导出的只读接入码"]') as HTMLInputElement).value).toBe('gamk1:test-onboarding-payload')

    const importInput = syncPanel.querySelector('input[aria-label="导入接入码"]') as HTMLInputElement
    await setInput(importInput, 'gamk1:test-onboarding-payload')
    await act(async () => {
      importInput.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await settle()
    })
    expect(apiMock.importMyKeyOnboarding).toHaveBeenCalledWith('gamk1:test-onboarding-payload')
    expect(urlInput.value).toBe('https://sync.imported.example')

    // Download proxy card remains available in Updates tab
    await act(async () => { (host.querySelector('#settings-tab-updates') as HTMLButtonElement).click() })
    await settle()
    const updatesPanel = host.querySelector('#settings-panel-updates')!
    expect(updatesPanel.querySelector('input[aria-label="下载专属代理"]')).toBeTruthy()
  })

  it('allows configuring and resetting Agy auto-compaction override in General settings', async () => {
    client.setQueryData(queryKeys.setup, { configured: true, ga_root: 'D:/ga', python_path: 'python' })
    antiApiMock.saveAcpConfig.mockImplementation(async (patch: { auto_compact_override?: string }) => ({
      saved_path: null,
      saved_exists: true,
      resolved_path: 'C:/bin/agy.exe',
      resolved_source: 'home',
      env_override: false,
      version: '1.5.21',
      supports_steering: true,
      recorded: null,
      auto_compact_override: patch.auto_compact_override ? patch.auto_compact_override : null,
      effective_auto_compact_override: patch.auto_compact_override ? patch.auto_compact_override : null,
      auto_compact_env_override: false,
    }))

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <Settings />
        </QueryClientProvider>,
      )
      await settle()
    })
    await settle()

    const compactSection = host.querySelector('[data-anti-auto-compact-section]')!
    expect(compactSection.textContent).not.toContain('%')
    const compactInput = host.querySelector('input[aria-label="Agy 自动压缩阈值"]') as HTMLInputElement
    expect(compactInput).toBeTruthy()
    expect(compactInput.placeholder).not.toContain('%')

    // Reject percentage input on client side without calling backend
    await setInput(compactInput, '80%')
    await act(async () => {
      compactInput.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await settle()
    })
    expect(antiApiMock.saveAcpConfig).not.toHaveBeenCalled()

    await setInput(compactInput, '800K')
    await act(async () => {
      compactInput.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await settle()
    })
    expect(antiApiMock.saveAcpConfig).toHaveBeenCalledWith({ auto_compact_override: '800K' })
    expect(host.textContent).toContain('已配置 · 800K')

    const presetBtn = Array.from(host.querySelectorAll('[data-anti-auto-compact-section] button')).find(
      (b) => b.textContent?.trim() === '850K',
    ) as HTMLButtonElement
    await act(async () => { presetBtn.click(); await settle() })
    expect(antiApiMock.saveAcpConfig).toHaveBeenCalledWith({ auto_compact_override: '850K' })

    const resetBtn = Array.from(host.querySelectorAll('[data-anti-auto-compact-section] button')).find(
      (b) => b.textContent?.includes('恢复默认'),
    ) as HTMLButtonElement
    await act(async () => { resetBtn.click(); await settle() })
    expect(antiApiMock.saveAcpConfig).toHaveBeenCalledWith({ auto_compact_override: '' })
    expect(host.textContent).toContain('官方默认')
  })
})
