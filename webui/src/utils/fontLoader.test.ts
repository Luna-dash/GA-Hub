// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  applyFontSettings,
  applyLiveWeightVars,
  buildCardSpecimenFontFamily,
  buildComposedFontStacks,
  clearCardSpecimenFaces,
  clearPreviewFontFaces,
  computeFontWeightCssVars,
  initFontAppearance,
  loadCardSpecimenPack,
  loadPreviewFontPack,
  loadPreviewRolePack,
  SYSTEM_MONO_STACK,
  SYSTEM_SANS_STACK,
} from './fontLoader'
import { fontApi } from '@/api/client'

vi.mock('@/api/client', () => ({
  fontApi: {
    settings: vi.fn(),
    manifest: vi.fn(),
    previewManifest: vi.fn(),
  },
}))

class MockFontFace {
  family: string
  source: string
  weight?: string
  style?: string
  unicodeRange?: string
  constructor(family: string, source: string, descriptors?: FontFaceDescriptors) {
    this.family = family
    this.source = source
    this.weight = descriptors?.weight
    this.style = descriptors?.style
    this.unicodeRange = descriptors?.unicodeRange
  }
}

describe('fontLoader', () => {
  const added = new Set<unknown>()

  beforeEach(() => {
    localStorage.clear()
    added.clear()
    delete document.documentElement.dataset.fontPack
    delete document.documentElement.dataset.uiFontPack
    delete document.documentElement.dataset.boldStyle
    document.documentElement.removeAttribute('style')
    vi.stubGlobal('FontFace', MockFontFace)
    Object.defineProperty(document, 'fonts', {
      configurable: true,
      value: {
        add: (f: unknown) => { added.add(f) },
        delete: (f: unknown) => { added.delete(f) },
      },
    })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.resetAllMocks()
  })

  it('defaults to system + restrained bold and hydrates from cache cleanly', () => {
    initFontAppearance()
    expect(document.documentElement.dataset.fontPack).toBe('system')
    expect(document.documentElement.dataset.uiFontPack).toBe('system')
    expect(document.documentElement.dataset.boldStyle).toBe('restrained')
  })

  it('registers independent CJK, Latin, and Mono faces and composes font stacks orthogonally', async () => {
    vi.mocked(fontApi.manifest).mockImplementation(async (packId: string) => ({
      pack_id: packId,
      name: packId,
      role: packId === 'geist' ? 'latin' : packId === 'fira-code' ? 'mono' : 'cjk',
      mode: packId === 'noto-serif-sc' ? 'enhanced' : 'latin-enhanced',
      faces: [
        {
          family: packId === 'geist' ? 'GA Latin Sans' : packId === 'fira-code' ? 'GA Mono' : 'GA CJK Sans',
          file: `${packId}.woff2`,
          weight: '100 900',
          style: 'normal',
          format: 'woff2',
        },
      ],
    }))

    await applyFontSettings({
      active_pack: 'noto-serif-sc',
      active_cjk_pack: 'noto-serif-sc',
      active_latin_pack: 'geist',
      active_mono_pack: 'fira-code',
      ui_font_pack: 'system',
      bold_style: 'standard',
      body_weight: 400,
      bold_weight: 700,
      download: null,
      packs: [
        {
          id: 'noto-serif-sc',
          role: 'cjk',
          name: 'Noto Serif SC',
          summary: '',
          license: 'OFL-1.1',
          mode: 'enhanced',
          approx_bytes: 1000,
          installed: true,
          installed_bytes: 1000,
          active: true,
          removable: true,
          variable: true,
          weight_range: '100 900',
          category: '衬线',
        },
        {
          id: 'geist',
          role: 'latin',
          name: 'Geist',
          summary: '',
          license: 'OFL-1.1',
          mode: 'latin-enhanced',
          approx_bytes: 600,
          installed: true,
          installed_bytes: 600,
          active: true,
          removable: true,
          variable: true,
          weight_range: '100 900',
          category: '西文',
        },
        {
          id: 'fira-code',
          role: 'mono',
          name: 'Fira Code',
          summary: '',
          license: 'OFL-1.1',
          mode: 'latin-enhanced',
          approx_bytes: 400,
          installed: true,
          installed_bytes: 400,
          active: true,
          removable: true,
          variable: true,
          weight_range: '300 700',
          category: '等宽',
        },
      ],
    })

    expect(document.documentElement.dataset.fontPack).toBe('enhanced')
    expect(document.documentElement.dataset.uiFontPack).toBe('system')
    expect(document.documentElement.dataset.boldStyle).toBe('standard')
    expect(document.documentElement.style.getPropertyValue('--ga-chat-font-sans')).toContain("'GA Latin Sans', 'GA CJK Sans'")
    expect(document.documentElement.style.getPropertyValue('--ga-chat-font-mono')).toContain("'GA Mono'")
    expect(document.documentElement.style.getPropertyValue('--ga-font-sans')).toBe(SYSTEM_SANS_STACK)
    expect(document.documentElement.style.getPropertyValue('--ga-font-mono')).toBe(SYSTEM_MONO_STACK)
    expect(added.size).toBe(3)

    // System Latin + custom CJK preserves Segoe UI ahead of CJK font
    const cjkOnly = buildComposedFontStacks({
      latinFamily: null,
      cjkFamily: "'GA CJK Sans'",
      monoFamily: null,
    })
    expect(cjkOnly.sansFamily.startsWith("'Segoe UI'")).toBe(true)

    await applyFontSettings({
      active_pack: 'system',
      active_cjk_pack: 'system',
      active_latin_pack: 'system',
      active_mono_pack: 'system',
      ui_font_pack: 'system',
      bold_style: 'restrained',
      body_weight: 400,
      bold_weight: 600,
      download: null,
      packs: [],
    })

    expect(document.documentElement.dataset.fontPack).toBe('system')
    expect(document.documentElement.dataset.uiFontPack).toBe('system')
    expect(document.documentElement.dataset.boldStyle).toBe('restrained')
    expect(added.size).toBe(0)
  })

  it('supports independent UI system font pack or follow-chat mode without affecting chat fonts', async () => {
    vi.mocked(fontApi.manifest).mockImplementation(async (packId: string) => ({
      pack_id: packId,
      name: packId,
      role: packId === 'geist' ? 'latin' : 'cjk',
      mode: packId === 'noto-serif-sc' ? 'enhanced' : 'latin-enhanced',
      faces: [
        {
          family: packId === 'geist' ? 'GA Latin Sans' : 'GA CJK Sans',
          file: `${packId}.woff2`,
          weight: '100 900',
          style: 'normal',
          format: 'woff2',
        },
      ],
    }))

    const packs = [
      {
        id: 'noto-serif-sc',
        role: 'cjk',
        name: 'Noto Serif SC',
        summary: '',
        license: 'OFL-1.1',
        mode: 'enhanced',
        approx_bytes: 1000,
        installed: true,
        installed_bytes: 1000,
        active: true,
        removable: true,
        variable: true,
        weight_range: '100 900',
        category: '衬线',
      },
      {
        id: 'geist',
        role: 'latin',
        name: 'Geist',
        summary: '',
        license: 'OFL-1.1',
        mode: 'latin-enhanced',
        approx_bytes: 600,
        installed: true,
        installed_bytes: 600,
        active: false,
        removable: true,
        variable: true,
        weight_range: '100 900',
        category: '西文',
      },
    ]

    // 1. UI uses Geist independently while chat uses Noto Serif SC
    await applyFontSettings({
      active_pack: 'noto-serif-sc',
      active_cjk_pack: 'noto-serif-sc',
      active_latin_pack: 'system',
      active_mono_pack: 'system',
      ui_font_pack: 'geist',
      bold_style: 'restrained',
      body_weight: 430,
      bold_weight: 620,
      download: null,
      packs,
    })

    expect(document.documentElement.dataset.fontPack).toBe('enhanced')
    expect(document.documentElement.dataset.uiFontPack).toBe('latin-enhanced')
    expect(document.documentElement.style.getPropertyValue('--ga-chat-font-sans')).toContain("'GA CJK Sans'")
    expect(document.documentElement.style.getPropertyValue('--ga-font-sans')).toContain("'GA UI Latin Sans'")
    expect(document.documentElement.style.getPropertyValue('--ga-font-sans')).not.toContain("'GA CJK Sans'")
    expect(document.documentElement.style.getPropertyValue('--ga-chat-body-weight')).toBe('430')
    expect(document.documentElement.style.getPropertyValue('--ga-body-weight')).toBe('400')
    expect(added.size).toBe(2)

    // Live weight tweaks update only chat weights, keeping UI chrome at 400
    applyLiveWeightVars({ boldStyle: 'restrained', bodyWeight: 480, boldWeight: 650 })
    expect(document.documentElement.style.getPropertyValue('--ga-chat-body-weight')).toBe('480')
    expect(document.documentElement.style.getPropertyValue('--ga-body-weight')).toBe('400')

    // 2. UI set to follow-chat mirrors chat font stack and clears separate UI faces
    await applyFontSettings({
      active_pack: 'noto-serif-sc',
      active_cjk_pack: 'noto-serif-sc',
      active_latin_pack: 'system',
      active_mono_pack: 'system',
      ui_font_pack: 'follow-chat',
      bold_style: 'restrained',
      body_weight: 430,
      bold_weight: 620,
      download: null,
      packs,
    })

    expect(document.documentElement.dataset.uiFontPack).toBe('enhanced')
    expect(document.documentElement.style.getPropertyValue('--ga-font-sans')).toBe(
      document.documentElement.style.getPropertyValue('--ga-chat-font-sans'),
    )
    expect(added.size).toBe(1)
  })

  it('loads isolated role preview fonts independently without mutating global font pack', async () => {
    document.documentElement.dataset.fontPack = 'system'
    vi.mocked(fontApi.previewManifest).mockImplementation(async (packId: string) => ({
      pack_id: packId,
      name: packId,
      role: packId === 'geist' ? 'latin' : 'cjk',
      mode: packId === 'geist' ? 'latin-enhanced' : 'enhanced',
      faces: [
        {
          family: packId === 'geist' ? 'GA Latin Sans' : 'GA CJK Sans',
          file: `${packId}.woff2`,
          weight: '100 900',
          style: 'normal',
          format: 'woff2',
        },
      ],
    }))

    const cjkToken = await loadPreviewRolePack('cjk', 'noto-serif-sc', { installed: false })
    const latinToken = await loadPreviewRolePack('latin', 'geist', { installed: false })
    expect(document.documentElement.dataset.fontPack).toBe('system')
    expect(cjkToken).toBe("'GA Preview CJK noto-serif-sc'")
    expect(latinToken).toBe("'GA Preview LATIN geist'")
    expect(added.size).toBe(2)

    const spec = await loadPreviewFontPack('noto-serif-sc', { installed: false, mode: 'enhanced', role: 'cjk' })
    expect(spec.mode).toBe('enhanced')
    expect(spec.sansFamily).toContain('GA Preview CJK noto-serif-sc')

    clearPreviewFontFaces()
    expect(added.size).toBe(0)
  })

  it('computes continuous CSS weight variables for both variable and static fonts', () => {
    const variableVars = computeFontWeightCssVars({
      mode: 'enhanced',
      boldStyle: 'restrained',
      bodyWeight: 435,
      boldWeight: 615,
    })
    expect(variableVars['--ga-body-weight']).toBe('435')
    expect(variableVars['--ga-bold-weight']).toBe('615')
    expect(variableVars['--ga-static-body-stroke']).toBe('0px')

    const staticVars = computeFontWeightCssVars({
      mode: 'system',
      boldStyle: 'restrained',
      bodyWeight: 475,
      boldWeight: 590,
    })
    expect(staticVars['--ga-body-weight']).toBe('475')
    expect(staticVars['--ga-static-body-stroke']).toBe('0.110px')
    expect(staticVars['--ga-static-bold-stroke']).toBe('0.210px')
  })

  it('loads and clears isolated card specimen faces and builds role-specific fallback stacks', async () => {
    vi.mocked(fontApi.previewManifest).mockResolvedValueOnce({
      pack_id: 'geist',
      name: 'Geist',
      role: 'latin',
      mode: 'latin-enhanced',
      faces: [
        {
          family: 'GA Latin Sans',
          file: 'geist.woff2',
          weight: '100 900',
          style: 'normal',
          format: 'woff2',
        },
      ],
    })

    const cardToken = await loadCardSpecimenPack('geist', { installed: false })
    expect(cardToken).toBe("'GA Card geist'")
    expect(added.size).toBe(1)

    // Repeat call hits in-memory specimen cache without re-fetching manifest
    const cachedToken = await loadCardSpecimenPack('geist', { installed: false })
    expect(cachedToken).toBe("'GA Card geist'")
    expect(fontApi.previewManifest).toHaveBeenCalledTimes(1)

    expect(buildCardSpecimenFontFamily('latin', cardToken)).toContain("'GA Card geist'")
    expect(buildCardSpecimenFontFamily('mono', null)).toContain("'Cascadia Mono'")

    clearCardSpecimenFaces('geist')
    expect(added.size).toBe(0)
  })
})
