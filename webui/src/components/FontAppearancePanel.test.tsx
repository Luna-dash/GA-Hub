// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { FontAppearancePanel } from './FontAppearancePanel'
import type { FontSettings } from '@/api/client'
import { dialog } from '@/stores/dialogStore'

const fontApiMock = vi.hoisted(() => ({
  settings: vi.fn(),
  download: vi.fn(),
  downloadAll: vi.fn(),
  activate: vi.fn(),
  deletePack: vi.fn(),
  updatePreferences: vi.fn(),
  importFile: vi.fn(),
}))

const fontLoaderMock = vi.hoisted(() => ({
  applyFontSettings: vi.fn(async () => {}),
  applyLiveWeightVars: vi.fn(),
  clearCardSpecimenFaces: vi.fn(),
  clearPreviewFontFaces: vi.fn(),
  loadCardSpecimenPack: vi.fn(async (packId: string) =>
    packId === 'system' ? null : `'GA Card ${packId}'`,
  ),
  loadPreviewRolePack: vi.fn(async (role: 'cjk' | 'latin' | 'mono', packId: string) =>
    packId === 'system' ? null : `'GA Preview ${role.toUpperCase()} ${packId}'`,
  ),
}))

vi.mock('@/api/client', async () => {
  const actual = await vi.importActual<typeof import('@/api/client')>('@/api/client')
  return { ...actual, fontApi: fontApiMock }
})
vi.mock('@/utils/fontLoader', async () => {
  const actual = await vi.importActual<typeof import('@/utils/fontLoader')>('@/utils/fontLoader')
  return {
    ...actual,
    applyFontSettings: fontLoaderMock.applyFontSettings,
    applyLiveWeightVars: fontLoaderMock.applyLiveWeightVars,
    clearCardSpecimenFaces: fontLoaderMock.clearCardSpecimenFaces,
    clearPreviewFontFaces: fontLoaderMock.clearPreviewFontFaces,
    loadCardSpecimenPack: fontLoaderMock.loadCardSpecimenPack,
    loadPreviewRolePack: fontLoaderMock.loadPreviewRolePack,
  }
})

