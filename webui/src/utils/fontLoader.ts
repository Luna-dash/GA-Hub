import { fontApi, type FontPackManifest, type FontRole, type FontSettings } from '@/api/client'
import { storageKeys } from '@/config/storageKeys'
import { resolveApiUrl } from '@/runtime/runtimeConfig'

export type FontPackMode = 'system' | 'latin-enhanced' | 'enhanced'

export const BODY_WEIGHT_MIN = 300
export const BODY_WEIGHT_MAX = 550
export const BODY_WEIGHT_DEFAULT = 400
export const BODY_WEIGHT_STEP = 5

export const BOLD_WEIGHT_MIN = 480
export const BOLD_WEIGHT_MAX = 750
export const BOLD_WEIGHT_STEP = 5
export const BOLD_WEIGHT_DEFAULT = 600

export const SYSTEM_SANS_STACK =
  "'PingFang SC', 'Segoe UI', 'Microsoft YaHei UI', system-ui, -apple-system, sans-serif"
export const SYSTEM_LATIN_BEFORE_CJK_STACK =
  "'Segoe UI', -apple-system, BlinkMacSystemFont"
export const SYSTEM_MONO_STACK =
  "'Cascadia Mono', 'Cascadia Code', Consolas, ui-monospace, monospace"

export interface PreviewFontSpec {
  mode: FontPackMode
  sansFamily: string
  monoFamily: string
}

interface CachedFontAppearance {
  activeCjkPack: string
  activeLatinPack: string
  activeMonoPack: string
  uiFontPack: string
  uiFontMode: FontPackMode
  mode: FontPackMode
  bodyWeight: number
  boldWeight: number
}

const UI_FONT_FAMILY_BY_ROLE: Record<FontRole, string> = {
  cjk: 'GA UI CJK Sans',
  latin: 'GA UI Latin Sans',
  mono: 'GA UI Mono',
}

function deleteFaceSet(target: Set<FontFace>): void {
  if (typeof document === 'undefined' || !document.fonts) {
    target.clear()
    return
  }
  for (const face of target) {
    try { document.fonts.delete(face) } catch { /* ignore */ }
  }
  target.clear()
}

function addManifestFaces(
  manifest: FontPackManifest,
  target: Set<FontFace>,
  opts: { pathSegment: 'files' | 'preview-files'; familyOverride?: string },
): void {
  if (typeof document === 'undefined' || typeof FontFace === 'undefined' || !document.fonts) return
  for (const entry of manifest.faces) {
    const url = resolveApiUrl(
      `/api/appearance/fonts/packs/${encodeURIComponent(manifest.pack_id)}/${opts.pathSegment}/${encodeURIComponent(entry.file)}`,
    )
    const descriptors: FontFaceDescriptors = {
      weight: entry.weight,
      style: entry.style,
      display: 'swap',
      ...(entry.unicodeRange ? { unicodeRange: entry.unicodeRange } : {}),
    }
    const face = new FontFace(
      opts.familyOverride ?? entry.family,
      `url("${url}") format("${entry.format}")`,
      descriptors,
    )
    document.fonts.add(face)
    target.add(face)
  }
}

class FontFaceSlotRegistry {
  private readonly slots = new Map<string, { key: string; faces: Set<FontFace> }>()

  has(slot: string, key: string): boolean {
    const entry = this.slots.get(slot)
    return Boolean(entry && entry.key === key && entry.faces.size > 0)
  }

  hasAny(slot: string): boolean {
    return (this.slots.get(slot)?.faces.size ?? 0) > 0
  }

  clear(slot?: string): void {
    if (slot !== undefined) {
      const entry = this.slots.get(slot)
      if (entry) {
        deleteFaceSet(entry.faces)
        this.slots.delete(slot)
      }
      return
    }
    for (const entry of this.slots.values()) {
      deleteFaceSet(entry.faces)
    }
    this.slots.clear()
  }

  register(
    slot: string,
    key: string,
    manifest: FontPackManifest,
    opts: { pathSegment: 'files' | 'preview-files'; familyOverride?: string },
  ): void {
    if (this.has(slot, key)) return
    this.clear(slot)
    const faces = new Set<FontFace>()
    addManifestFaces(manifest, faces, opts)
    if (faces.size > 0) {
      this.slots.set(slot, { key, faces })
    }
  }
}

