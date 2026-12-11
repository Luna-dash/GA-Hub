import { useEffect, useRef, useState, type CSSProperties, type ChangeEvent } from 'react'
import { createPortal } from 'react-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Check, Download, Trash2, Upload } from 'lucide-react'
import { RotateCcw } from '@/components/ActionIcons'
import { fontApi, type FontPackInfo, type FontRole, type FontSettings } from '@/api/client'
import { QueryLoadState } from '@/components/QueryLoadState'
import { queryKeys } from '@/queries/queryKeys'
import { dialog } from '@/stores/dialogStore'
import { toast } from '@/stores/toastStore'
import {
  applyFontSettings,
  applyLiveWeightVars,
  BODY_WEIGHT_DEFAULT,
  BODY_WEIGHT_MAX,
  BODY_WEIGHT_MIN,
  BODY_WEIGHT_STEP,
  BOLD_WEIGHT_DEFAULT_RESTRAINED,
  BOLD_WEIGHT_MAX,
  BOLD_WEIGHT_MIN,
  BOLD_WEIGHT_STEP,
  buildCardSpecimenFontFamily,
  buildComposedFontStacks,
  clampBodyWeight,
  clampBoldWeight,
  clearCardSpecimenFaces,
  clearPreviewFontFaces,
  computeFontWeightCssVars,
  loadCardSpecimenPack,
  loadPreviewRolePack,
  type BoldStyle,
} from '@/utils/fontLoader'
import { errorMessageFromError } from '@/utils/sessionUi'

export interface FontAppearancePanelProps {
  headerActionsTarget?: HTMLElement | null
}

const DEFAULT_BOLD_STYLE: BoldStyle = 'restrained'

const ROLE_TABS: ReadonlyArray<{
  role: FontRole
  label: string
  systemTitle: string
  systemDesc: string
}> = [
  {
    role: 'cjk',
    label: '中文字体',
    systemTitle: '系统默认（雅黑 UI / 苹方）',
    systemDesc: '仅覆盖中文字符，可与任选英文字体、代码字体自由混搭。',
  },
  {
    role: 'latin',
    label: '英文字体',
    systemTitle: '系统默认（Segoe UI / SF Pro）',
    systemDesc: 'Segoe UI / SF Pro 0123456789 — 独立控制英文正文与页面数字（含斜体），不影响中文与代码。',
  },
  {
    role: 'mono',
    label: '代码等宽',
    systemTitle: '系统默认（Cascadia Mono / Consolas）',
    systemDesc: '0123456789 · fn demo() => ok · 独立控制行内代码、代码块与等宽数值列。',
  },
]

const CHROME_RESET_STYLE = {
  '--ga-body-weight': '400',
  '--ga-medium-weight': '500',
  '--ga-bold-weight': '600',
  '--ga-static-body-stroke': '0px',
  '--ga-static-medium-stroke': '0px',
  '--ga-static-bold-stroke': '0px',
} as CSSProperties