;(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const baseSettings: FontSettings = {
  active_cjk_pack: 'system',
  active_latin_pack: 'system',
  active_mono_pack: 'system',
  ui_font_pack: 'system',
  body_weight: 400,
  bold_weight: 600,
  packs: [
    {
      id: 'lxgw',
      role: 'cjk',
      name: '霞鹜文楷',
      license: 'OFL-1.1',
      mode: 'enhanced',
      summary: '清晰易读',
      installed: true,
      active: false,
      removable: true,
      installed_bytes: 2_000_000,
      approx_bytes: 2_000_000,
      variable: true,
      weight_range: '100 900',
      category: '屏显阅读',
    },
  ],
  download: null,
}

describe('FontAppearancePanel', () => {
  let host: HTMLDivElement
  let root: Root
  let client: QueryClient

  beforeEach(() => {
    vi.resetAllMocks()
    fontApiMock.settings.mockResolvedValue(baseSettings)
    fontLoaderMock.applyFontSettings.mockResolvedValue(undefined)
    fontLoaderMock.loadCardSpecimenPack.mockImplementation(async (packId) =>
      packId === 'system' ? null : `'GA Card ${packId}'`,
    )
    fontLoaderMock.loadPreviewRolePack.mockImplementation(async (role, packId) =>
      packId === 'system' ? null : `'GA Preview ${role.toUpperCase()} ${packId}'`,
    )
    host = document.createElement('div')
    document.body.appendChild(host)
    root = createRoot(host)
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  })

  afterEach(async () => {
    await act(async () => root.unmount())
    client.clear()
    host.remove()
  })

  const renderPanel = async () => {
    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <FontAppearancePanel />
        </QueryClientProvider>,
      )
    })
    await act(async () => { await new Promise((r) => setTimeout(r, 20)) })
  }

  const button = (text: string) =>
    Array.from(host.querySelectorAll<HTMLButtonElement>('button')).find((b) => b.textContent?.trim() === text)!

  it('shows 启用中… and 移除中… loading states and disables sibling actions while busy', async () => {
    let resolveActivate!: (next: FontSettings) => void
    let resolveDelete!: (next: FontSettings) => void
    fontApiMock.activate.mockImplementation(() => new Promise<FontSettings>((resolve) => { resolveActivate = resolve }))
    fontApiMock.deletePack.mockImplementation(() => new Promise<FontSettings>((resolve) => { resolveDelete = resolve }))

    await renderPanel()

    await act(async () => { button('启用').click() })
    expect(fontApiMock.activate).toHaveBeenCalledTimes(1)
    expect(button('启用中…').disabled).toBe(true)
    expect(button('移除').disabled).toBe(true)

    await act(async () => { resolveActivate(baseSettings); await Promise.resolve() })
    expect(button('启用').disabled).toBe(false)

    const confirmSpy = vi.spyOn(dialog, 'confirm').mockResolvedValueOnce(false).mockResolvedValueOnce(true)
    try {
      await act(async () => { button('移除').click(); await Promise.resolve() })
      expect(confirmSpy).toHaveBeenCalledTimes(1)
      expect(fontApiMock.deletePack).not.toHaveBeenCalled()

      await act(async () => { button('移除').click(); await Promise.resolve() })
      expect(confirmSpy).toHaveBeenCalledTimes(2)
      expect(fontApiMock.deletePack).toHaveBeenCalledTimes(1)
      expect(button('移除中…').disabled).toBe(true)
      expect(button('启用').disabled).toBe(true)

      await act(async () => { resolveDelete({ ...baseSettings, packs: [] }); await Promise.resolve() })
    } finally {
      confirmSpy.mockRestore()
    }
  })

  it('guards all async actions against same-tick rapid double-clicks and unlocks cleanly on rejection', async () => {
    const withDownloadable: FontSettings = {
      active_cjk_pack: 'lxgw',
      active_latin_pack: 'system',
      active_mono_pack: 'system',
      ui_font_pack: 'system',
      body_weight: 400,
      bold_weight: 600,
      packs: [
        ...baseSettings.packs.map((p) => ({ ...p, active: true })),
        {
          id: 'noto-sans-sc',
          role: 'cjk',
          name: 'Noto Sans SC',
          license: 'OFL-1.1',
          mode: 'enhanced',
          summary: '可变黑体',
          installed: false,
          active: false,
          removable: false,
          installed_bytes: 0,
          approx_bytes: 4_500_000,
          variable: true,
          weight_range: '100 900',
          category: '无衬线',
        },
      ],
      download: null,
    }
    fontApiMock.settings.mockResolvedValue(withDownloadable)

    let rejectActivate!: (err: Error) => void
    let rejectDelete!: (err: Error) => void
    let rejectDownload!: (err: Error) => void
    let resolveImport!: (next: FontSettings) => void
    fontApiMock.activate.mockImplementation(() => new Promise((_, reject) => { rejectActivate = reject }))
    fontApiMock.deletePack.mockImplementation(() => new Promise((_, reject) => { rejectDelete = reject }))
    fontApiMock.download.mockImplementation(() => new Promise((_, reject) => { rejectDownload = reject }))
    fontApiMock.importFile.mockImplementation(() => new Promise<FontSettings>((resolve) => { resolveImport = resolve }))

    await renderPanel()

    // 1. handleActivate same-tick double-click + disables 导入本地字体… + rejection unlocks
    const sysBtn = button('切回系统默认')
    await act(async () => {
      sysBtn.click()
      sysBtn.click()
    })
    expect(fontApiMock.activate).toHaveBeenCalledTimes(1)
    expect(button('导入本地字体…').disabled).toBe(true)
    await act(async () => { rejectActivate(new Error('activate fail')); await Promise.resolve() })
    expect(button('导入本地字体…').disabled).toBe(false)

    // 2. handleDelete same-tick double-click (before dialog.confirm resolves) + rejection unlocks
    const confirmDeleteSpy = vi.spyOn(dialog, 'confirm').mockResolvedValue(true)
    try {
      const delBtn = button('移除')
      await act(async () => {
        delBtn.click()
        delBtn.click()
        await Promise.resolve()
      })
      expect(confirmDeleteSpy).toHaveBeenCalledTimes(1)
      expect(fontApiMock.deletePack).toHaveBeenCalledTimes(1)
      expect(button('导入本地字体…').disabled).toBe(true)
      await act(async () => { rejectDelete(new Error('delete fail')); await Promise.resolve() })
      expect(button('导入本地字体…').disabled).toBe(false)
    } finally {
      confirmDeleteSpy.mockRestore()
    }

    // 3. handleDownload same-tick double-click + rejection unlocks
    const dlBtn = button('下载并启用')
    await act(async () => {
      dlBtn.click()
      dlBtn.click()
    })
    expect(fontApiMock.download).toHaveBeenCalledTimes(1)
    expect(button('导入本地字体…').disabled).toBe(true)
    await act(async () => { rejectDownload(new Error('download fail')); await Promise.resolve() })
    expect(button('导入本地字体…').disabled).toBe(false)

    // 4. handleImportChange disables pack and weight slider controls while importing
    const fileInput = host.querySelector<HTMLInputElement>('input[type="file"]')!
    const fontFile = new File(['font'], 'custom.woff2', { type: 'font/woff2' })
    Object.defineProperty(fileInput, 'files', { value: [fontFile], configurable: true })
    await act(async () => {
      fileInput.dispatchEvent(new Event('change', { bubbles: true }))
    })
    expect(fontApiMock.importFile).toHaveBeenCalledTimes(1)
    expect(button('导入中…').disabled).toBe(true)
    expect(host.querySelector<HTMLInputElement>('input[aria-label="正文字重无级调节"]')!.disabled).toBe(true)
    expect(button('下载并启用').disabled).toBe(true)
    expect(button('移除').disabled).toBe(true)
    expect(button('切回系统默认').disabled).toBe(true)
    await act(async () => { resolveImport(withDownloadable); await Promise.resolve() })
    expect(button('导入本地字体…').disabled).toBe(false)
    expect(host.querySelector<HTMLInputElement>('input[aria-label="正文字重无级调节"]')!.disabled).toBe(false)
  })

  it('renders QueryLoadState with retry on fontsQuery error and recovers on click', async () => {
    fontApiMock.settings.mockRejectedValueOnce({ body: { detail: '字体目录未挂载' } })

    await renderPanel()

    expect(host.querySelector('[role="alert"]')?.textContent).toContain('字体列表加载失败：字体目录未挂载')
    const retryBtn = Array.from(host.querySelectorAll('button')).find(b => b.textContent === '重试')!
    expect(retryBtn.type).toBe('button')

    fontApiMock.settings.mockResolvedValueOnce({
      active_cjk_pack: 'system',
      packs: [{
        id: 'harmonyos-sans-sc',
        name: 'HarmonyOS Sans SC',
        summary: 'test pack',
        license: 'OSS',
        mode: 'enhanced',
        approx_bytes: 1024,
        installed: false,
        installed_bytes: 0,
        active: false,
        removable: false,
      }],
      download: null,
    } as never)

    await act(async () => { retryBtn.click(); await new Promise(r => setTimeout(r, 20)) })
    expect(host.querySelector('[role="alert"]')).toBeNull()
    expect(host.textContent).toContain('HarmonyOS Sans SC')
  })

  it('previews CJK, Latin, and Mono roles independently without applying globally', async () => {
    fontApiMock.settings.mockResolvedValue({
      ...baseSettings,
      packs: [
        ...baseSettings.packs,
        {
          id: 'noto-serif-sc',
          role: 'cjk',
          name: 'Noto Serif SC 可变体',
          license: 'OFL-1.1',
          mode: 'enhanced',
          summary: '人文宋体',
          installed: false,
          active: false,
          removable: true,
          installed_bytes: 0,
          approx_bytes: 6_300_000,
          variable: true,
          weight_range: '100 900',
          category: '人文衬线',
        },
        {
          id: 'geist',
          role: 'latin',
          name: 'Geist 可变体',
          license: 'OFL-1.1',
          mode: 'latin-enhanced',
          summary: '线性西文',
          installed: false,
          active: false,
          removable: true,
          installed_bytes: 0,
          approx_bytes: 60_000,
          variable: true,
          weight_range: '100 900',
          category: '西文',
        },
        {
          id: 'fira-code',
          role: 'mono',
          name: 'Fira Code 可变体',
          license: 'OFL-1.1',
          mode: 'latin-enhanced',
          summary: '代码等宽',
          installed: true,
          active: false,
          removable: true,
          installed_bytes: 36_000,
          approx_bytes: 36_000,
          variable: true,
          weight_range: '300 700',
          category: '等宽',
        },
      ],
    })

    await renderPanel()

    const canvas = () => host.querySelector<HTMLElement>('[data-font-preview-canvas]')!
    expect(canvas().dataset.previewCjk).toBe('system')
    expect(canvas().dataset.previewLatin).toBe('system')
    expect(canvas().dataset.previewMono).toBe('system')
    expect(canvas().textContent).toContain('当前生效中')

    // 1. Click installed CJK card -> previews immediately without calling activate
    const lxgwBtn = host.querySelector<HTMLButtonElement>('[data-font-card="lxgw"] button[aria-pressed]')!
    await act(async () => {
      lxgwBtn.click()
      await Promise.resolve()
    })
    expect(fontApiMock.activate).not.toHaveBeenCalled()
    expect(fontLoaderMock.loadPreviewRolePack).toHaveBeenCalledWith('cjk', 'lxgw', { installed: true })
    expect(canvas().dataset.previewCjk).toBe('lxgw')
    expect(canvas().textContent).toContain('试看中 · 尚未应用到全局')
    expect(button('应用此字体')).toBeTruthy()

    // 2. Click uninstalled CJK card -> previews remote slices without starting download
    const serifBtn = host.querySelector<HTMLButtonElement>('[data-font-card="noto-serif-sc"] button[aria-pressed]')!
    await act(async () => {
      serifBtn.click()
      await Promise.resolve()
    })
    expect(fontApiMock.download).not.toHaveBeenCalled()
    expect(fontLoaderMock.loadPreviewRolePack).toHaveBeenCalledWith('cjk', 'noto-serif-sc', { installed: false })
    expect(canvas().dataset.previewCjk).toBe('noto-serif-sc')
    expect(button('下载并应用')).toBeTruthy()

    // 3. Switch to Latin tab -> click Geist -> previews Latin alongside previewed CJK
    const latinTab = host.querySelector<HTMLButtonElement>('[data-font-role-tab="latin"]')!
    await act(async () => { latinTab.click() })
    expect(host.querySelector('[data-font-card="noto-serif-sc"]')).toBeNull()
    const geistBtn = host.querySelector<HTMLButtonElement>('[data-font-card="geist"] button[aria-pressed]')!
    await act(async () => {
      geistBtn.click()
      await Promise.resolve()
    })
    expect(canvas().dataset.previewCjk).toBe('noto-serif-sc')
    expect(canvas().dataset.previewLatin).toBe('geist')
    expect(fontLoaderMock.loadPreviewRolePack).toHaveBeenCalledWith('latin', 'geist', { installed: false })

    // 4. Switch to Mono tab -> click Fira Code -> combined 3-layer preview
    const monoTab = host.querySelector<HTMLButtonElement>('[data-font-role-tab="mono"]')!
    await act(async () => { monoTab.click() })
    const firaBtn = host.querySelector<HTMLButtonElement>('[data-font-card="fira-code"] button[aria-pressed]')!
    await act(async () => {
      firaBtn.click()
      await Promise.resolve()
    })
    expect(canvas().dataset.previewCjk).toBe('noto-serif-sc')
    expect(canvas().dataset.previewLatin).toBe('geist')
    expect(canvas().dataset.previewMono).toBe('fira-code')

    // 5. Return to active pack preview resets all three layers cleanly
    await act(async () => { button('回到当前字体').click() })
    expect(canvas().dataset.previewCjk).toBe('system')
    expect(canvas().dataset.previewLatin).toBe('system')
    expect(canvas().dataset.previewMono).toBe('system')
  })

  it('adjusts body and bold weights steplessly in live preview and persists preference changes', async () => {
    fontApiMock.updatePreferences.mockResolvedValue({
      ...baseSettings,
      body_weight: 445,
      bold_weight: 600,
    })

    await renderPanel()

    const bodySlider = host.querySelector<HTMLInputElement>('input[aria-label="正文字重无级调节"]')!
    const nativeSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    await act(async () => {
      nativeSetter.call(bodySlider, '445')
      bodySlider.dispatchEvent(new Event('input', { bubbles: true }))
      bodySlider.dispatchEvent(new Event('change', { bubbles: true }))
    })

    const canvas = host.querySelector<HTMLElement>('[data-font-preview-canvas]')!
    expect(canvas.style.getPropertyValue('--ga-body-weight')).toBe('445')
    expect(fontLoaderMock.applyLiveWeightVars).toHaveBeenCalledWith({
      bodyWeight: 445,
      boldWeight: 600,
    })

    await act(async () => { await new Promise((r) => setTimeout(r, 260)) })
    expect(fontApiMock.updatePreferences).toHaveBeenCalledWith({
      body_weight: 445,
      bold_weight: 600,
    })
  })

  it('triggers one-click batch download with synchronous double-click lock and batch progress banner', async () => {
    const withTwoUninstalled: FontSettings = {
      ...baseSettings,
      packs: [
        ...baseSettings.packs,
        {
          id: 'noto-sans-sc',
          role: 'cjk',
          name: 'Noto Sans SC 可变体',
          license: 'OFL-1.1',
          mode: 'enhanced',
          summary: '现代黑体',
          installed: false,
          active: false,
          removable: true,
          installed_bytes: 0,
          approx_bytes: 4_600_000,
          variable: true,
          weight_range: '100 900',
          category: '无衬线',
        },
        {
          id: 'inter',
          role: 'latin',
          name: 'Inter 可变体',
          license: 'OFL-1.1',
          mode: 'latin-enhanced',
          summary: '西文',
          installed: false,
          active: false,
          removable: true,
          installed_bytes: 0,
          approx_bytes: 100_000,
          variable: true,
          weight_range: '100 900',
          category: '西文',
        },
      ],
    }
    fontApiMock.settings.mockResolvedValue(withTwoUninstalled)

    let resolveBatch!: (next: FontSettings) => void
    fontApiMock.downloadAll.mockImplementation(() => new Promise<FontSettings>((resolve) => { resolveBatch = resolve }))

    await renderPanel()

    const batchBtn = button('一键下载全部 (2)')
    await act(async () => {
      batchBtn.click()
      batchBtn.click()
    })
    expect(fontApiMock.downloadAll).toHaveBeenCalledTimes(1)
    expect(button('一键下载中…').disabled).toBe(true)
    expect(button('导入本地字体…').disabled).toBe(true)

    await act(async () => {
      resolveBatch({
        ...withTwoUninstalled,
        download: {
          pack_id: 'all',
          phase: 'downloading',
          received_bytes: 1_500_000,
          total_bytes: 4_700_000,
          queue_index: 1,
          queue_total: 2,
          current_name: 'Noto Sans SC 可变体',
        },
      })
      await Promise.resolve()
    })

    expect(host.querySelector('[role="status"]')?.textContent).toContain('正在一键下载（1/2）：Noto Sans SC 可变体')
  })

  it('orders preview -> weight controls -> font selector without duplicate subtitles or strategy toggle', async () => {
    await renderPanel()

    expect(host.textContent).not.toContain('字体方案与无级字重')
    expect(host.textContent).not.toContain('加粗表现')
    expect(host.textContent).not.toContain('原生标准粗体')
    expect(host.textContent).not.toContain('克制防膨胀')

    const previewSection = host.querySelector<HTMLElement>('[data-font-preview-canvas]')!
    const weightSection = host.querySelector<HTMLElement>('[data-font-weight-controls]')!
    const roleTablist = host.querySelector<HTMLElement>('[role="tablist"]')!

    expect(previewSection.compareDocumentPosition(weightSection) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(weightSection.compareDocumentPosition(roleTablist) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()

    const sampleBox = previewSection.querySelector<HTMLElement>('[data-font-preview-sample]')!
    expect(sampleBox).toBeTruthy()
    expect(sampleBox.querySelector('p')?.className).toContain('whitespace-nowrap')
  })

  it('portals global buttons to headerActionsTarget and loads specimen faces only for installed cards', async () => {
    const headerTarget = document.createElement('div')
    document.body.appendChild(headerTarget)
    fontApiMock.settings.mockResolvedValue({
      ...baseSettings,
      active_cjk_pack: 'lxgw',
      packs: [
        ...baseSettings.packs.map((p) => ({ ...p, active: true })),
        {
          id: 'geist',
          role: 'latin',
          name: 'Geist 可变体',
          license: 'OFL-1.1',
          mode: 'latin-enhanced',
          summary: 'Modern linear sans 0123456789 · 利落紧凑',
          installed: false,
          active: false,
          removable: true,
          installed_bytes: 0,
          approx_bytes: 60_000,
          variable: true,
          weight_range: '100 900',
          category: '西文',
        },
        {
          id: 'fira-code',
          role: 'mono',
          name: 'Fira Code 可变体',
          license: 'OFL-1.1',
          mode: 'latin-enhanced',
          summary: 'let res = a !== b && 0123; · 代码等宽',
          installed: true,
          active: false,
          removable: true,
          installed_bytes: 36_000,
          approx_bytes: 36_000,
          variable: true,
          weight_range: '300 700',
          category: '等宽',
        },
      ],
    })

    try {
      await act(async () => {
        root.render(
          <QueryClientProvider client={client}>
            <FontAppearancePanel headerActionsTarget={headerTarget} />
          </QueryClientProvider>,
        )
      })
      await act(async () => { await new Promise((r) => setTimeout(r, 20)) })

      expect(headerTarget.textContent).toContain('一键下载全部 (1)')
      expect(headerTarget.textContent).toContain('切回系统默认')
      expect(headerTarget.textContent).toContain('导入本地字体…')
      expect(host.textContent).not.toContain('导入本地字体…')

      expect(fontLoaderMock.loadCardSpecimenPack).toHaveBeenCalledWith('lxgw')
      const lxgwSummary = host.querySelector<HTMLElement>('[data-font-card-summary="lxgw"]')!
      expect(lxgwSummary.dataset.cardSpecimenLoaded).toBe('true')
      expect(lxgwSummary.style.fontFamily).toContain('GA Card lxgw')

      const cjkSystemSummary = host.querySelector<HTMLElement>('[data-font-card-summary="system"]')!
      expect(cjkSystemSummary.style.fontFamily).toContain('PingFang SC')

      await act(async () => {
        host.querySelector<HTMLButtonElement>('[data-font-role-tab="latin"]')!.click()
        await new Promise((r) => setTimeout(r, 20))
      })
      // Uninstalled cards do not fetch remote specimens in the list; clicking them previews in the top canvas.
      expect(fontLoaderMock.loadCardSpecimenPack).not.toHaveBeenCalledWith('geist')
      const geistSummary = host.querySelector<HTMLElement>('[data-font-card-summary="geist"]')!
      expect(geistSummary.dataset.cardSpecimenLoaded).toBe('false')
      expect(geistSummary.style.fontFamily).toContain('Segoe UI')
      expect(host.querySelector<HTMLElement>('[data-font-card-summary="system"]')!.style.fontFamily).toContain('Segoe UI')

      await act(async () => {
        host.querySelector<HTMLButtonElement>('[data-font-card="geist"] button[aria-pressed]')!.click()
        await Promise.resolve()
      })
      expect(fontLoaderMock.loadPreviewRolePack).toHaveBeenCalledWith('latin', 'geist', { installed: false })

      await act(async () => {
        host.querySelector<HTMLButtonElement>('[data-font-role-tab="mono"]')!.click()
        await new Promise((r) => setTimeout(r, 20))
      })
      expect(fontLoaderMock.loadCardSpecimenPack).toHaveBeenCalledWith('fira-code')
      expect(host.querySelector<HTMLElement>('[data-font-card-summary="fira-code"]')!.style.fontFamily).toContain('GA Card fira-code')
      expect(host.querySelector<HTMLElement>('[data-font-card-summary="system"]')!.style.fontFamily).toContain('Cascadia Mono')
    } finally {
      headerTarget.remove()
    }
  })

  it('provides a simple UI system font selector independent from chat packs', async () => {
    const withUiOptions: FontSettings = {
      ...baseSettings,
      ui_font_pack: 'system',
      packs: [
        ...baseSettings.packs,
        {
          id: 'inter',
          role: 'latin',
          name: 'Inter 可变体',
          license: 'OFL-1.1',
          mode: 'latin-enhanced',
          summary: 'UI 西文',
          installed: true,
          active: false,
          removable: true,
          installed_bytes: 100_000,
          approx_bytes: 100_000,
          variable: true,
          weight_range: '100 900',
          category: '西文',
        },
        {
          id: 'fira-code',
          role: 'mono',
          name: 'Fira Code 可变体',
          license: 'OFL-1.1',
          mode: 'latin-enhanced',
          summary: '等宽代码',
          installed: true,
          active: false,
          removable: true,
          installed_bytes: 36_000,
          approx_bytes: 36_000,
          variable: true,
          weight_range: '300 700',
          category: '等宽',
        },
      ],
    }
    fontApiMock.settings.mockResolvedValue(withUiOptions)
    fontApiMock.updatePreferences
      .mockResolvedValueOnce({ ...withUiOptions, ui_font_pack: 'lxgw' })
      .mockResolvedValueOnce({ ...withUiOptions, ui_font_pack: 'system' })

    await renderPanel()

    const uiSelect = host.querySelector<HTMLSelectElement>('select[aria-label="UI 界面字体"]')!
    const resetBtn = host.querySelector<HTMLButtonElement>('button[aria-label="恢复 UI 默认字体"]')!
    expect(uiSelect.value).toBe('system')
    expect(resetBtn.disabled).toBe(true)

    const optionValues = Array.from(uiSelect.options).map((o) => o.value)
    expect(optionValues).toEqual(['system', 'follow-chat', 'lxgw', 'inter'])
    expect(optionValues).not.toContain('fira-code')

    await act(async () => {
      uiSelect.value = 'lxgw'
      uiSelect.dispatchEvent(new Event('change', { bubbles: true }))
      await Promise.resolve()
    })

    expect(fontApiMock.updatePreferences).toHaveBeenCalledWith({ ui_font_pack: 'lxgw' })
    expect(fontLoaderMock.applyFontSettings).toHaveBeenLastCalledWith(
      expect.objectContaining({ ui_font_pack: 'lxgw' }),
    )
    expect(uiSelect.value).toBe('lxgw')
    expect(resetBtn.disabled).toBe(false)

    await act(async () => {
      resetBtn.click()
      await Promise.resolve()
    })
    expect(fontApiMock.updatePreferences).toHaveBeenCalledWith({ ui_font_pack: 'system' })
    expect(uiSelect.value).toBe('system')
    expect(resetBtn.disabled).toBe(true)
  })
})
