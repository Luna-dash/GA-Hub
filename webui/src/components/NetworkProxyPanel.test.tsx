// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { NetworkProxyPanel } from './NetworkProxyPanel'
import { networkApi, type NetworkGovernanceConfig } from '@/api/client'

vi.mock('@/api/client', () => ({
  networkApi: {
    status: vi.fn(),
    save: vi.fn(),
    probeAgy: vi.fn(),
  },
}))

const baseConfig: NetworkGovernanceConfig = {
  system_proxy: 'http://127.0.0.1:7890',
  system_proxy_source: 'system_registry',
  system_pac_detected: false,
  download_proxy: '',
  effective_download_proxy: '',
  download_env_override: false,
  agy_mode: 'system',
  agy_proxy: '',
  effective_agy_proxy: 'http://127.0.0.1:7890',
  agy_env_override: false,
  agy_probe: {
    ok: true,
    reason: null,
    source: 'system_registry',
    mode: 'system',
    display: 'http://127.0.0.1:7890',
    message: 'Agy 代理已就绪：http://127.0.0.1:7890',
  },
  mykey_sync_mode: 'direct',
  nova_mode: 'direct',
  channels: [
    {
      id: 'agy',
      label: 'Agy ACP（对话 / 额度 / 登录）',
      requirement: 'mandatory',
      effective_mode: 'proxy',
      effective_proxy: 'http://127.0.0.1:7890',
      detail: 'Agy 代理已就绪：http://127.0.0.1:7890',
    },
    {
      id: 'loopback',
      label: '本机内部通信（Sidecar / 引擎 / 网关）',
      requirement: 'always_direct',
      effective_mode: 'direct',
      effective_proxy: '',
      detail: '永久强制直连 127.0.0.1 / localhost',
    },
  ],
}

let host: HTMLDivElement
let root: Root
let client: QueryClient

(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

async function settle() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
    await Promise.resolve()
  })
}

async function mount() {
  await act(async () => {
    root.render(
      <QueryClientProvider client={client}>
        <NetworkProxyPanel />
      </QueryClientProvider>,
    )
  })
  await vi.waitFor(() => {
    expect(host.textContent).toContain('Agy ACP 代理')
  })
}

function setInput(input: HTMLInputElement, value: string) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

function button(text: string): HTMLButtonElement {
  return Array.from(host.querySelectorAll('button')).find((b) => b.textContent?.includes(text)) as HTMLButtonElement
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(networkApi.status).mockResolvedValue(baseConfig)
  vi.mocked(networkApi.save).mockImplementation(async (patch) => ({
    ...baseConfig,
    agy_mode: patch.agy_mode ?? baseConfig.agy_mode,
    agy_proxy: patch.agy_proxy ?? baseConfig.agy_proxy,
    download_proxy: patch.download_proxy ?? baseConfig.download_proxy,
    mykey_sync_mode: patch.mykey_sync_mode ?? baseConfig.mykey_sync_mode,
    nova_mode: patch.nova_mode ?? baseConfig.nova_mode,
    effective_agy_proxy: patch.agy_proxy ?? baseConfig.effective_agy_proxy,
    effective_download_proxy: patch.download_proxy ?? baseConfig.effective_download_proxy,
  }))
  vi.mocked(networkApi.probeAgy).mockResolvedValue(baseConfig.agy_probe)
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  client.clear()
  host.remove()
})

describe('NetworkProxyPanel', () => {
  it('removes redundant channel matrix cards while keeping compact proxy governance status', async () => {
    await mount()
    expect(host.textContent).toContain('系统代理（Windows 系统代理）')
    expect(host.textContent).toContain('Agy ACP 代理')
    expect(host.textContent).toContain('已就绪 · http://127.0.0.1:7890')
    expect(host.textContent).toContain('跟随系统：http://127.0.0.1:7890')
    expect(host.textContent).not.toContain('全应用出站通道总览')
    expect(host.querySelector('input[aria-label="Agy 专用代理地址"]')).toBeNull()
  })

  it('reveals custom Agy input without a premature PUT, saves with custom mode, and clears cleanly', async () => {
    await mount()
    await act(async () => button('使用专用代理').click())
    expect(networkApi.save).not.toHaveBeenCalled()

    const agyInput = host.querySelector('input[aria-label="Agy 专用代理地址"]') as HTMLInputElement
    expect(agyInput).toBeTruthy()
    await act(async () => setInput(agyInput, 'http://127.0.0.1:7891'))
    await act(async () => {
      agyInput.closest('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    })
    await settle()
    expect(networkApi.save).toHaveBeenCalledWith({
      agy_mode: 'custom',
      agy_proxy: 'http://127.0.0.1:7891',
    })

    const clearBtn = host.querySelectorAll('button')
    const agyClear = Array.from(clearBtn).find((b) => b.textContent?.trim() === '清空')!
    await act(async () => agyClear.click())
    await settle()
    expect(networkApi.save).toHaveBeenLastCalledWith({
      agy_mode: 'system',
      agy_proxy: '',
    })
  })

  it('supports saving/clearing download proxy and updating direct-default channel policies', async () => {
    await mount()
    const dlInput = host.querySelector('input[aria-label="更新下载代理地址"]') as HTMLInputElement
    const dlForm = dlInput.closest('form')!
    const dlSave = dlForm.querySelector('button[type="submit"]') as HTMLButtonElement
    expect(dlSave.disabled).toBe(true)

    await act(async () => setInput(dlInput, 'http://127.0.0.1:8888'))
    expect(dlSave.disabled).toBe(false)
    await act(async () => {
      dlForm.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    })
    await settle()
    expect(networkApi.save).toHaveBeenCalledWith({ download_proxy: 'http://127.0.0.1:8888' })

    const dlClear = Array.from(dlForm.querySelectorAll('button')).find((b) => b.textContent?.trim() === '清空')!
    await act(async () => dlClear.click())
    await settle()
    expect(networkApi.save).toHaveBeenLastCalledWith({ download_proxy: '' })

    const mykeySelect = host.querySelector('select[aria-label="MyKey 云端同步代理策略"]') as HTMLSelectElement
    await act(async () => {
      mykeySelect.value = 'updates_proxy'
      mykeySelect.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await settle()
    expect(networkApi.save).toHaveBeenLastCalledWith({ mykey_sync_mode: 'updates_proxy' })
  })
})