const chatRegistry = new FontFaceSlotRegistry()
const uiRegistry = new FontFaceSlotRegistry()
const previewRegistry = new FontFaceSlotRegistry()
const cardRegistry = new FontFaceSlotRegistry()
const cardSpecimenInFlight = new Map<string, Promise<string | null>>()
let syncInFlight: Promise<void> | null = null

export function clampBodyWeight(value: unknown): number {
  const num = Number(value)
  if (!Number.isFinite(num)) return BODY_WEIGHT_DEFAULT
  return Math.max(BODY_WEIGHT_MIN, Math.min(BODY_WEIGHT_MAX, Math.round(num)))
}

export function clampBoldWeight(value: unknown): number {
  const num = Number(value)
  if (!Number.isFinite(num)) return BOLD_WEIGHT_DEFAULT
  return Math.max(BOLD_WEIGHT_MIN, Math.min(BOLD_WEIGHT_MAX, Math.round(num)))
}

export function computeFontWeightCssVars(opts: {
  mode: FontPackMode
  bodyWeight: number
  boldWeight: number
}): Record<string, string> {
  const body = clampBodyWeight(opts.bodyWeight)
  const bold = clampBoldWeight(opts.boldWeight)
  const medium = Math.min(700, Math.round(body + (bold - body) * 0.45))

  let staticBodyStroke = '0px'
  let staticMediumStroke = '0px'
  let staticBoldStroke = '0px'
  if (opts.mode !== 'enhanced') {
    if (body > BODY_WEIGHT_DEFAULT) {
      const ratio = (body - BODY_WEIGHT_DEFAULT) / (BODY_WEIGHT_MAX - BODY_WEIGHT_DEFAULT)
      staticBodyStroke = `${(ratio * 0.22).toFixed(3)}px`
    }
    const boldRatio = Math.max(0, Math.min(1, (bold - BOLD_WEIGHT_MIN) / (700 - BOLD_WEIGHT_MIN)))
    staticMediumStroke = `${(0.08 + boldRatio * 0.12).toFixed(3)}px`
    staticBoldStroke = `${(0.12 + boldRatio * 0.18).toFixed(3)}px`
  }

  return {
    '--ga-body-weight': String(body),
    '--ga-medium-weight': String(medium),
    '--ga-bold-weight': String(bold),
    '--ga-static-body-stroke': staticBodyStroke,
    '--ga-static-medium-stroke': staticMediumStroke,
    '--ga-static-bold-stroke': staticBoldStroke,
  }
}

export function buildComposedFontStacks(opts: {
  latinFamily: string | null
  cjkFamily: string | null
  monoFamily: string | null
}): PreviewFontSpec {
  const parts: string[] = []
  if (opts.latinFamily) {
    parts.push(opts.latinFamily)
  } else if (opts.cjkFamily) {
    // Keep system Latin glyphs when user chose custom CJK + system Latin.
    parts.push(SYSTEM_LATIN_BEFORE_CJK_STACK)
  }
  if (opts.cjkFamily) {
    parts.push(opts.cjkFamily)
  }
  parts.push(SYSTEM_SANS_STACK)

  const monoParts: string[] = []
  if (opts.monoFamily) monoParts.push(opts.monoFamily)
  monoParts.push(SYSTEM_MONO_STACK)

  const mode: FontPackMode = opts.cjkFamily
    ? 'enhanced'
    : (opts.latinFamily || opts.monoFamily)
      ? 'latin-enhanced'
      : 'system'

  return {
    mode,
    sansFamily: parts.join(', '),
    monoFamily: monoParts.join(', '),
  }
}

export function buildCardSpecimenFontFamily(
  role: FontRole,
  specimenFamily: string | null,
): string {
  if (role === 'mono') {
    return specimenFamily
      ? `${specimenFamily}, ${SYSTEM_MONO_STACK}, ${SYSTEM_SANS_STACK}`
      : `${SYSTEM_MONO_STACK}, ${SYSTEM_SANS_STACK}`
  }
  if (role === 'latin') {
    return specimenFamily
      ? `${specimenFamily}, ${SYSTEM_SANS_STACK}`
      : `${SYSTEM_LATIN_BEFORE_CJK_STACK}, ${SYSTEM_SANS_STACK}`
  }
  return specimenFamily ? `${specimenFamily}, ${SYSTEM_SANS_STACK}` : SYSTEM_SANS_STACK
}

