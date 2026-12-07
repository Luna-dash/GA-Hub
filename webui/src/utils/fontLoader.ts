import { fontApi, type FontPackManifest, type FontRole, type FontSettings } from '@/api/client'
import { storageKeys } from '@/config/storageKeys'
import { resolveApiUrl } from '@/runtime/runtimeConfig'

export type FontPackMode = 'system' | 'latin-enhanced' | 'enhanced'
export type BoldStyle = 'restrained' | 'standard'

export const BODY_WEIGHT_MIN = 300
export const BODY_WEIGHT_MAX = 550
export const BODY_WEIGHT_DEFAULT = 400
export const BODY_WEIGHT_STEP = 5

export const BOLD_WEIGHT_MIN = 480
export const BOLD_WEIGHT_MAX = 750
export const BOLD_WEIGHT_STEP = 5
export const BOLD_WEIGHT_DEFAULT_RESTRAINED = 600
export const BOLD_WEIGHT_DEFAULT_STANDARD = 700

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
  activePack: string
  activeCjkPack: string
  activeLatinPack: string
  activeMonoPack: string
  mode: FontPackMode
  boldStyle: BoldStyle
  bodyWeight: number
  boldWeight: number
}

const registeredFacesByRole: Record<FontRole, Set<FontFace>> = {
  cjk: new Set<FontFace>(),
  latin: new Set<FontFace>(),
  mono: new Set<FontFace>(),
}
const loadedPackKeyByRole: Record<FontRole, string> = {
  cjk: '',
  latin: '',
  mono: '',
}
const previewFacesByRole: Record<FontRole, Set<FontFace>> = {
  cjk: new Set<FontFace>(),
  latin: new Set<FontFace>(),
  mono: new Set<FontFace>(),
}
const previewPackKeyByRole: Record<FontRole, string> = {
  cjk: '',
  latin: '',
  mono: '',
}
const cardSpecimenFacesByPack = new Map<string, { key: string; faces: Set<FontFace> }>()
const cardSpecimenInFlight = new Map<string, Promise<string | null>>()
let syncInFlight: Promise<void> | null = null

export function clampBodyWeight(value: unknown): number {
  const num = Number(value)
  if (!Number.isFinite(num)) return BODY_WEIGHT_DEFAULT
  return Math.max(BODY_WEIGHT_MIN, Math.min(BODY_WEIGHT_MAX, Math.round(num)))
}

export function clampBoldWeight(value: unknown, fallbackStyle: BoldStyle = 'restrained'): number {
  const num = Number(value)
  if (!Number.isFinite(num)) {
    return fallbackStyle === 'standard' ? BOLD_WEIGHT_DEFAULT_STANDARD : BOLD_WEIGHT_DEFAULT_RESTRAINED
  }
  return Math.max(BOLD_WEIGHT_MIN, Math.min(BOLD_WEIGHT_MAX, Math.round(num)))
}

export function computeFontWeightCssVars(opts: {
  mode: FontPackMode
  boldStyle: BoldStyle
  bodyWeight: number
  boldWeight: number
}): Record<string, string> {
  const body = clampBodyWeight(opts.bodyWeight)
  const bold = clampBoldWeight(opts.boldWeight, opts.boldStyle)
  const medium = Math.min(700, Math.round(body + (bold - body) * 0.45))

  let staticBodyStroke = '0px'
  let staticMediumStroke = '0px'
  let staticBoldStroke = '0px'
  if (opts.mode !== 'enhanced') {
    if (body > BODY_WEIGHT_DEFAULT) {
      const ratio = (body - BODY_WEIGHT_DEFAULT) / (BODY_WEIGHT_MAX - BODY_WEIGHT_DEFAULT)
      staticBodyStroke = `${(ratio * 0.22).toFixed(3)}px`
    }
    if (opts.boldStyle === 'restrained') {
      const boldRatio = Math.max(0, Math.min(1, (bold - BOLD_WEIGHT_MIN) / (700 - BOLD_WEIGHT_MIN)))
      staticMediumStroke = `${(0.08 + boldRatio * 0.12).toFixed(3)}px`
      staticBoldStroke = `${(0.12 + boldRatio * 0.18).toFixed(3)}px`
    }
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
      const boldStyle: BoldStyle = parsed.boldStyle === 'standard' ? 'standard' : 'restrained'
      const activePack = typeof parsed.activePack === 'string' && parsed.activePack ? parsed.activePack : 'system'
      return {
        activePack,
        activeCjkPack: typeof parsed.activeCjkPack === 'string' && parsed.activeCjkPack ? parsed.activeCjkPack : (mode === 'enhanced' ? activePack : 'system'),
        activeLatinPack: typeof parsed.activeLatinPack === 'string' && parsed.activeLatinPack ? parsed.activeLatinPack : 'system',
        activeMonoPack: typeof parsed.activeMonoPack === 'string' && parsed.activeMonoPack ? parsed.activeMonoPack : 'system',
        mode,
        boldStyle,
        bodyWeight: clampBodyWeight(parsed.bodyWeight),
        boldWeight: clampBoldWeight(parsed.boldWeight, boldStyle),
      }
    }
  } catch { /* ignore broken cache */ }
  return {
    activePack: 'system',
    activeCjkPack: 'system',
    activeLatinPack: 'system',
    activeMonoPack: 'system',
    mode: 'system',
    boldStyle: 'restrained',
    bodyWeight: BODY_WEIGHT_DEFAULT,
    boldWeight: BOLD_WEIGHT_DEFAULT_RESTRAINED,
  }
}