function formatMegabytes(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B'
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function packRole(pack: FontPackInfo): FontRole {
  if (pack.role === 'latin' || pack.role === 'mono') return pack.role
  return pack.mode === 'latin-enhanced' ? 'latin' : 'cjk'
}

export function FontAppearancePanel({ headerActionsTarget }: FontAppearancePanelProps = {}) {
  const qc = useQueryClient()
  const fileRef = useRef<HTMLInputElement | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [importing, setImporting] = useState(false)
  const busyRef = useRef(false)
  const lastDownloadPhaseRef = useRef<string | null>(null)

  const [roleTab, setRoleTab] = useState<FontRole>('cjk')

  const fontsQuery = useQuery({
    queryKey: queryKeys.appearance.fonts,
    queryFn: fontApi.settings,
    refetchInterval: (query) => {
      const data = query.state.data as FontSettings | undefined
      return data?.download?.phase === 'downloading' ? 500 : false
    },
  })

  const data = fontsQuery.data
  const downloading = data?.download?.phase === 'downloading' ? data.download : null
  const downloadError = data?.download?.phase === 'error' ? data.download.error : null

  const activeCjk = data?.active_cjk_pack ?? data?.active_pack ?? 'system'
  const activeLatin = data?.active_latin_pack ?? 'system'
  const activeMono = data?.active_mono_pack ?? 'system'
  const activeUiFont = data?.ui_font_pack ?? 'system'
  const activeByRole: Record<FontRole, string> = {
    cjk: activeCjk,
    latin: activeLatin,
    mono: activeMono,
  }
  const hasAnyCustomPack =
    activeCjk !== 'system' || activeLatin !== 'system' || activeMono !== 'system'
  const installedUiPacks = (data?.packs ?? []).filter((p) => p.installed && packRole(p) !== 'mono')
  const selectUiFontValue =
    activeUiFont === 'system' || activeUiFont === 'follow-chat' || installedUiPacks.some((p) => p.id === activeUiFont)
      ? activeUiFont
      : 'system'

  const boldStyle: BoldStyle = DEFAULT_BOLD_STYLE

  const [previewByRole, setPreviewByRole] = useState<Record<FontRole, string>>({
    cjk: 'system',
    latin: 'system',
    mono: 'system',
  })
  const userPickedRoleRef = useRef<Record<FontRole, boolean>>({
    cjk: false,
    latin: false,
    mono: false,
  })
  const [previewFamilies, setPreviewFamilies] = useState<{
    cjk: string | null
    latin: string | null
    mono: string | null
  }>({ cjk: null, latin: null, mono: null })
  const [cardFamilies, setCardFamilies] = useState<Record<string, string>>({})
  const [previewLoadingRole, setPreviewLoadingRole] = useState<FontRole | null>(null)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const previewSeqRef = useRef<Record<FontRole, number>>({ cjk: 0, latin: 0, mono: 0 })

  const [draftBodyWeight, setDraftBodyWeight] = useState<number>(BODY_WEIGHT_DEFAULT)
  const [draftBoldWeight, setDraftBoldWeight] = useState<number>(BOLD_WEIGHT_DEFAULT_RESTRAINED)
  const sliderSaveTimerRef = useRef<number | null>(null)

  useEffect(() => {
    if (!data) return
    const phase = data.download?.phase ?? null
    if (lastDownloadPhaseRef.current === 'downloading' && phase === 'ready') {
      if (data.download?.pack_id === 'all') {
        toast.success('全部字体已下载完成，可随时点击卡片试看或启用')
      } else {
        toast.success('字体包已下载并启用')
        const dlRole = data.packs.find((p) => p.id === data.download?.pack_id)?.role as FontRole | undefined
        if (dlRole) userPickedRoleRef.current[dlRole] = false
      }
    }
    lastDownloadPhaseRef.current = phase
    const nextActive: Record<FontRole, string> = {
      cjk: data.active_cjk_pack ?? data.active_pack ?? 'system',
      latin: data.active_latin_pack ?? 'system',
      mono: data.active_mono_pack ?? 'system',
    }
    setPreviewByRole((prev) => ({
      cjk: userPickedRoleRef.current.cjk ? prev.cjk : nextActive.cjk,
      latin: userPickedRoleRef.current.latin ? prev.latin : nextActive.latin,
      mono: userPickedRoleRef.current.mono ? prev.mono : nextActive.mono,
    }))
    setDraftBodyWeight(clampBodyWeight(data.body_weight))
    setDraftBoldWeight(clampBoldWeight(data.bold_weight, DEFAULT_BOLD_STYLE))
    void applyFontSettings(
      data.bold_style === DEFAULT_BOLD_STYLE ? data : { ...data, bold_style: DEFAULT_BOLD_STYLE },
    )
  }, [data])

  useEffect(() => {
    return () => {
      if (sliderSaveTimerRef.current !== null) {
        window.clearTimeout(sliderSaveTimerRef.current)
      }
      clearPreviewFontFaces()
      clearCardSpecimenFaces()
    }
  }, [])

  const previewInstalledByRole = (role: FontRole, packId: string) =>
    packId === 'system' ? true : Boolean(data?.packs.find((p) => p.id === packId)?.installed)

  const syncRolePreview = (role: FontRole, packId: string) => {
    const seq = ++previewSeqRef.current[role]
    if (packId === 'system') {
      clearPreviewFontFaces(role)
      setPreviewFamilies((prev) => ({ ...prev, [role]: null }))
      setPreviewLoadingRole((cur) => (cur === role ? null : cur))
      setPreviewError(null)
      return
    }
    const installed = previewInstalledByRole(role, packId)
    setPreviewLoadingRole(role)
    setPreviewError(null)
    void loadPreviewRolePack(role, packId, { installed })
      .then((familyToken) => {
        if (previewSeqRef.current[role] !== seq) return
        setPreviewFamilies((prev) => ({ ...prev, [role]: familyToken }))
        setPreviewLoadingRole((cur) => (cur === role ? null : cur))
      })
      .catch((err) => {
        if (previewSeqRef.current[role] !== seq) return
        setPreviewFamilies((prev) => ({ ...prev, [role]: null }))
        setPreviewLoadingRole((cur) => (cur === role ? null : cur))
        setPreviewError(errorMessageFromError(err))
      })
  }

  const packInventoryKey = (data?.packs ?? [])
    .map((p) => `${p.id}:${p.installed ? 1 : 0}:${p.installed_bytes}`)
    .join('|')

  useEffect(() => {
    if (!data) return
    syncRolePreview('cjk', previewByRole.cjk)
    syncRolePreview('latin', previewByRole.latin)
    syncRolePreview('mono', previewByRole.mono)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    Boolean(data),
    packInventoryKey,
    previewByRole.cjk,
    previewByRole.latin,
    previewByRole.mono,
  ])

  useEffect(() => {
    if (!data) return
    let alive = true
    const packsForRole = data.packs.filter((p) => packRole(p) === roleTab)
    for (const pack of packsForRole) {
      void loadCardSpecimenPack(pack.id, { installed: pack.installed })
        .then((familyToken) => {
          if (!alive || !familyToken) return
          setCardFamilies((prev) => (
            prev[pack.id] === familyToken ? prev : { ...prev, [pack.id]: familyToken }
          ))
        })
        .catch(() => { /* keep fallback specimen quietly if offline or preview unavailable */ })
    }
    return () => { alive = false }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [Boolean(data), packInventoryKey, roleTab])

  const applyAndCache = async (next: FontSettings) => {
    qc.setQueryData(queryKeys.appearance.fonts, next)
    await applyFontSettings(
      next.bold_style === DEFAULT_BOLD_STYLE ? next : { ...next, bold_style: DEFAULT_BOLD_STYLE },
    )
  }

  const handleSelectPreview = (role: FontRole, packId: string) => {
    userPickedRoleRef.current[role] = packId !== activeByRole[role]
    setPreviewByRole((prev) => ({ ...prev, [role]: packId }))
  }

  const handleResetAllPreview = () => {
    userPickedRoleRef.current = { cjk: false, latin: false, mono: false }
    setPreviewByRole({ ...activeByRole })
  }

  const handleDownload = async (packId: string) => {
    if (busyRef.current) return
    busyRef.current = true
    setBusyId(packId)
    try {
      const next = await fontApi.download(packId)
      const targetPack = next.packs.find((p) => p.id === packId)
      const r = targetPack ? packRole(targetPack) : roleTab
      userPickedRoleRef.current[r] = false
      setPreviewByRole((prev) => ({ ...prev, [r]: packId }))
      await applyAndCache(next)
    } catch (error) {
      toast.error('字体下载启动失败：' + errorMessageFromError(error))
    } finally {
      busyRef.current = false
      setBusyId(null)
    }
  }

  const handleDownloadAll = async () => {
    if (busyRef.current) return
    busyRef.current = true
    setBusyId('download-all')
    try {
      const next = await fontApi.downloadAll()
      await applyAndCache(next)
    } catch (error) {
      toast.error('一键下载启动失败：' + errorMessageFromError(error))
    } finally {
      busyRef.current = false
      setBusyId(null)
    }
  }

  const handleActivate = async (packId: string, role?: FontRole) => {
    if (busyRef.current) return
    busyRef.current = true
    setBusyId(`activate:${packId}${role ? `:${role}` : ''}`)
    try {
      const next = await fontApi.activate(packId, role)
      if (packId === 'system' && !role) {
        userPickedRoleRef.current = { cjk: false, latin: false, mono: false }
        setPreviewByRole({ cjk: 'system', latin: 'system', mono: 'system' })
      } else {
        const targetRole =
          role ?? (data?.packs.find((p) => p.id === packId) ? packRole(data.packs.find((p) => p.id === packId)!) : roleTab)
        userPickedRoleRef.current[targetRole] = false
        setPreviewByRole((prev) => ({ ...prev, [targetRole]: packId }))
      }
      await applyAndCache(next)
      toast.success(packId === 'system' ? '已切回系统默认字体策略' : '已切换字体方案')
    } catch (error) {
      toast.error('切换字体失败：' + errorMessageFromError(error))
    } finally {
      busyRef.current = false
      setBusyId(null)
    }
  }

  const handleDelete = async (pack: FontPackInfo) => {
    if (busyRef.current) return
    busyRef.current = true
    try {
      const ok = await dialog.confirm(
        `移除字体包「${pack.name}」？`,
        '将删除本地已下载的字体文件，之后如需使用需重新下载。',
        { confirmText: '移除', tone: 'danger' },
      )
      if (!ok) return
      setBusyId(`delete:${pack.id}`)
      const next = await fontApi.deletePack(pack.id)
      clearCardSpecimenFaces(pack.id)
      setCardFamilies((prev) => {
        if (!(pack.id in prev)) return prev
        const nextMap = { ...prev }
        delete nextMap[pack.id]
        return nextMap
      })
      const r = packRole(pack)
      if (previewByRole[r] === pack.id) {
        userPickedRoleRef.current[r] = false
        setPreviewByRole((prev) => ({
          ...prev,
          [r]: r === 'cjk'
            ? (next.active_cjk_pack ?? 'system')
            : r === 'latin'
              ? (next.active_latin_pack ?? 'system')
              : (next.active_mono_pack ?? 'system'),
        }))
      }
      await applyAndCache(next)
      toast.success(`已移除 ${pack.name}`)
    } catch (error) {
      toast.error('移除字体失败：' + errorMessageFromError(error))
    } finally {
      busyRef.current = false
      setBusyId(null)
    }
  }

  const scheduleWeightPersist = (nextBodyWeight: number, nextBoldWeight: number) => {
    applyLiveWeightVars({
      boldStyle,
      bodyWeight: nextBodyWeight,
      boldWeight: nextBoldWeight,
    })
    if (sliderSaveTimerRef.current !== null) {
      window.clearTimeout(sliderSaveTimerRef.current)
    }
    sliderSaveTimerRef.current = window.setTimeout(() => {
      sliderSaveTimerRef.current = null
      const payload =
        data?.bold_style && data.bold_style !== DEFAULT_BOLD_STYLE
          ? { bold_style: DEFAULT_BOLD_STYLE, body_weight: nextBodyWeight, bold_weight: nextBoldWeight }
          : { body_weight: nextBodyWeight, bold_weight: nextBoldWeight }
      void fontApi
        .updatePreferences(payload)
        .then((next) => applyAndCache(next))
        .catch((error) => {
          toast.error('保存字重微调失败：' + errorMessageFromError(error))
        })
    }, 220)
  }

  const handleBodyWeightChange = (value: number) => {
    const next = clampBodyWeight(value)
    setDraftBodyWeight(next)
    scheduleWeightPersist(next, draftBoldWeight)
  }

  const handleBoldWeightChange = (value: number) => {
    const next = clampBoldWeight(value, boldStyle)
    setDraftBoldWeight(next)
    scheduleWeightPersist(draftBodyWeight, next)
  }

  const handleUiFontChange = async (nextUiPack: string) => {
    if (busyRef.current || nextUiPack === activeUiFont) return
    busyRef.current = true
    setBusyId(`ui-font:${nextUiPack}`)
    try {
      const next = await fontApi.updatePreferences({ ui_font_pack: nextUiPack })
      await applyAndCache(next)
      toast.success(
        nextUiPack === 'system'
          ? 'UI 界面已恢复系统默认字体'
          : nextUiPack === 'follow-chat'
            ? 'UI 界面字体已设为跟随会话区'
            : `UI 界面字体已切换为 ${shortNameById(nextUiPack)}`,
      )
    } catch (error) {
      toast.error('切换 UI 界面字体失败：' + errorMessageFromError(error))
    } finally {
      busyRef.current = false
      setBusyId(null)
    }
  }

  const handleImportChange = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0]
    event.target.value = ''
    if (!file || busyRef.current) return
    busyRef.current = true
    setImporting(true)
    try {
      const next = await fontApi.importFile(file, roleTab)
      clearCardSpecimenFaces('custom')
      setCardFamilies((prev) => {
        if (!('custom' in prev)) return prev
        const nextMap = { ...prev }
        delete nextMap.custom
        return nextMap
      })
      userPickedRoleRef.current[roleTab] = false
      setPreviewByRole((prev) => ({ ...prev, [roleTab]: 'custom' }))
      await applyAndCache(next)
      toast.success(`已导入并启用：${file.name}`)
    } catch (error) {
      toast.error('导入字体失败：' + errorMessageFromError(error))
    } finally {
      busyRef.current = false
      setImporting(false)
    }
  }

  const shortNameById = (id: string) =>
    id === 'system'
      ? '系统默认'
      : (data?.packs.find((p) => p.id === id)?.name ?? id)

  const composedPreview = buildComposedFontStacks({
    latinFamily: previewFamilies.latin,
    cjkFamily: previewFamilies.cjk,
    monoFamily: previewFamilies.mono,
  })
  const previewIsModified =
    previewByRole.cjk !== activeCjk ||
    previewByRole.latin !== activeLatin ||
    previewByRole.mono !== activeMono

  const currentTabPreviewId = previewByRole[roleTab]
  const currentTabActiveId = activeByRole[roleTab]
  const currentTabPreviewInfo = data?.packs.find((p) => p.id === currentTabPreviewId) ?? null
  const currentTabPreviewInstalled =
    currentTabPreviewId === 'system' ? true : Boolean(currentTabPreviewInfo?.installed)

  const activeTabMeta = ROLE_TABS.find((t) => t.role === roleTab)!
  const rolePacks = (data?.packs ?? []).filter((p) => packRole(p) === roleTab)

  const previewVars = computeFontWeightCssVars({
    mode: composedPreview.mode,
    boldStyle,
    bodyWeight: draftBodyWeight,
    boldWeight: draftBoldWeight,
  })
  const previewMediumWeight = Number(previewVars['--ga-medium-weight']) || 500
  const previewCanvasStyle = {
    ...previewVars,
    '--ga-font-sans': composedPreview.sansFamily,
    '--ga-font-mono': composedPreview.monoFamily,
  } as CSSProperties

  const dlPercent =
    downloading && downloading.total_bytes && downloading.total_bytes > 0
      ? Math.min(100, Math.round((downloading.received_bytes / downloading.total_bytes) * 100))
      : null

  const anyDownloading = Boolean(downloading)
  const busyOrLocked = importing || busyId !== null
  const uninstalledPacks = (data?.packs ?? []).filter((p) => !p.installed)
  const uninstalledBytes = uninstalledPacks.reduce((sum, p) => sum + (p.approx_bytes || 0), 0)
  const isBatchDownloading = downloading?.pack_id === 'all' || busyId === 'download-all'

  const weightControls = [
    {
      key: 'body',
      label: '正文字重',
      ariaLabel: '正文字重无级调节',
      min: BODY_WEIGHT_MIN,
      max: BODY_WEIGHT_MAX,
      step: BODY_WEIGHT_STEP,
      value: draftBodyWeight,
      def: BODY_WEIGHT_DEFAULT,
      resetTitle: `恢复默认正文字重 (${BODY_WEIGHT_DEFAULT})`,
      onChange: handleBodyWeightChange,
    },
    {
      key: 'bold',
      label: '加粗对比',
      ariaLabel: '加粗字重无级调节',
      min: BOLD_WEIGHT_MIN,
      max: BOLD_WEIGHT_MAX,
      step: BOLD_WEIGHT_STEP,
      value: draftBoldWeight,
      def: BOLD_WEIGHT_DEFAULT_RESTRAINED,
      resetTitle: `恢复默认加粗字重 (${BOLD_WEIGHT_DEFAULT_RESTRAINED})`,
      onChange: handleBoldWeightChange,
    },
  ] as const

  const globalActions = (
    <>
      {uninstalledPacks.length > 0 && (
        <button
          type="button"
          disabled={anyDownloading || busyOrLocked}
          onClick={() => { void handleDownloadAll() }}
          title={`一次下载全部 ${uninstalledPacks.length} 个未安装字体（约 ${formatMegabytes(uninstalledBytes)}），不改变当前已启用字体`}
          className="ga-btn-sm-primary"
        >
          <Download className="h-3.5 w-3.5" aria-hidden="true" />
          <span>
            {isBatchDownloading
              ? '一键下载中…'
              : `一键下载全部 (${uninstalledPacks.length})`}
          </span>
        </button>
      )}
      {hasAnyCustomPack && (
        <button
          type="button"
          disabled={busyOrLocked}
          onClick={() => { void handleActivate('system') }}
          className="ga-btn-sm"
        >
          {busyId === 'activate:system' ? '切换中…' : '切回系统默认'}
        </button>
      )}
      <button
        type="button"
        disabled={busyOrLocked || anyDownloading}
        onClick={() => fileRef.current?.click()}
        className="ga-btn-sm"
      >
        <Upload className="h-3.5 w-3.5" aria-hidden="true" />
        <span>{importing ? '导入中…' : '导入本地字体…'}</span>
      </button>
    </>
  )

  return (
    <div className="space-y-3">
      <input
        ref={fileRef}
        type="file"
        accept=".woff2,.ttf,.otf"
        onChange={(e) => { void handleImportChange(e) }}
        className="hidden"
      />

      {headerActionsTarget
        ? createPortal(globalActions, headerActionsTarget)
        : (
          <div className="flex items-center justify-end gap-1.5 flex-wrap">
            {globalActions}
          </div>
        )}

      {/* 0. UI 界面字体（简单独立入口） */}
      <section
        aria-label="UI 界面字体"
        data-ui-font-settings
        className="ga-paper-card px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2.5"
      >
        <div className="min-w-0 space-y-0.5">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs font-semibold text-ink">UI 界面字体</span>
            <span className="rounded-md bg-bg-soft px-1.5 py-0.5 text-[10px] font-medium text-ink-muted ring-1 ring-line/45">
              侧边栏 · 会话管理栏 · 导航与设置
            </span>
          </div>
          <p className="text-[11px] text-ink-faint">
            默认保持系统字体，不随下方会话区方案变动；已下载的中/英字体也可在此直接选用。
          </p>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          <select
            aria-label="UI 界面字体"
            value={selectUiFontValue}
            disabled={busyOrLocked || anyDownloading}
            onChange={(e) => { void handleUiFontChange(e.target.value) }}
            className="ga-input w-auto min-w-[12.5rem] py-1 text-xs"
          >
            <option value="system">系统默认（雅黑 UI / 苹方）</option>
            <option value="follow-chat">跟随会话区字体</option>
            {installedUiPacks.length > 0 && (
              <optgroup label="已安装字体">
                {installedUiPacks.map((pack) => (
                  <option key={pack.id} value={pack.id}>
                    {pack.name}（{packRole(pack) === 'latin' ? '英文' : '中文'}）
                  </option>
                ))}
              </optgroup>
            )}
          </select>
          <button
            type="button"
            disabled={busyOrLocked || anyDownloading || activeUiFont === 'system'}
            onClick={() => { void handleUiFontChange('system') }}
            className="ga-btn-icon-ghost h-7 w-7 disabled:opacity-35"
            title="恢复 UI 默认字体 (系统默认)"
            aria-label="恢复 UI 默认字体"
          >
            <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        </div>
      </section>

      {/* 1. 效果展示区 */}
      <section
        aria-label="字体效果展示"
        data-font-preview-canvas={currentTabPreviewId}
        data-preview-cjk={previewByRole.cjk}
        data-preview-latin={previewByRole.latin}
        data-preview-mono={previewByRole.mono}
        data-preview-font-pack={composedPreview.mode}
        data-preview-bold-style={boldStyle}
        style={previewCanvasStyle}
        className="ga-paper-canvas rounded-xl border border-line/80 p-3.5 space-y-2.5"
      >
        <div
          style={CHROME_RESET_STYLE}
          className="flex h-7 items-center justify-between gap-2 text-[11px]"
        >
          <div className="flex min-w-0 flex-1 items-center gap-2 overflow-hidden">
            <span className="shrink-0 rounded-md bg-bg-soft px-1.5 py-0.5 text-[10px] font-medium leading-none text-ink-muted ring-1 ring-line/45">
              会话区方案
            </span>
            {!previewIsModified ? (
              <span className="shrink-0 rounded-md bg-status-success-soft border border-status-success-line px-1.5 py-0.5 text-[10px] font-medium leading-none text-status-success">
                当前生效中
              </span>
            ) : (
              <span className="shrink-0 rounded-md bg-accent-soft/70 border border-accent/40 px-1.5 py-0.5 text-[10px] font-medium leading-none text-accent">
                试看中 · 尚未应用到全局
              </span>
            )}
            <span
              className="min-w-0 truncate text-ink-muted"
              title={`中文 ${shortNameById(previewByRole.cjk)} · 英文 ${shortNameById(previewByRole.latin)} · 代码 ${shortNameById(previewByRole.mono)}`}
            >
              中 {shortNameById(previewByRole.cjk)} · 英 {shortNameById(previewByRole.latin)} · 码 {shortNameById(previewByRole.mono)}
            </span>
            {previewLoadingRole && (
              <span className="shrink-0 text-[10px] text-status-info">加载切片中…</span>
            )}
          </div>

          <div className="flex h-7 shrink-0 items-center gap-1.5">
            {previewIsModified && (
              <>
                <button
                  type="button"
                  onClick={handleResetAllPreview}
                  className="ga-btn-sm px-2 py-0.5 text-[11px]"
                >
                  回到当前字体
                </button>
                {currentTabPreviewId !== currentTabActiveId && (
                  currentTabPreviewId === 'system' ? (
                    <button
                      type="button"
                      disabled={busyOrLocked}
                      onClick={() => { void handleActivate('system', roleTab) }}
                      className="ga-btn-sm-primary px-2.5 py-0.5 text-[11px]"
                    >
                      应用系统默认
                    </button>
                  ) : currentTabPreviewInstalled ? (
                    <button
                      type="button"
                      disabled={anyDownloading || busyOrLocked}
                      onClick={() => { void handleActivate(currentTabPreviewId, roleTab) }}
                      className="ga-btn-sm-primary px-2.5 py-0.5 text-[11px]"
                    >
                      应用此字体
                    </button>
                  ) : (
                    <button
                      type="button"
                      disabled={anyDownloading || busyOrLocked}
                      onClick={() => { void handleDownload(currentTabPreviewId) }}
                      className="ga-btn-sm-primary px-2.5 py-0.5 text-[11px]"
                    >
                      下载并应用
                    </button>
                  )
                )}
              </>
            )}
          </div>
        </div>

        {previewError && (
          <div className="rounded-md border border-status-warning-line bg-status-warning-soft px-2.5 py-1.5 text-[11px] text-status-warning">
            预览字体切片加载失败（{previewError}），暂时以回退字体展示；仍可直接下载安装。
          </div>
        )}

        <div
          data-font-preview-sample
          className="rounded-lg border border-line/70 bg-bg-card px-3.5 py-2.5 space-y-1.5 text-ink"
        >
          <div className="flex h-6 items-center overflow-hidden text-sm leading-6">
            <p className="m-0 whitespace-nowrap truncate">
              汉字阅读质感与 Western Typography 混排对照（Gyra 2026）
            </p>
          </div>
          <div className="flex h-6 items-center gap-3 overflow-hidden whitespace-nowrap text-xs leading-6 tabular-nums">
            <span>正文 Regular ({draftBodyWeight})</span>
            <span className="text-ink-faint">·</span>
            <span className="font-medium">次标题 Medium ({previewMediumWeight})</span>
            <span className="text-ink-faint">·</span>
            <strong>粗体 Bold ({draftBoldWeight})</strong>
            <span className="text-ink-faint">·</span>
            <span className="italic text-ink-muted">Italic 斜体</span>
          </div>
          <div className="flex h-7 items-center overflow-hidden whitespace-nowrap text-xs leading-6">
            <code className="font-mono text-[11px] px-2 py-0.5 rounded bg-bg-soft border border-line/70 tabular-nums">
              0123456789 · fn preview(a, b) =&gt; a !== b
            </code>
          </div>
        </div>
      </section>

      {/* 2. 比例调整区（默认防膨胀策略） */}
      <section
        aria-label="字重比例调节"
        data-font-weight-controls
        className="ga-paper-card px-3.5 py-2.5"
      >
        <div className="grid grid-cols-1 md:grid-cols-2 divide-y md:divide-y-0 md:divide-x divide-line/45">
          {weightControls.map((ctrl, idx) => (
            <div
              key={ctrl.key}
              className={`flex items-center gap-2.5 ${
                idx === 0 ? 'pb-2 md:pb-0 md:pr-4' : 'pt-2 md:pt-0 md:pl-4'
              }`}
            >
              <span className="shrink-0 text-xs font-medium text-ink">{ctrl.label}</span>
              <input
                type="range"
                min={ctrl.min}
                max={ctrl.max}
                step={ctrl.step}
                value={ctrl.value}
                disabled={busyOrLocked}
                onChange={(e) => ctrl.onChange(Number(e.target.value))}
                aria-label={ctrl.ariaLabel}
                className="w-0 min-w-0 flex-1 accent-accent"
              />
              <output className="w-8 shrink-0 text-right text-xs font-mono font-medium tabular-nums text-accent">
                {ctrl.value}
              </output>
              <button
                type="button"
                disabled={busyOrLocked || ctrl.value === ctrl.def}
                onClick={() => ctrl.onChange(ctrl.def)}
                className="ga-btn-icon-ghost h-6 w-6 disabled:opacity-35"
                title={ctrl.resetTitle}
                aria-label={ctrl.resetTitle}
              >
                <RotateCcw className="h-3 w-3" aria-hidden="true" />
              </button>
            </div>
          ))}
        </div>
      </section>

      {downloading && (
        <div role="status" className="rounded-lg border border-status-info-line bg-status-info-soft px-3 py-2.5 space-y-1.5 text-xs text-status-info">
          <div className="flex items-center justify-between gap-2">
            <span>
              {downloading.pack_id === 'all'
                ? `正在一键下载（${downloading.queue_index ?? 1}/${downloading.queue_total ?? uninstalledPacks.length}）：${downloading.current_name ?? '字体包'}…`
                : `正在下载 ${data?.packs.find((p) => p.id === downloading.pack_id)?.name ?? downloading.pack_id}…`}
            </span>
            <span className="font-mono tabular-nums">
              {formatMegabytes(downloading.received_bytes)}
              {downloading.total_bytes ? ` / ${formatMegabytes(downloading.total_bytes)}${dlPercent !== null ? ` (${dlPercent}%)` : ''}` : ''}
            </span>
          </div>
          <div className="ga-progress-track">
            <div
              className="ga-progress-fill"
              style={{ width: `${dlPercent ?? 30}%` }}
            />
          </div>
        </div>
      )}

      {downloadError && (
        <div role="alert" className="rounded-lg border border-status-danger-line bg-status-danger-soft px-3 py-2 text-xs text-status-danger break-words">
          上次下载失败：{downloadError}
        </div>
      )}

      {/* 3. 字体选择区 */}
      <section aria-label="字体选择" className="ga-paper-card p-3.5 space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="ga-segmented text-xs" role="tablist" aria-label="字体类别">
            {ROLE_TABS.map((tab) => {
              const selected = roleTab === tab.role
              const activeName = shortNameById(activeByRole[tab.role])
              return (
                <button
                  key={tab.role}
                  type="button"
                  role="tab"
                  aria-selected={selected}
                  data-font-role-tab={tab.role}
                  onClick={() => setRoleTab(tab.role)}
                  className={`ga-segmented-btn ${selected ? 'ga-segmented-btn-active' : ''}`}
                >
                  <span>{tab.label}</span>
                  {activeByRole[tab.role] !== 'system' && (
                    <span className="ml-1 text-[10px] opacity-80">· {activeName}</span>
                  )}
                </button>
              )
            })}
          </div>
          <span className="text-[11px] text-ink-faint">
            点击卡片预览，三类独立组合
          </span>
        </div>

        <QueryLoadState query={fontsQuery} label="字体列表" compact showDetail>
          <div className="space-y-2">
            {/* 当前分类的系统默认卡片 */}
            <div
              data-font-card="system"
              className={`rounded-xl border p-3 flex flex-wrap items-center justify-between gap-3 transition-colors ${
                currentTabPreviewId === 'system'
                  ? 'border-accent bg-accent-soft/35 ring-1 ring-accent/30'
                  : currentTabActiveId === 'system'
                    ? 'border-accent/55 bg-accent-soft/20'
                    : 'border-line/45 bg-bg-soft/55 hover:border-accent/45'
              }`}
            >
              <button
                type="button"
                aria-pressed={currentTabPreviewId === 'system'}
                onClick={() => handleSelectPreview(roleTab, 'system')}
                className="min-w-0 flex-1 space-y-1 text-left focus-visible:outline-none"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-medium text-ink">{activeTabMeta.systemTitle}</span>
                  <span className="rounded-md bg-bg-card px-1.5 py-0.5 text-[11px] text-ink-muted ring-1 ring-line/45">
                    零下载
                  </span>
                  {currentTabActiveId === 'system' && (
                    <span className="rounded-md bg-status-success-soft border border-status-success-line px-1.5 py-0.5 text-[11px] font-medium text-status-success">
                      使用中
                    </span>
                  )}
                  {currentTabPreviewId === 'system' && currentTabActiveId !== 'system' && (
                    <span className="inline-flex items-center gap-1 rounded-md bg-accent text-[var(--c-accent-fg)] px-1.5 py-0.5 text-[11px] font-medium">
                      <Check className="h-3 w-3" aria-hidden="true" />
                      <span>预览中</span>
                    </span>
                  )}
                </div>
                <p
                  data-font-card-summary="system"
                  style={{
                    fontFamily: buildCardSpecimenFontFamily(roleTab, null),
                    fontWeight: 400,
                    WebkitTextStroke: '0px',
                  }}
                  className="text-[13px] leading-5 text-ink/85"
                >
                  {activeTabMeta.systemDesc}
                </p>
              </button>

              <div className="flex shrink-0 items-center gap-2">
                {currentTabActiveId !== 'system' && (
                  <button
                    type="button"
                    disabled={busyOrLocked}
                    onClick={() => { void handleActivate('system', roleTab) }}
                    className="ga-btn-sm-primary"
                  >
                    {busyId === `activate:system:${roleTab}` ? '启用中…' : '启用'}
                  </button>
                )}
              </div>
            </div>

            {rolePacks.map((pack) => {
              const isDownloadingThis = downloading?.pack_id === pack.id
              const isPreviewing = currentTabPreviewId === pack.id
              const isActiveInSlot = currentTabActiveId === pack.id || pack.active
              const specimenFamily = cardFamilies[pack.id] ?? null
              const cardFontFamily = buildCardSpecimenFontFamily(packRole(pack), specimenFamily)
              return (
                <div
                  key={pack.id}
                  data-font-card={pack.id}
                  className={`rounded-xl border p-3 flex flex-wrap items-center justify-between gap-3 transition-colors ${
                    isPreviewing
                      ? 'border-accent bg-accent-soft/35 ring-1 ring-accent/30'
                      : isActiveInSlot
                        ? 'border-accent/55 bg-accent-soft/20'
                        : 'border-line/45 bg-bg-soft/55 hover:border-accent/45'
                  }`}
                >
                  <button
                    type="button"
                    aria-pressed={isPreviewing}
                    onClick={() => handleSelectPreview(roleTab, pack.id)}
                    className="min-w-0 flex-1 space-y-1 text-left focus-visible:outline-none"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium text-ink">{pack.name}</span>
                      {pack.variable && (
                        <span className="rounded-md bg-accent-soft/80 border border-accent/35 px-1.5 py-0.5 text-[11px] font-medium text-accent">
                          无级字重 {pack.weight_range || '100 900'}
                        </span>
                      )}
                      {!pack.variable && pack.category && (
                        <span className="rounded-md bg-bg-card px-1.5 py-0.5 text-[11px] text-ink-muted ring-1 ring-line/45">
                          {pack.category}
                        </span>
                      )}
                      <span className="rounded-md bg-bg-card px-1.5 py-0.5 text-[11px] text-ink-muted ring-1 ring-line/45">
                        {pack.license}
                      </span>
                      <span className="text-[11px] font-mono tabular-nums text-ink-faint">
                        {pack.installed ? `已下载 ${formatMegabytes(pack.installed_bytes)}` : `约 ${formatMegabytes(pack.approx_bytes)}`}
                      </span>
                      {isActiveInSlot && (
                        <span className="rounded-md bg-status-success-soft border border-status-success-line px-1.5 py-0.5 text-[11px] font-medium text-status-success">
                          使用中
                        </span>
                      )}
                      {isPreviewing && !isActiveInSlot && (
                        <span className="inline-flex items-center gap-1 rounded-md bg-accent text-[var(--c-accent-fg)] px-1.5 py-0.5 text-[11px] font-medium">
                          <Check className="h-3 w-3" aria-hidden="true" />
                          <span>预览中</span>
                        </span>
                      )}
                    </div>
                    {pack.summary && (
                      <p
                        data-font-card-summary={pack.id}
                        data-card-specimen-loaded={specimenFamily ? 'true' : 'false'}
                        style={{
                          fontFamily: cardFontFamily,
                          fontWeight: 400,
                          WebkitTextStroke: '0px',
                        }}
                        className="text-[13px] leading-5 text-ink/85"
                      >
                        {pack.summary}
                      </p>
                    )}
                  </button>

                  <div className="flex shrink-0 items-center gap-2">
                    {!pack.installed ? (
                      <button
                        type="button"
                        disabled={anyDownloading || busyOrLocked}
                        onClick={() => { void handleDownload(pack.id) }}
                        className="ga-btn-sm-primary"
                      >
                        <Download className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>{isDownloadingThis ? '下载中…' : '下载并启用'}</span>
                      </button>
                    ) : (
                      <>
                        {!isActiveInSlot && (
                          <button
                            type="button"
                            disabled={anyDownloading || busyOrLocked}
                            onClick={() => { void handleActivate(pack.id, roleTab) }}
                            className="ga-btn-sm-primary"
                          >
                            {busyId === `activate:${pack.id}:${roleTab}` ? '启用中…' : '启用'}
                          </button>
                        )}
                        {pack.removable && (
                          <button
                            type="button"
                            disabled={anyDownloading || busyOrLocked}
                            onClick={() => { void handleDelete(pack) }}
                            title="删除已下载字体文件"
                            className="ga-btn-sm-danger"
                          >
                            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                            <span>{busyId === `delete:${pack.id}` ? '移除中…' : '移除'}</span>
                          </button>
                        )}
                      </>
                    )}
                  </div>
                </div>
              )
            })}
          </div>
        </QueryLoadState>
      </section>
    </div>
  )
}