function readCache(): CachedFontAppearance {
  try {
    const raw = localStorage.getItem(storageKeys.fontAppearanceCache)
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<CachedFontAppearance>
      const mode: FontPackMode =
        parsed.mode === 'enhanced' || parsed.mode === 'latin-enhanced' ? parsed.mode : 'system'
      const uiFontMode: FontPackMode =
        parsed.uiFontMode === 'enhanced' || parsed.uiFontMode === 'latin-enhanced' ? parsed.uiFontMode : 'system'
      return {
        activeCjkPack: typeof parsed.activeCjkPack === 'string' && parsed.activeCjkPack ? parsed.activeCjkPack : 'system',
        activeLatinPack: typeof parsed.activeLatinPack === 'string' && parsed.activeLatinPack ? parsed.activeLatinPack : 'system',
        activeMonoPack: typeof parsed.activeMonoPack === 'string' && parsed.activeMonoPack ? parsed.activeMonoPack : 'system',
        uiFontPack: typeof parsed.uiFontPack === 'string' && parsed.uiFontPack ? parsed.uiFontPack : 'system',
        uiFontMode,
        mode,
        bodyWeight: clampBodyWeight(parsed.bodyWeight),
        boldWeight: clampBoldWeight(parsed.boldWeight),
      }
    }
  } catch { /* ignore broken cache */ }
  return {
    activeCjkPack: 'system',
    activeLatinPack: 'system',
    activeMonoPack: 'system',
    uiFontPack: 'system',
    uiFontMode: 'system',
    mode: 'system',
    bodyWeight: BODY_WEIGHT_DEFAULT,
    boldWeight: BOLD_WEIGHT_DEFAULT,
  }
}

function writeCache(next: CachedFontAppearance): void {
  try {
    localStorage.setItem(storageKeys.fontAppearanceCache, JSON.stringify(next))
  } catch { /* ignore storage quota errors */ }
}

const CHAT_WEIGHT_VAR_MAP: ReadonlyArray<[string, string]> = [
  ['--ga-body-weight', '--ga-chat-body-weight'],
  ['--ga-medium-weight', '--ga-chat-medium-weight'],
  ['--ga-bold-weight', '--ga-chat-bold-weight'],
  ['--ga-static-body-stroke', '--ga-chat-static-body-stroke'],
  ['--ga-static-medium-stroke', '--ga-chat-static-medium-stroke'],
  ['--ga-static-bold-stroke', '--ga-chat-static-bold-stroke'],
]

function applyRootAttributes(opts: {
  chatMode: FontPackMode
  uiMode: FontPackMode
  bodyWeight: number
  boldWeight: number
  chatStacks?: { sansFamily: string; monoFamily: string }
  uiStacks?: { sansFamily: string; monoFamily: string }
}): void {
  if (typeof document === 'undefined') return
  const root = document.documentElement
  root.dataset.fontPack = opts.chatMode
  root.dataset.uiFontPack = opts.uiMode

  // Chat-area weight & micro-stroke variables (scoped in CSS to chat containers).
  const chatVars = computeFontWeightCssVars({
    mode: opts.chatMode,
    bodyWeight: opts.bodyWeight,
    boldWeight: opts.boldWeight,
  })
  for (const [srcProp, chatProp] of CHAT_WEIGHT_VAR_MAP) {
    root.style.setProperty(chatProp, chatVars[srcProp])
  }

  // UI chrome stays at crisp standard weights without chat-slider distortion.
  root.style.setProperty('--ga-body-weight', '400')
  root.style.setProperty('--ga-medium-weight', '500')
  root.style.setProperty('--ga-bold-weight', '600')
  root.style.setProperty('--ga-static-body-stroke', '0px')
  root.style.setProperty('--ga-static-medium-stroke', '0px')
  root.style.setProperty('--ga-static-bold-stroke', '0px')

  if (opts.chatStacks) {
    root.style.setProperty('--ga-chat-font-sans', opts.chatStacks.sansFamily)
    root.style.setProperty('--ga-chat-font-mono', opts.chatStacks.monoFamily)
  }
  if (opts.uiStacks) {
    root.style.setProperty('--ga-ui-font-sans', opts.uiStacks.sansFamily)
    root.style.setProperty('--ga-ui-font-mono', opts.uiStacks.monoFamily)
    root.style.setProperty('--ga-font-sans', opts.uiStacks.sansFamily)
    root.style.setProperty('--ga-font-mono', opts.uiStacks.monoFamily)
  }
}

