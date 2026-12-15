import { useEffect, useRef, useState, type ChangeEvent } from 'react'
import { createPortal } from 'react-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Download, Upload } from 'lucide-react'
import { RotateCcw } from '@/components/ActionIcons'
import { fontApi, type FontPackInfo, type FontRole, type FontSettings } from '@/api/client'
import { FontPackCard, formatMegabytes, packRole } from '@/components/FontPackCard'
import { FontPreviewCanvas } from '@/components/FontPreviewCanvas'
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
  BOLD_WEIGHT_DEFAULT,
  BOLD_WEIGHT_MAX,
  BOLD_WEIGHT_MIN,
  BOLD_WEIGHT_STEP,
  buildComposedFontStacks,
  clampBodyWeight,
  clampBoldWeight,
  clearCardSpecimenFaces,
  clearPreviewFontFaces,
  loadCardSpecimenPack,
  loadPreviewRolePack,
} from '@/utils/fontLoader'
import { errorMessageFromError } from '@/utils/sessionUi'

export interface FontAppearancePanelProps {
  headerActionsTarget?: HTMLElement | null
}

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

  const activeByRole: Record<FontRole, string> = {
    cjk: data?.active_cjk_pack ?? 'system',
    latin: data?.active_latin_pack ?? 'system',
    mono: data?.active_mono_pack ?? 'system',
  }
  const activeUiFont = data?.ui_font_pack ?? 'system'
  const hasAnyCustomPack =
    activeByRole.cjk !== 'system' || activeByRole.latin !== 'system' || activeByRole.mono !== 'system'
  const installedUiPacks = (data?.packs ?? []).filter((p) => p.installed && packRole(p) !== 'mono')
  const selectUiFontValue =
    activeUiFont === 'system' || activeUiFont === 'follow-chat' || installedUiPacks.some((p) => p.id === activeUiFont)
      ? activeUiFont
      : 'system'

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
  const [draftBoldWeight, setDraftBoldWeight] = useState<number>(BOLD_WEIGHT_DEFAULT)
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
      cjk: data.active_cjk_pack ?? 'system',
      latin: data.active_latin_pack ?? 'system',
      mono: data.active_mono_pack ?? 'system',
    }
    setPreviewByRole((prev) => ({
      cjk: userPickedRoleRef.current.cjk ? prev.cjk : nextActive.cjk,
      latin: userPickedRoleRef.current.latin ? prev.latin : nextActive.latin,
      mono: userPickedRoleRef.current.mono ? prev.mono : nextActive.mono,
    }))
    setDraftBodyWeight(clampBodyWeight(data.body_weight))
    setDraftBoldWeight(clampBoldWeight(data.bold_weight))
    void applyFontSettings(data)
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

  const previewInstalledByRole = (packId: string) =>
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
    const installed = previewInstalledByRole(packId)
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

  // Load specimen faces only for already-installed packs to avoid background remote slice fetches.
  useEffect(() => {
    if (!data) return
    let alive = true
    const installedForRole = data.packs.filter((p) => p.installed && packRole(p) === roleTab)
    for (const pack of installedForRole) {
      void loadCardSpecimenPack(pack.id)
        .then((familyToken) => {
          if (!alive || !familyToken) return
          setCardFamilies((prev) => (
            prev[pack.id] === familyToken ? prev : { ...prev, [pack.id]: familyToken }
          ))
        })
        .catch(() => { /* keep fallback specimen cleanly if manifest unavailable */ })
    }
    return () => { alive = false }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [Boolean(data), packInventoryKey, roleTab])

  const applyAndCache = async (next: FontSettings) => {
    qc.setQueryData(queryKeys.appearance.fonts, next)
    await applyFontSettings(next)
  }

  const runLockedAction = async (
    lockId: string | null,
    task: () => Promise<void>,
    errorPrefix: string,
  ) => {
    if (busyRef.current) return
    busyRef.current = true
    if (lockId !== null) setBusyId(lockId)
    try {
      await task()
    } catch (error) {
      toast.error(`${errorPrefix}：${errorMessageFromError(error)}`)
    } finally {
      busyRef.current = false
      setBusyId(null)
    }
  }

  const shortNameById = (id: string) =>
    id === 'system'
      ? '系统默认'
      : (data?.packs.find((p) => p.id === id)?.name ?? id)

  const handleSelectPreview = (role: FontRole, packId: string) => {
    userPickedRoleRef.current[role] = packId !== activeByRole[role]
    setPreviewByRole((prev) => ({ ...prev, [role]: packId }))
  }

  const handleResetAllPreview = () => {
    userPickedRoleRef.current = { cjk: false, latin: false, mono: false }
    setPreviewByRole({ ...activeByRole })
  }

  const handleDownload = (packId: string) =>
    runLockedAction(packId, async () => {
      const next = await fontApi.download(packId)
      const targetPack = next.packs.find((p) => p.id === packId)
      const r = targetPack ? packRole(targetPack) : roleTab
      userPickedRoleRef.current[r] = false
      setPreviewByRole((prev) => ({ ...prev, [r]: packId }))
      await applyAndCache(next)
    }, '字体下载启动失败')

  const handleDownloadAll = () =>
    runLockedAction('download-all', async () => {
      const next = await fontApi.downloadAll()
      await applyAndCache(next)
    }, '一键下载启动失败')

  const handleActivate = (packId: string, role?: FontRole) =>
    runLockedAction(`activate:${packId}${role ? `:${role}` : ''}`, async () => {
      const next = await fontApi.activate(packId, role)
      if (packId === 'system' && !role) {
        userPickedRoleRef.current = { cjk: false, latin: false, mono: false }
        setPreviewByRole({ cjk: 'system', latin: 'system', mono: 'system' })
      } else {
        const matched = data?.packs.find((p) => p.id === packId)
        const targetRole = role ?? (matched ? packRole(matched) : roleTab)
        userPickedRoleRef.current[targetRole] = false
        setPreviewByRole((prev) => ({ ...prev, [targetRole]: packId }))
      }
      await applyAndCache(next)
      toast.success(packId === 'system' ? '已切回系统默认字体策略' : '已切换字体方案')
    }, '切换字体失败')

  const handleDelete = (pack: FontPackInfo) =>
    runLockedAction(null, async () => {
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
    }, '移除字体失败')

  const scheduleWeightPersist = (nextBodyWeight: number, nextBoldWeight: number) => {
    applyLiveWeightVars({ bodyWeight: nextBodyWeight, boldWeight: nextBoldWeight })
    if (sliderSaveTimerRef.current !== null) {
      window.clearTimeout(sliderSaveTimerRef.current)
    }
    sliderSaveTimerRef.current = window.setTimeout(() => {
      sliderSaveTimerRef.current = null
      void fontApi
        .updatePreferences({ body_weight: nextBodyWeight, bold_weight: nextBoldWeight })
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
    const next = clampBoldWeight(value)
    setDraftBoldWeight(next)
    scheduleWeightPersist(draftBodyWeight, next)
  }

  const handleUiFontChange = (nextUiPack: string) => {
    if (nextUiPack === activeUiFont) return
    return runLockedAction(`ui-font:${nextUiPack}`, async () => {
      const next = await fontApi.updatePreferences({ ui_font_pack: nextUiPack })
      await applyAndCache(next)
      toast.success(
        nextUiPack === 'system'
          ? 'UI 界面已恢复系统默认字体'
          : nextUiPack === 'follow-chat'
            ? 'UI 界面字体已设为跟随会话区'
            : `UI 界面字体已切换为 ${shortNameById(nextUiPack)}`,
      )
    }, '切换 UI 界面字体失败')
  }

  const handleImportChange = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0]
    event.target.value = ''
    if (!file) return
    return runLockedAction(null, async () => {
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
      } finally {
        setImporting(false)
      }
    }, '导入字体失败')
  }

  const composedPreview = buildComposedFontStacks({
    latinFamily: previewFamilies.latin,
    cjkFamily: previewFamilies.cjk,
    monoFamily: previewFamilies.mono,
  })
  const currentTabPreviewId = previewByRole[roleTab]
  const currentTabActiveId = activeByRole[roleTab]
  const activeTabMeta = ROLE_TABS.find((t) => t.role === roleTab)!
  const rolePacks = (data?.packs ?? []).filter((p) => packRole(p) === roleTab)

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
      def: BOLD_WEIGHT_DEFAULT,
      resetTitle: `恢复默认加粗字重 (${BOLD_WEIGHT_DEFAULT})`,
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
      <FontPreviewCanvas
        roleTab={roleTab}
        previewByRole={previewByRole}
        activeByRole={activeByRole}
        previewInstalled={previewInstalledByRole(currentTabPreviewId)}
        previewLoadingRole={previewLoadingRole}
        previewError={previewError}
        draftBodyWeight={draftBodyWeight}
        draftBoldWeight={draftBoldWeight}
        composedPreview={composedPreview}
        anyDownloading={anyDownloading}
        busyOrLocked={busyOrLocked}
        shortNameById={shortNameById}
        onResetAll={handleResetAllPreview}
        onActivate={(packId, role) => { void handleActivate(packId, role) }}
        onDownload={(packId) => { void handleDownload(packId) }}
      />

      {/* 2. 字重比例调节 */}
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
            点击卡片在顶部预览，三类独立组合
          </span>
        </div>

        <QueryLoadState query={fontsQuery} label="字体列表" compact showDetail>
          <div className="space-y-2">
            <FontPackCard
              kind="system"
              roleTab={roleTab}
              title={activeTabMeta.systemTitle}
              summary={activeTabMeta.systemDesc}
              isPreviewing={currentTabPreviewId === 'system'}
              isActiveInSlot={currentTabActiveId === 'system'}
              anyDownloading={anyDownloading}
              busyOrLocked={busyOrLocked}
              busyId={busyId}
              onSelectPreview={() => handleSelectPreview(roleTab, 'system')}
              onActivate={() => { void handleActivate('system', roleTab) }}
            />

            {rolePacks.map((pack) => (
              <FontPackCard
                key={pack.id}
                kind="pack"
                pack={pack}
                roleTab={roleTab}
                specimenFamily={pack.installed ? (cardFamilies[pack.id] ?? null) : null}
                isPreviewing={currentTabPreviewId === pack.id}
                isActiveInSlot={currentTabActiveId === pack.id || pack.active}
                isDownloading={downloading?.pack_id === pack.id}
                anyDownloading={anyDownloading}
                busyOrLocked={busyOrLocked}
                busyId={busyId}
                onSelectPreview={() => handleSelectPreview(roleTab, pack.id)}
                onActivate={() => { void handleActivate(pack.id, roleTab) }}
                onDownload={() => { void handleDownload(pack.id) }}
                onDelete={() => { void handleDelete(pack) }}
              />
            ))}
          </div>
        </QueryLoadState>
      </section>
    </div>
  )
}