function writeCache(next: CachedFontAppearance): void {
  try {
    localStorage.setItem(storageKeys.fontAppearanceCache, JSON.stringify(next))
  } catch { /* ignore storage quota errors */ }
}

function applyRootAttributes(
  mode: FontPackMode,
  boldStyle: BoldStyle,
  bodyWeight: number,
  boldWeight: number,
  stacks?: { sansFamily: string; monoFamily: string },
): void {
  if (typeof document === 'undefined') return
  const root = document.documentElement
  root.dataset.fontPack = mode
  root.dataset.boldStyle = boldStyle
  const vars = computeFontWeightCssVars({ mode, boldStyle, bodyWeight, boldWeight })
  for (const [prop, value] of Object.entries(vars)) {
    root.style.setProperty(prop, value)
  }
  if (stacks) {
    root.style.setProperty('--ga-font-sans', stacks.sansFamily)
    root.style.setProperty('--ga-font-mono', stacks.monoFamily)
  }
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

function clearRegisteredRole(role: FontRole): void {
  deleteFaceSet(registeredFacesByRole[role])
  loadedPackKeyByRole[role] = ''
}

function clearRegisteredFaces(): void {
  clearRegisteredRole('cjk')
  clearRegisteredRole('latin')
  clearRegisteredRole('mono')
}

export function clearPreviewFontFaces(role?: FontRole): void {
  if (role) {
    deleteFaceSet(previewFacesByRole[role])
    previewPackKeyByRole[role] = ''
    return
  }
  deleteFaceSet(previewFacesByRole.cjk)
  deleteFaceSet(previewFacesByRole.latin)
  deleteFaceSet(previewFacesByRole.mono)
  previewPackKeyByRole.cjk = ''
  previewPackKeyByRole.latin = ''
  previewPackKeyByRole.mono = ''
}

export function clearCardSpecimenFaces(packId?: string): void {
  if (packId) {
    const entry = cardSpecimenFacesByPack.get(packId)
    if (entry) {
      deleteFaceSet(entry.faces)
      cardSpecimenFacesByPack.delete(packId)
    }
    return
  }
  for (const entry of cardSpecimenFacesByPack.values()) {
    deleteFaceSet(entry.faces)
  }
  cardSpecimenFacesByPack.clear()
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

function registerRoleManifest(manifest: FontPackManifest, role: FontRole): void {
  if (typeof document === 'undefined' || typeof FontFace === 'undefined' || !document.fonts) return
  if (loadedPackKeyByRole[role] === manifest.pack_id && registeredFacesByRole[role].size > 0) return
  clearRegisteredRole(role)
  addManifestFaces(manifest, registeredFacesByRole[role], { pathSegment: 'files' })
  loadedPackKeyByRole[role] = manifest.pack_id
}

export async function loadPreviewRolePack(
  role: FontRole,
  packId: string,
  opts: { installed: boolean },
): Promise<string | null> {
  if (packId === 'system') {
    clearPreviewFontFaces(role)
    return null
  }
  const previewFamily = `GA Preview ${role.toUpperCase()} ${packId}`
  const cacheKey = `${packId}:${opts.installed ? 'local' : 'remote'}`
  if (previewPackKeyByRole[role] === cacheKey && previewFacesByRole[role].size > 0) {
    return `'${previewFamily}'`
  }

  const manifest = opts.installed
    ? await fontApi.manifest(packId)
    : await fontApi.previewManifest(packId)

  if (typeof document !== 'undefined' && typeof FontFace !== 'undefined' && document.fonts) {
    clearPreviewFontFaces(role)
    addManifestFaces(manifest, previewFacesByRole[role], {
      pathSegment: opts.installed ? 'files' : 'preview-files',
      familyOverride: previewFamily,
    })
    previewPackKeyByRole[role] = cacheKey
  }
  return `'${previewFamily}'`
}

export async function loadCardSpecimenPack(
  packId: string,
  opts: { installed: boolean },
): Promise<string | null> {
  if (packId === 'system') return null
  const specimenFamily = `GA Card ${packId}`
  const cacheKey = `${packId}:${opts.installed ? 'local' : 'remote'}`
  const existing = cardSpecimenFacesByPack.get(packId)
  if (existing && existing.key === cacheKey && existing.faces.size > 0) {
    return `'${specimenFamily}'`
  }

  const pending = cardSpecimenInFlight.get(cacheKey)
  if (pending) return pending

  const task = (async () => {
    try {
      const fetcher = opts.installed ? fontApi?.manifest : fontApi?.previewManifest
      if (typeof fetcher !== 'function') return null
      const manifest = await fetcher(packId)
      if (!manifest?.faces?.length) return null
      if (typeof document !== 'undefined' && typeof FontFace !== 'undefined' && document.fonts) {
        clearCardSpecimenFaces(packId)
        const faces = new Set<FontFace>()
        addManifestFaces(manifest, faces, {
          pathSegment: opts.installed ? 'files' : 'preview-files',
          familyOverride: specimenFamily,
        })
        cardSpecimenFacesByPack.set(packId, { key: cacheKey, faces })
      }
      return `'${specimenFamily}'`
    } finally {
      cardSpecimenInFlight.delete(cacheKey)
    }
  })()

  cardSpecimenInFlight.set(cacheKey, task)
  return task
}

export async function loadPreviewFontPack(
  packId: string,
  opts: { installed: boolean; mode: FontPackMode; role?: FontRole },
): Promise<PreviewFontSpec> {
  const role: FontRole = opts.role ?? (opts.mode === 'latin-enhanced' ? 'latin' : 'cjk')
  const token = await loadPreviewRolePack(role, packId, { installed: opts.installed })
  return buildComposedFontStacks({
    latinFamily: role === 'latin' ? token : null,
    cjkFamily: role === 'cjk' ? token : null,
    monoFamily: role === 'mono' ? token : null,
  })
}

export function initFontAppearance(): void {
  const cached = readCache()
  applyRootAttributes(cached.mode, cached.boldStyle, cached.bodyWeight, cached.boldWeight)
}

export function applyLiveWeightVars(opts: {
  boldStyle: BoldStyle
  bodyWeight: number
  boldWeight: number
}): void {
  const cached = readCache()
  applyRootAttributes(cached.mode, opts.boldStyle, opts.bodyWeight, opts.boldWeight)
}

export async function applyFontSettings(settings: FontSettings): Promise<void> {
  const boldStyle: BoldStyle = settings.bold_style === 'standard' ? 'standard' : 'restrained'
  const bodyWeight = clampBodyWeight(settings.body_weight)
  const boldWeight = clampBoldWeight(settings.bold_weight, boldStyle)

  const installedById = new Map(settings.packs.filter((p) => p.installed).map((p) => [p.id, p]))
  const resolveSlot = (explicit: string | undefined, role: FontRole): string => {
    const candidate = explicit || 'system'
    if (candidate === 'system') return 'system'
    return installedById.has(candidate) ? candidate : 'system'
  }

  let cjkPack = settings.active_cjk_pack !== undefined
    ? resolveSlot(settings.active_cjk_pack, 'cjk')
    : (settings.active_pack && settings.active_pack !== 'system' && installedById.get(settings.active_pack)?.mode === 'enhanced'
      ? settings.active_pack
      : 'system')
  let latinPack = settings.active_latin_pack !== undefined
    ? resolveSlot(settings.active_latin_pack, 'latin')
    : 'system'
  let monoPack = settings.active_mono_pack !== undefined
    ? resolveSlot(settings.active_mono_pack, 'mono')
    : 'system'

  const roles: Array<[FontRole, string]> = [
    ['cjk', cjkPack],
    ['latin', latinPack],
    ['mono', monoPack],
  ]

  await Promise.all(roles.map(async ([role, packId]) => {
    if (packId === 'system') {
      clearRegisteredRole(role)
      return
    }
    try {
      const manifest = await fontApi.manifest(packId)
      registerRoleManifest(manifest, role)
    } catch {
      clearRegisteredRole(role)
      if (role === 'cjk') cjkPack = 'system'
      if (role === 'latin') latinPack = 'system'
      if (role === 'mono') monoPack = 'system'
    }
  }))

  const hasCjk = cjkPack !== 'system' && registeredFacesByRole.cjk.size > 0
  const hasLatin = latinPack !== 'system' && registeredFacesByRole.latin.size > 0
  const hasMono = monoPack !== 'system' && registeredFacesByRole.mono.size > 0

  const stacks = buildComposedFontStacks({
    latinFamily: hasLatin ? "'GA Latin Sans'" : null,
    cjkFamily: hasCjk ? "'GA CJK Sans'" : null,
    monoFamily: hasMono ? "'GA Mono'" : null,
  })
  const activePack = cjkPack !== 'system' ? cjkPack : (latinPack !== 'system' ? latinPack : monoPack)

  applyRootAttributes(stacks.mode, boldStyle, bodyWeight, boldWeight, stacks)
  writeCache({
    activePack,
    activeCjkPack: cjkPack,
    activeLatinPack: latinPack,
    activeMonoPack: monoPack,
    mode: stacks.mode,
    boldStyle,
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
