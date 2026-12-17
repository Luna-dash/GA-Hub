import { memo, useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react'
import clsx from 'clsx'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Check, HelpCircle, Minimize2, Settings2, Snowflake, X } from 'lucide-react'
import { antiApi, type AntiMode, type AntiPermissionMode } from '@/api/client'
import type { AntiContextWindowState } from '@/pages/AntiTaskProgress'
import { Z_LAYERS } from '@/config/zLayers'
import { useOverlayRegistration } from '@/hooks/useOverlayRegistration'
import { hasHigherLayerOverlay } from '@/utils/overlayStack'
import { extractErrorMessage } from '@/utils/errors'
import { queryKeys } from '@/queries/queryKeys'
import { toast } from '@/stores/toastStore'
import {
  DEFAULT_COMPACT_COLD_MINUTES,
  DEFAULT_COMPACT_IDLE_MINUTES,
  DEFAULT_COMPACT_WINDOW_K,
  EXECUTION_POLICIES,
  formatKTokens,
  grantLabels,
  parsePositiveIntInput,
  parsePositiveTokensOrNull,
  sessionsKey,
  type ExecutionPolicyOption,
  type Session,
  type SessionPreferencePatch,
} from '@/utils/agyChatModel'
import { PolicyModeIcon } from '@/components/agy/AgyStatusWidgets'

export interface CompactFamilyOption {
  key: string
  name: string
}

export interface CompactSettingsPayload {
  compact_idle_minutes: number
  compact_cold_minutes: number
  compact_idle_model: string
  compact_idle_min_tokens: string
}

export interface AgyComposerAccessoryProps {
  sid: string
  contextWindow: AntiContextWindowState | null
  sessionLastActivityMs: number | null
  configuredIdleCompactFamily: CompactFamilyOption | null
  compactIdleMinutes: number
  compactColdMinutes: number
  compactIdleMinTokens: string
  compactIdleAuto: boolean
  hasConversation?: boolean | null
  lastRunIsCompact: boolean
  hasActiveOrPending: boolean
  hasCurrentRun: boolean
  hasLiveSubagents: boolean
  pendingApprovalsCount: number
  queueLength: number
  isCompactingNow: boolean
  legalCompactFamilies: CompactFamilyOption[]
  activePolicy: ExecutionPolicyOption
  grants: string[]
  compactContextPending: boolean
  onCompactContext: () => void
  setMode: Dispatch<SetStateAction<AntiMode>>
  setPermissionMode: Dispatch<SetStateAction<AntiPermissionMode>>
  persistSessionPreferences: (patch: SessionPreferencePatch) => void
}