export function clearPreviewFontFaces(role?: FontRole): void {
  previewRegistry.clear(role)
}

export function clearCardSpecimenFaces(packId?: string): void {
  cardRegistry.clear(packId)
}

export async function loadPreviewRolePack(
  role: FontRole,
  packId: string,
  opts: { installed: boolean },
): Promise<string | null> {
  if (packId === 'system') {
    previewRegistry.clear(role)
    return null
  }
  const previewFamily = `GA Preview ${role.toUpperCase()} ${packId}`
  const cacheKey = `${packId}:${opts.installed ? 'local' : 'remote'}`
  if (previewRegistry.has(role, cacheKey)) {
    return `'${previewFamily}'`
  }

  const manifest = opts.installed
    ? await fontApi.manifest(packId)
    : await fontApi.previewManifest(packId)

  previewRegistry.register(role, cacheKey, manifest, {
    pathSegment: opts.installed ? 'files' : 'preview-files',
    familyOverride: previewFamily,
  })
  return `'${previewFamily}'`
}

export async function loadCardSpecimenPack(packId: string): Promise<string | null> {
  if (packId === 'system') return null
  const specimenFamily = `GA Card ${packId}`
  if (cardRegistry.has(packId, packId)) {
    return `'${specimenFamily}'`
  }

  const pending = cardSpecimenInFlight.get(packId)
  if (pending) return pending

  const task = (async () => {
    try {
      const fetcher = fontApi?.manifest
      if (typeof fetcher !== 'function') return null
      const manifest = await fetcher(packId)
      if (!manifest?.faces?.length) return null
      cardRegistry.register(packId, packId, manifest, {
        pathSegment: 'files',
        familyOverride: specimenFamily,
      })
      return `'${specimenFamily}'`
    } finally {
      cardSpecimenInFlight.delete(packId)
    }
  })()

  cardSpecimenInFlight.set(packId, task)
  return task
}

export function initFontAppearance(): void {
  const cached = readCache()
  applyRootAttributes({
    chatMode: cached.mode,
    uiMode: cached.uiFontMode,
    bodyWeight: cached.bodyWeight,
    boldWeight: cached.boldWeight,
  })
}

export function applyLiveWeightVars(opts: {
  bodyWeight: number
  boldWeight: number
}): void {
  const cached = readCache()
  applyRootAttributes({
    chatMode: cached.mode,
    uiMode: cached.uiFontMode,
    bodyWeight: opts.bodyWeight,
    boldWeight: opts.boldWeight,
  })
}

function resolveManifestRole(manifest: FontPackManifest, packInfo?: { role?: string }): FontRole {
  if (manifest.role === 'latin' || manifest.role === 'mono' || manifest.role === 'cjk') {
    return manifest.role
  }
  if (packInfo?.role === 'latin' || packInfo?.role === 'mono' || packInfo?.role === 'cjk') {
    return packInfo.role
  }
  return 'cjk'
}