export const AgyComposerAccessory = memo(function AgyComposerAccessory({
  sid,
  contextWindow,
  sessionLastActivityMs,
  configuredIdleCompactFamily,
  compactIdleMinutes,
  compactColdMinutes,
  compactIdleMinTokens,
  compactIdleAuto,
  hasConversation,
  lastRunIsCompact,
  hasActiveOrPending,
  hasCurrentRun,
  hasLiveSubagents,
  pendingApprovalsCount,
  queueLength,
  isCompactingNow,
  legalCompactFamilies,
  activePolicy,
  grants,
  compactContextPending,
  onCompactContext,
  setMode,
  setPermissionMode,
  persistSessionPreferences,
}: AgyComposerAccessoryProps) {
  const cache = useQueryClient()
  const [policyOpen, setPolicyOpen] = useState(false)
  const [contextOpen, setContextOpen] = useState(false)
  const [compactSettingsOpen, setCompactSettingsOpen] = useState(false)
  const [compactCacheMinutesInput, setCompactCacheMinutesInput] = useState(String(DEFAULT_COMPACT_IDLE_MINUTES))
  const [compactColdMinutesInput, setCompactColdMinutesInput] = useState(String(DEFAULT_COMPACT_COLD_MINUTES))
  const [compactModelInput, setCompactModelInput] = useState('')
  const [compactColdWindowInput, setCompactColdWindowInput] = useState(String(DEFAULT_COMPACT_WINDOW_K))
  const [idleNowMs, setIdleNowMs] = useState(() => Date.now())

  const policyAnchorRef = useRef<HTMLDivElement>(null)
  const policyTriggerRef = useRef<HTMLButtonElement>(null)
  const policyMenuRef = useRef<HTMLDivElement>(null)
  const contextAnchorRef = useRef<HTMLDivElement>(null)
  const contextTriggerRef = useRef<HTMLButtonElement>(null)
  const contextMenuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    setPolicyOpen(false)
    setContextOpen(false)
    setCompactSettingsOpen(false)
  }, [sid])

  useEffect(() => {
    if (!contextOpen) setCompactSettingsOpen(false)
  }, [contextOpen])

  const hasContextWindow = contextWindow !== null
  useEffect(() => {
    if (!hasContextWindow || sessionLastActivityMs === null) return
    setIdleNowMs(Date.now())
    const timer = window.setInterval(() => setIdleNowMs(Date.now()), 30_000)
    const onVis = () => {
      if (document.visibilityState !== 'hidden') setIdleNowMs(Date.now())
    }
    document.addEventListener('visibilitychange', onVis)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [hasContextWindow, sessionLastActivityMs])

  useOverlayRegistration({
    active: policyOpen,
    zIndex: Z_LAYERS.contextMenu,
    getPanel: () => policyMenuRef.current,
    onEscape: () => {
      setPolicyOpen(false)
      policyTriggerRef.current?.focus()
    },
    trapFocus: false,
  })

  useOverlayRegistration({
    active: contextOpen,
    zIndex: Z_LAYERS.contextMenu,
    getPanel: () => contextMenuRef.current,
    onEscape: () => {
      setContextOpen(false)
      contextTriggerRef.current?.focus()
    },
    trapFocus: false,
  })

  useEffect(() => {
    if (!policyOpen && !contextOpen) return
    const onPointerDown = (event: PointerEvent) => {
      if (hasHigherLayerOverlay(Z_LAYERS.contextMenu)) return
      const target = event.target as Node
      if (policyOpen && !policyAnchorRef.current?.contains(target)) setPolicyOpen(false)
      if (contextOpen && !contextAnchorRef.current?.contains(target)) setContextOpen(false)
    }
    document.addEventListener('pointerdown', onPointerDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
    }
  }, [policyOpen, contextOpen])

  const toggleColdAutoCompact = useMutation({
    mutationFn: (enabled: boolean) => antiApi.saveAcpConfig({ compact_idle_auto: enabled }),
    onSuccess: (saved) => {
      cache.setQueryData(queryKeys.anti.acpConfig, saved)
      toast.success(saved.compact_idle_auto ? '已开启冷启动自动压缩' : '已关闭冷启动自动压缩')
    },
    onError: (error) => {
      toast.error(extractErrorMessage(error, '切换冷启动自动压缩失败'))
    },
  })

  const saveCompactSettings = useMutation({
    mutationFn: (payload: CompactSettingsPayload) => antiApi.saveAcpConfig(payload),
    onSuccess: (saved) => {
      cache.setQueryData(queryKeys.anti.acpConfig, saved)
      setCompactSettingsOpen(false)
      toast.success('已保存压缩设置')
    },
    onError: (error) => {
      toast.error(extractErrorMessage(error, '保存压缩设置失败'))
    },
  })

  const clearGrants = useMutation({
    mutationFn: (kind?: string) => antiApi.clearSessionGrants(sid, kind),
    onSuccess: (updated, kind) => {
      cache.setQueryData<Session[]>(sessionsKey, old => old?.map(row => row.id === updated.id ? { ...row, ...updated } : row))
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
      toast.success(kind ? `已收回本会话「${grantLabels[kind] ?? kind}」授权` : '已收回本会话全部常驻授权')
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '收回授权失败'))
      clearGrants.reset()
    },
  })

  const allowlistQuery = useQuery({
    queryKey: ['anti-permission-allowlist'],
    enabled: policyOpen,
    queryFn: ({ signal }) => antiApi.permissionAllowlist(signal),
    staleTime: 10_000,
    retry: false,
  })
  const allowlistRules = allowlistQuery.data?.rules ?? []
  const allowlistLoading = allowlistQuery.isLoading

  const removeAllowRule = useMutation({
    mutationFn: (rule?: string) => antiApi.removePermissionAllowlist(rule),
    onSuccess: (updated, rule) => {
      cache.setQueryData(['anti-permission-allowlist'], updated)
      toast.success(rule ? `已移除永久白名单：${rule}` : '已清空永久白名单')
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '更新永久白名单失败，请稍后重试'))
      removeAllowRule.reset()
    },
  })

  const saveCompactSettingsPending = saveCompactSettings.isPending
  const toggleColdAutoCompactPending = toggleColdAutoCompact.isPending
  const clearGrantsPending = clearGrants.isPending
  const removeAllowRulePending = removeAllowRule.isPending
  const onSaveCompactSettings = saveCompactSettings.mutate
  const onToggleColdAutoCompact = toggleColdAutoCompact.mutate
  const onClearGrants = clearGrants.mutate
  const onRemoveAllowRule = removeAllowRule.mutate

  return (
    <div className="mb-0.5 flex shrink-0 items-center gap-1.5">
      {contextWindow !== null && (() => {
        const ratio = contextWindow.size > 0 ? Math.min(1, contextWindow.used / contextWindow.size) : 0
        const pct = Math.min(100, Math.round(ratio * 100))
        const isDanger = pct >= 90
        const isWarn = pct >= 75
        const radius = 10
        const circumference = 2 * Math.PI * radius
        const strokeOffset = circumference * (1 - ratio)
        const idleMinutes = sessionLastActivityMs !== null
          ? Math.max(0, (idleNowMs - sessionLastActivityMs) / 60_000)
          : 0
        const willUseUncachedModel = Boolean(
          configuredIdleCompactFamily && sessionLastActivityMs !== null && idleMinutes >= compactIdleMinutes,
        )
        const coldWindowThresholdTokens =
          parsePositiveTokensOrNull(compactIdleMinTokens) ?? DEFAULT_COMPACT_WINDOW_K * 1000
        const willColdAutoCompact = Boolean(
          compactIdleAuto
          && hasConversation !== false
          && contextWindow.used >= coldWindowThresholdTokens
          && sessionLastActivityMs !== null
          && idleMinutes >= compactColdMinutes
          && !lastRunIsCompact
          && !hasActiveOrPending
          && !hasLiveSubagents
          && pendingApprovalsCount === 0
          && queueLength === 0,
        )
        const contextCacheState: 'warm' | 'uncached' | 'cold-auto' = willColdAutoCompact
          ? 'cold-auto'
          : willUseUncachedModel
            ? 'uncached'
            : 'warm'
        const contextBaseSummary = `上下文 ${pct}% · ${formatKTokens(contextWindow.used)} / ${formatKTokens(contextWindow.size)}`
        const contextSummary = isCompactingNow
          ? `${contextBaseSummary} · 正在压缩上下文…`
          : contextCacheState === 'cold-auto'
            ? `${contextBaseSummary} · 冷启动自动压缩已就绪${willUseUncachedModel && configuredIdleCompactFamily ? `（${configuredIdleCompactFamily.name}）` : ''}`
            : contextCacheState === 'uncached' && configuredIdleCompactFamily
              ? `${contextBaseSummary} · 已超缓存超时（压缩用 ${configuredIdleCompactFamily.name}）`
              : contextBaseSummary
        const contextAriaLabel = isCompactingNow
          ? `上下文占用 ${pct}%，正在压缩上下文`
          : contextCacheState === 'cold-auto'
            ? `上下文占用 ${pct}%，冷启动自动压缩已就绪`
            : contextCacheState === 'uncached' && configuredIdleCompactFamily
              ? `上下文占用 ${pct}%，已超缓存超时（压缩将用 ${configuredIdleCompactFamily.name}）`
              : `上下文占用 ${pct}%`
        const maxColdWindowK = Math.max(1, Math.floor(contextWindow.size / 1000))
        return (
          <div ref={contextAnchorRef} className="group/ctx relative shrink-0">
            <button
              ref={contextTriggerRef}
              type="button"
              data-anti-context-bar={isDanger ? 'danger' : isWarn ? 'warning' : 'normal'}
              data-anti-context-cache-state={contextCacheState}
              data-anti-context-compacting={isCompactingNow ? 'true' : undefined}
              aria-label={contextAriaLabel}
              aria-haspopup="dialog"
              aria-expanded={contextOpen}
              onClick={() => {
                setPolicyOpen(false)
                setContextOpen(v => !v)
              }}
              className={clsx(
                'ga-btn relative inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-xl transition-colors',
                isCompactingNow
                  ? 'border-accent/60 bg-accent-soft/35 text-accent'
                  : isDanger
                    ? 'border-status-danger-line/80 text-status-danger'
                    : isWarn
                      ? 'border-status-warning-line/80 text-status-warning'
                      : contextCacheState === 'cold-auto'
                        ? 'border-status-info-line bg-status-info-soft/75 text-status-info'
                        : contextCacheState === 'uncached'
                          ? 'border-status-info-line/75 bg-status-info-soft/35 text-status-info'
                          : 'text-ink-muted hover:text-ink',
              )}
            >
              <svg viewBox="0 0 28 28" className={clsx('h-6 w-6 shrink-0', isCompactingNow && 'animate-pulse')} aria-hidden="true">
                <circle
                  cx="14"
                  cy="14"
                  r={radius}
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.75"
                  className="text-line/65"
                />
                <circle
                  cx="14"
                  cy="14"
                  r={radius}
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.75"
                  strokeLinecap="round"
                  strokeDasharray={circumference}
                  strokeDashoffset={strokeOffset}
                  transform="rotate(-90 14 14)"
                  className={clsx(
                    'transition-all duration-300',
                    isCompactingNow
                      ? 'text-accent'
                      : isDanger
                        ? 'text-status-danger'
                        : isWarn
                          ? 'text-status-warning'
                          : contextCacheState !== 'warm'
                            ? 'text-status-info'
                            : 'text-accent',
                  )}
                />
              </svg>
              {isCompactingNow ? (
                <span
                  aria-hidden="true"
                  data-anti-context-cache-badge="compacting"
                  className="absolute -top-1 -right-1 inline-flex h-4 w-4 items-center justify-center rounded-full bg-accent text-white shadow-xs"
                >
                  <Minimize2 size={9} className="animate-pulse" />
                </span>
              ) : contextCacheState === 'cold-auto' ? (
                <span
                  aria-hidden="true"
                  data-anti-context-cache-badge="cold-auto"
                  className="absolute -top-1 -right-1 inline-flex h-4 w-4 items-center justify-center rounded-full bg-status-info text-white shadow-xs"
                >
                  <Snowflake size={10} />
                </span>
              ) : contextCacheState === 'uncached' ? (
                <span
                  aria-hidden="true"
                  data-anti-context-cache-badge="uncached"
                  className="absolute -top-1 -right-1 inline-flex h-4 w-4 items-center justify-center rounded-full border border-status-info-line bg-bg-card text-status-info shadow-xs"
                >
                  <Minimize2 size={9} />
                </span>
              ) : isWarn ? (
                <span
                  aria-hidden="true"
                  className={clsx(
                    'absolute top-1 right-1 h-1.5 w-1.5 rounded-full',
                    isDanger ? 'bg-status-danger' : 'bg-status-warning',
                  )}
                />
              ) : null}
            </button>
            {!contextOpen && (
              <div
                role="tooltip"
                style={{ zIndex: Z_LAYERS.contextMenu }}
                className="pointer-events-none invisible absolute right-0 bottom-full mb-2 whitespace-nowrap rounded-lg border border-line bg-bg-card px-2.5 py-1 text-[11px] font-medium text-ink opacity-0 shadow-md transition-opacity group-hover/ctx:visible group-hover/ctx:opacity-100 group-focus-within/ctx:visible group-focus-within/ctx:opacity-100"
              >
                {contextSummary}
              </div>
            )}
            {contextOpen && (() => {
              const cacheMinutesVal = parsePositiveIntInput(compactCacheMinutesInput)
              const coldMinutesVal = parsePositiveIntInput(compactColdMinutesInput)
              const coldWindowKVal = parsePositiveIntInput(compactColdWindowInput)
              const cacheMinutesInvalid = cacheMinutesVal === null || cacheMinutesVal > 1440
              const coldMinutesInvalid = coldMinutesVal === null || coldMinutesVal > 1440
              const coldWindowInvalid = coldWindowKVal === null || coldWindowKVal > maxColdWindowK
              const timeoutDiffTooltip = '缓存超时：手动点「压缩上下文」超此时长切换无缓压缩模型；冷启动超时：提问前静默超此时长且达冷启动窗口时自动先压缩'
              const coldWindowTooltip = `提问触发冷启动自动压缩的最小上下文占用（上限 ${maxColdWindowK}K）`

              return (
                <div
                  ref={contextMenuRef}
                  role="dialog"
                  aria-label="上下文占用详情"
                  style={{ zIndex: Z_LAYERS.contextMenu }}
                  className="ga-paper-popover absolute right-0 bottom-full mb-2 w-64 max-w-[calc(100vw-1.5rem)] rounded-xl p-3 text-xs text-ink"
                >
                  {compactSettingsOpen ? (
                    <form
                      data-anti-compact-settings-panel
                      className="space-y-2"
                      onSubmit={(e) => {
                        e.preventDefault()
                        if (cacheMinutesInvalid) {
                          toast.error('缓存超时须为 1–1440 的正整数（分）')
                          return
                        }
                        if (coldMinutesInvalid) {
                          toast.error('冷启动超时须为 1–1440 的正整数（分）')
                          return
                        }
                        if (coldWindowInvalid) {
                          toast.error(`冷启动窗口须为 1–${maxColdWindowK} 的正整数（K）`)
                          return
                        }
                        if (compactModelInput && !legalCompactFamilies.some(item => item.key === compactModelInput)) {
                          toast.error('请从合法模型列表中选择无缓压缩模型')
                          return
                        }
                        onSaveCompactSettings({
                          compact_idle_model: compactModelInput,
                          compact_idle_minutes: cacheMinutesVal,
                          compact_cold_minutes: coldMinutesVal,
                          compact_idle_min_tokens: `${coldWindowKVal}K`,
                        })
                      }}
                    >
                      <div className="flex items-center justify-between gap-2 pb-0.5">
                        <span className="font-semibold">压缩设置</span>
                        <button
                          type="button"
                          data-anti-compact-settings-btn
                          aria-label="返回上下文占用"
                          aria-expanded={true}
                          title="返回"
                          onClick={() => setCompactSettingsOpen(false)}
                          className="inline-flex h-6 w-6 items-center justify-center rounded-md border border-accent/40 bg-accent/10 text-accent transition-colors"
                        >
                          <Settings2 size={13} aria-hidden="true" />
                        </button>
                      </div>
                      <div className="space-y-1">
                        <label htmlFor="anti-compact-idle-model" className="block text-[11px] text-ink-muted">
                          无缓压缩模型
                        </label>
                        <select
                          id="anti-compact-idle-model"
                          aria-label="无缓压缩模型"
                          value={compactModelInput}
                          onChange={(e) => setCompactModelInput(e.target.value)}
                          disabled={saveCompactSettingsPending}
                          className="ga-input h-7 w-full px-2 py-0 text-[11px]"
                        >
                          <option value="">沿用当前模型</option>
                          {legalCompactFamilies.map(item => (
                            <option key={item.key} value={item.key}>
                              {item.name}
                            </option>
                          ))}
                        </select>
                      </div>
                      <div className="flex items-center justify-between gap-2">
                        <label htmlFor="anti-compact-cache-minutes" className="inline-flex items-center gap-1 text-[11px] text-ink-muted shrink-0">
                          <span>缓存超时</span>
                          <span title={timeoutDiffTooltip} aria-label="缓存超时与冷启动超时说明" className="inline-flex text-ink-faint hover:text-ink cursor-help">
                            <HelpCircle size={12} aria-hidden="true" />
                          </span>
                        </label>
                        <div className="flex items-center gap-1">
                          <input
                            id="anti-compact-cache-minutes"
                            type="text"
                            inputMode="numeric"
                            aria-label="缓存超时"
                            aria-invalid={cacheMinutesInvalid || undefined}
                            value={compactCacheMinutesInput}
                            onChange={(e) => setCompactCacheMinutesInput(e.target.value)}
                            disabled={saveCompactSettingsPending}
                            className={clsx(
                              'ga-input h-7 w-16 px-2 py-0 text-right font-mono text-[11px] tabular-nums',
                              cacheMinutesInvalid && 'border-status-danger text-status-danger focus:border-status-danger',
                            )}
                          />
                          <span className="w-4 text-[11px] text-ink-faint">分</span>
                        </div>
                      </div>
                      <div className="flex items-center justify-between gap-2">
                        <label htmlFor="anti-compact-cold-minutes" className="inline-flex items-center gap-1 text-[11px] text-ink-muted shrink-0">
                          <span>冷启动超时</span>
                          <span title={timeoutDiffTooltip} aria-label="缓存超时与冷启动超时说明" className="inline-flex text-ink-faint hover:text-ink cursor-help">
                            <HelpCircle size={12} aria-hidden="true" />
                          </span>
                        </label>
                        <div className="flex items-center gap-1">
                          <input
                            id="anti-compact-cold-minutes"
                            type="text"
                            inputMode="numeric"
                            aria-label="冷启动超时"
                            aria-invalid={coldMinutesInvalid || undefined}
                            value={compactColdMinutesInput}
                            onChange={(e) => setCompactColdMinutesInput(e.target.value)}
                            disabled={saveCompactSettingsPending}
                            className={clsx(
                              'ga-input h-7 w-16 px-2 py-0 text-right font-mono text-[11px] tabular-nums',
                              coldMinutesInvalid && 'border-status-danger text-status-danger focus:border-status-danger',
                            )}
                          />
                          <span className="w-4 text-[11px] text-ink-faint">分</span>
                        </div>
                      </div>
                      <div className="flex items-center justify-between gap-2">
                        <label htmlFor="anti-compact-cold-window" className="inline-flex items-center gap-1 text-[11px] text-ink-muted shrink-0">
                          <span>冷启动窗口</span>
                          <span title={coldWindowTooltip} aria-label="冷启动窗口说明" className="inline-flex text-ink-faint hover:text-ink cursor-help">
                            <HelpCircle size={12} aria-hidden="true" />
                          </span>
                        </label>
                        <div className="flex items-center gap-1">
                          <input
                            id="anti-compact-cold-window"
                            type="text"
                            inputMode="numeric"
                            aria-label="冷启动窗口"
                            aria-invalid={coldWindowInvalid || undefined}
                            value={compactColdWindowInput}
                            onChange={(e) => setCompactColdWindowInput(e.target.value)}
                            disabled={saveCompactSettingsPending}
                            className={clsx(
                              'ga-input h-7 w-16 px-2 py-0 text-right font-mono text-[11px] tabular-nums',
                              coldWindowInvalid && 'border-status-danger text-status-danger focus:border-status-danger',
                            )}
                          />
                          <span className="w-4 text-[11px] text-ink-faint">K</span>
                        </div>
                      </div>
                      <div className="flex items-center justify-end gap-1.5 pt-1">
                        <button
                          type="button"
                          disabled={saveCompactSettingsPending}
                          onClick={() => setCompactSettingsOpen(false)}
                          className="ga-btn h-7 px-2 text-[11px]"
                        >
                          取消
                        </button>
                        <button
                          type="submit"
                          disabled={saveCompactSettingsPending}
                          className="ga-btn-primary h-7 px-2.5 text-[11px]"
                        >
                          {saveCompactSettingsPending ? '保存中…' : '保存'}
                        </button>
                      </div>
                    </form>
                  ) : (
                    <>
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-1.5">
                          <span className="font-semibold">上下文占用</span>
                          <span
                            className={clsx(
                              'rounded-full px-1.5 py-0.5 text-[11px] font-semibold tabular-nums',
                              isDanger
                                ? 'bg-status-danger-soft text-status-danger'
                                : isWarn
                                  ? 'bg-status-warning-soft text-status-warning'
                                  : 'bg-bg-soft text-ink-muted',
                            )}
                          >
                            {pct}%
                          </span>
                        </div>
                        <div className="flex shrink-0 items-center gap-1">
                          <button
                            type="button"
                            data-anti-cold-auto-compact-toggle
                            aria-label="冷启动自动压缩"
                            aria-pressed={compactIdleAuto}
                            disabled={toggleColdAutoCompactPending}
                            title={
                              willColdAutoCompact
                                ? '冷启动自动压缩：已开启（当前已满足条件，下次提问将自动预压缩）'
                                : `冷启动自动压缩：${compactIdleAuto ? '已开启' : '已关闭'}`
                            }
                            onClick={() => onToggleColdAutoCompact(!compactIdleAuto)}
                            className={clsx(
                              'inline-flex h-6 items-center justify-center gap-1 rounded-full border px-2 transition-colors disabled:opacity-50',
                              willColdAutoCompact
                                ? 'border-status-info-line bg-status-info-soft text-status-info'
                                : compactIdleAuto
                                  ? 'border-accent/45 bg-accent/15 text-accent'
                                  : 'border-line/70 bg-bg-soft/75 text-ink-muted hover:text-ink',
                            )}
                          >
                            <Snowflake size={12} aria-hidden="true" />
                            {willColdAutoCompact && <span className="text-[10px] font-medium leading-none">已就绪</span>}
                          </button>
                          <button
                            type="button"
                            data-anti-compact-settings-btn
                            aria-label="压缩设置"
                            aria-expanded={false}
                            title="压缩设置"
                            onClick={() => {
                              setCompactModelInput(configuredIdleCompactFamily?.key ?? '')
                              setCompactCacheMinutesInput(String(compactIdleMinutes))
                              setCompactColdMinutesInput(String(compactColdMinutes))
                              const initialK = Math.max(
                                1,
                                Math.round(
                                  (parsePositiveTokensOrNull(compactIdleMinTokens) ?? DEFAULT_COMPACT_WINDOW_K * 1000) / 1000,
                                ),
                              )
                              setCompactColdWindowInput(String(initialK))
                              setCompactSettingsOpen(true)
                            }}
                            className={clsx(
                              'inline-flex h-6 w-6 items-center justify-center rounded-md border transition-colors',
                              configuredIdleCompactFamily
                                ? 'border-accent/40 bg-accent/10 text-accent'
                                : 'border-transparent text-ink-muted hover:bg-bg-soft hover:text-ink',
                            )}
                          >
                            <Settings2 size={13} aria-hidden="true" />
                          </button>
                        </div>
                      </div>
                      <div aria-hidden="true" className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-bg-soft">
                        <div
                          className={clsx(
                            'h-full rounded-full transition-all duration-300',
                            isDanger ? 'bg-status-danger' : isWarn ? 'bg-status-warning' : 'bg-accent/80',
                          )}
                          style={{ width: `${pct}%` }}
                        />
                      </div>
                      <p className="mt-1.5 text-[11px] text-ink-muted tabular-nums">
                        {formatKTokens(contextWindow.used)} / {formatKTokens(contextWindow.size)}
                      </p>
                      <button
                        type="button"
                        data-anti-context-compact-btn
                        disabled={hasCurrentRun || compactContextPending}
                        onClick={() => {
                          setContextOpen(false)
                          onCompactContext()
                        }}
                        className={clsx(
                          'mt-2.5 w-full rounded-lg px-2.5 py-1.5 text-[11px] font-medium transition-colors disabled:opacity-45',
                          isDanger
                            ? 'bg-status-danger-soft text-status-danger hover:bg-status-danger-soft/80'
                            : isWarn
                              ? 'bg-status-warning-soft text-status-warning hover:bg-status-warning-soft/80'
                              : willUseUncachedModel
                                ? 'bg-status-info-soft text-status-info hover:bg-status-info-soft/80'
                                : 'bg-bg-soft text-ink hover:bg-line/40',
                        )}
                      >
                        {compactContextPending
                          ? '压缩中…'
                          : willUseUncachedModel && configuredIdleCompactFamily
                            ? `压缩上下文 · ${configuredIdleCompactFamily.name}`
                            : '压缩上下文'}
                      </button>
                    </>
                  )}
                </div>
              )
            })()}
          </div>
        )
      })()}
      <div ref={policyAnchorRef} className="relative shrink-0">
        <button
          ref={policyTriggerRef}
          type="button"
          disabled={hasActiveOrPending}
          data-anti-policy={activePolicy.id}
          aria-label="执行与审批模式"
          aria-haspopup="dialog"
          aria-expanded={policyOpen}
          title={`${activePolicy.label}：${activePolicy.description}${grants.length > 0 ? `（含 ${grants.length} 项常驻授权）` : ''}`}
          onClick={() => {
            setContextOpen(false)
            setPolicyOpen(v => !v)
          }}
          className="ga-btn relative inline-flex h-10 shrink-0 items-center justify-center gap-1.5 rounded-xl px-2.5 text-xs font-medium text-ink"
        >
          <PolicyModeIcon policyId={activePolicy.id} size={15} />
          <span>{activePolicy.shortLabel}</span>
          {grants.length > 0 && (
            <span
              data-anti-grants-badge
              className="absolute -top-1 -right-1 inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-accent px-1 text-[10px] font-semibold leading-none text-white tabular-nums shadow-xs"
            >
              {grants.length}
            </span>
          )}
        </button>
        {policyOpen && (
          <div
            ref={policyMenuRef}
            role="dialog"
            aria-label="执行与审批模式面板"
            style={{ zIndex: Z_LAYERS.contextMenu }}
            className="ga-paper-popover absolute right-0 bottom-full mb-2 w-80 max-w-[calc(100vw-1.5rem)] rounded-xl p-1.5"
          >
            {activePolicy.mode === 'plan' && (
              <div
                data-anti-plan-notice
                className="mb-1.5 flex items-center gap-2 rounded-lg border border-line/70 bg-bg-soft/80 px-2.5 py-1.5 text-[11px] text-ink-muted"
              >
                <PolicyModeIcon policyId="plan" size={14} />
                <span className="leading-snug">
                  当前为 <strong className="font-semibold text-ink">Plan</strong> 只读模式，选择下方模式切回执行
                </span>
              </div>
            )}
            <div role="listbox" aria-label="执行与审批模式选项">
              {EXECUTION_POLICIES.map(option => {
                const selected = option.id === activePolicy.id
                return (
                  <button
                    key={option.id}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    onClick={() => {
                      setMode(option.mode)
                      setPermissionMode(option.permissionMode)
                      persistSessionPreferences({
                        mode: option.mode,
                        permission_mode: option.permissionMode,
                      })
                      setPolicyOpen(false)
                    }}
                    className={`flex w-full items-start gap-2.5 rounded-lg px-2.5 py-2 text-left transition-colors ${selected
                      ? 'bg-accent-soft/75 text-ink ring-1 ring-accent/30'
                      : 'hover:bg-bg-card/85 text-ink'
                      }`}
                  >
                    <span className="mt-0.5 shrink-0">
                      <PolicyModeIcon policyId={option.id} size={14} />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block text-xs font-semibold leading-tight">{option.label}</span>
                      <span className="mt-0.5 block text-[11px] leading-snug text-ink-muted">{option.description}</span>
                    </span>
                    {selected && <Check size={14} className="mt-0.5 shrink-0 text-accent" aria-hidden="true" />}
                  </button>
                )
              })}
            </div>
            {grants.length > 0 && (
              <div
                data-anti-session-grants
                className="mt-1.5 border-t border-line/60 px-2 pt-2 pb-1 text-[11px] text-ink-muted"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium text-ink-muted">已常驻授权 ({grants.length})</span>
                  <button
                    type="button"
                    disabled={clearGrantsPending}
                    onClick={() => onClearGrants(undefined)}
                    className="ga-btn-link px-1 py-0 text-[11px] text-status-danger disabled:opacity-45"
                  >
                    全部收回
                  </button>
                </div>
                <div className="mt-1.5 flex flex-wrap items-center gap-1">
                  {grants.map(kind => (
                    <span
                      key={kind}
                      className="inline-flex items-center gap-1 rounded-md border border-line/70 bg-bg-soft px-1.5 py-0.5 text-[11px] text-ink"
                    >
                      <span>{grantLabels[kind] ?? kind}</span>
                      <button
                        type="button"
                        disabled={clearGrantsPending}
                        aria-label={`收回 ${grantLabels[kind] ?? kind} 授权`}
                        title="收回此项授权"
                        onClick={() => onClearGrants(kind)}
                        className="inline-flex h-4 w-4 items-center justify-center rounded text-ink-muted transition-colors hover:bg-status-danger-soft hover:text-status-danger disabled:cursor-not-allowed disabled:opacity-45"
                      >
                        <X size={10} aria-hidden="true" />
                      </button>
                    </span>
                  ))}
                </div>
              </div>
            )}
            <div
              data-anti-allowlist-section
              className="mt-1.5 border-t border-line/60 px-2 pt-2 pb-1"
            >
              <div className="flex items-center justify-between gap-2 text-[11px]">
                <span className="font-medium text-ink-muted">
                  永久白名单{allowlistRules.length > 0 ? ` (${allowlistRules.length})` : ''}
                </span>
                {allowlistRules.length > 0 && (
                  <button
                    type="button"
                    disabled={removeAllowRulePending}
                    onClick={() => onRemoveAllowRule(undefined)}
                    className="ga-btn-link px-1 py-0 text-[11px] text-status-danger disabled:opacity-45"
                  >
                    清空
                  </button>
                )}
              </div>
              {allowlistLoading ? (
                <p className="mt-1 text-[11px] text-ink-faint">正在读取永久白名单…</p>
              ) : allowlistRules.length === 0 ? (
                <p className="mt-1 text-[11px] leading-snug text-ink-faint">
                  暂无规则
                </p>
              ) : (
                <ul className="mt-1.5 max-h-36 space-y-1 overflow-y-auto pr-0.5">
                  {allowlistRules.map(rule => (
                    <li
                      key={rule}
                      className="flex items-center justify-between gap-1.5 rounded-md border border-line/65 bg-bg-soft/80 px-2 py-1 text-[11px] text-ink"
                    >
                      <code className="min-w-0 flex-1 truncate font-mono text-[11px]" title={rule}>
                        {rule}
                      </code>
                      <button
                        type="button"
                        disabled={removeAllowRulePending}
                        aria-label={`移除白名单规则 ${rule}`}
                        title="移除此条永久白名单规则"
                        onClick={() => onRemoveAllowRule(rule)}
                        className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded text-ink-muted transition-colors hover:bg-status-danger-soft hover:text-status-danger disabled:opacity-45"
                      >
                        <X size={10} aria-hidden="true" />
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  )
})