export async function applyFontSettings(settings: FontSettings): Promise<void> {
  const bodyWeight = clampBodyWeight(settings.body_weight)
  const boldWeight = clampBoldWeight(settings.bold_weight)

  const installedById = new Map(settings.packs.filter((p) => p.installed).map((p) => [p.id, p]))
  const resolveSlot = (explicit: string | undefined): string => {
    const candidate = explicit || 'system'
    if (candidate === 'system') return 'system'
    return installedById.has(candidate) ? candidate : 'system'
  }

  let cjkPack = resolveSlot(settings.active_cjk_pack)
  let latinPack = resolveSlot(settings.active_latin_pack)
  let monoPack = resolveSlot(settings.active_mono_pack)

  const manifestCache = new Map<string, FontPackManifest>()
  const fetchManifest = async (packId: string): Promise<FontPackManifest> => {
    const hit = manifestCache.get(packId)
    if (hit) return hit
    const loaded = await fontApi.manifest(packId)
    manifestCache.set(packId, loaded)
    return loaded
  }

  const roles: Array<[FontRole, string]> = [
    ['cjk', cjkPack],
    ['latin', latinPack],
    ['mono', monoPack],
  ]

  await Promise.all(roles.map(async ([role, packId]) => {
    if (packId === 'system') {
      chatRegistry.clear(role)
      return
    }
    try {
      const manifest = await fetchManifest(packId)
      chatRegistry.register(role, manifest.pack_id, manifest, { pathSegment: 'files' })
    } catch {
      chatRegistry.clear(role)
      if (role === 'cjk') cjkPack = 'system'
      if (role === 'latin') latinPack = 'system'
      if (role === 'mono') monoPack = 'system'
    }
  }))

  const hasCjk = cjkPack !== 'system' && chatRegistry.hasAny('cjk')
  const hasLatin = latinPack !== 'system' && chatRegistry.hasAny('latin')
  const hasMono = monoPack !== 'system' && chatRegistry.hasAny('mono')

  const chatStacks = buildComposedFontStacks({
    latinFamily: hasLatin ? "'GA Latin Sans'" : null,
    cjkFamily: hasCjk ? "'GA CJK Sans'" : null,
    monoFamily: hasMono ? "'GA Mono'" : null,
  })

  let uiFontPack = settings.ui_font_pack || 'system'
  let uiStacks: PreviewFontSpec
  if (uiFontPack === 'follow-chat') {
    uiRegistry.clear()
    uiStacks = chatStacks
  } else if (uiFontPack === 'system' || !installedById.has(uiFontPack)) {
    uiFontPack = 'system'
    uiRegistry.clear()
    uiStacks = buildComposedFontStacks({ latinFamily: null, cjkFamily: null, monoFamily: null })
  } else {
    try {
      const manifest = await fetchManifest(uiFontPack)
      const uiRole = resolveManifestRole(manifest, installedById.get(uiFontPack))
      uiRegistry.register('ui', `${manifest.pack_id}:${uiRole}`, manifest, {
        pathSegment: 'files',
        familyOverride: UI_FONT_FAMILY_BY_ROLE[uiRole],
      })
      const familyToken = uiRegistry.hasAny('ui') ? `'${UI_FONT_FAMILY_BY_ROLE[uiRole]}'` : null
      uiStacks = buildComposedFontStacks({
        latinFamily: uiRole === 'latin' ? familyToken : null,
        cjkFamily: uiRole === 'cjk' ? familyToken : null,
        monoFamily: uiRole === 'mono' ? familyToken : null,
      })
      if (!familyToken) uiFontPack = 'system'
    } catch {
      uiRegistry.clear()
      uiFontPack = 'system'
      uiStacks = buildComposedFontStacks({ latinFamily: null, cjkFamily: null, monoFamily: null })
    }
  }

  applyRootAttributes({
    chatMode: chatStacks.mode,
    uiMode: uiStacks.mode,
    bodyWeight,
    boldWeight,
    chatStacks,
    uiStacks,
  })
  writeCache({
    activeCjkPack: cjkPack,
    activeLatinPack: latinPack,
    activeMonoPack: monoPack,
    uiFontPack,
    uiFontMode: uiStacks.mode,
    mode: chatStacks.mode,
    bodyWeight,
    boldWeight,
  })
}

export async function syncFontAppearance(): Promise<void> {
  let fetchSettings: typeof fontApi.settings | undefined
  try {
    fetchSettings = fontApi?.settings
  } catch {
    return
  }
  if (typeof fetchSettings !== 'function') return
  if (syncInFlight) return syncInFlight
  syncInFlight = (async () => {
    try {
      const settings = await fetchSettings()
      await applyFontSettings(settings)
    } catch {
      /* keep current attributes cleanly when backend is starting or offline */
    } finally {
      syncInFlight = null
    }
  })()
  return syncInFlight
}
