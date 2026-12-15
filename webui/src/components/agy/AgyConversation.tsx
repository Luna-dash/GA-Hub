import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { createPortal } from 'react-dom'
import clsx from 'clsx'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Minimize2 } from 'lucide-react'
import { RotateCw } from '@/components/ActionIcons'
import { guessTransferMime, type TransferredFile } from '@/components/FileTransferBox'
import { ChatComposerFrame, ChatUtilityDock, TranscriptUtilityRail, chatTranscriptClass } from '@/components/ChatLayout'
import { ConversationCollapseControl, ConversationCollapseProvider } from '@/components/ConversationCollapse'
import { ConversationTurnMinimap } from '@/components/ConversationTurnMinimap'
import { TranscriptNavDock } from '@/components/TranscriptNavDock'
import { VirtualMessageList, type VirtualMessageListHandle } from '@/components/VirtualMessageList'
import { bubbleTone } from '@/components/bubbleTone'
import { Z_LAYERS } from '@/config/zLayers'
import { AntiDockTray } from '@/components/AntiDockTray'
import type { AntiSubagentStripProps } from '@/components/AntiSubagentStrip'
import {
  AntiModelSelector,
  buildSelectorFamilies,
  composeModelVariantId,
  DEFAULT_EFFORT,
  DEFAULT_FAMILY,
  DEFAULT_MODEL,
  EFFORT_OPTIONS,
  modelFamilies,
  normalizeOrchestratorPresets,
  normalizeSelectedFamilyKey,
  ORCH_PRESET_KEY_PREFIX,
  resolveEffortForFamily,
  resolveUpstreamOrchestratorModelId,
  splitModelVariantId,
} from '@/components/AntiModelSelector'
import { AntiIcon } from '@/components/AntiMark'
import { UserAttachments } from '@/components/MessageBubble'
import { UserPromptContent } from '@/components/UserPromptContent'
import { AgyTurnCard } from '@/components/agy/AgyTurnCard'
import { AgyComposerBanners, AgyComposerInput } from '@/components/agy/AgyComposer'
import { AgyComposerAccessory } from '@/components/agy/AgyComposerAccessory'
import type { AntiContextWindowState, AntiLiveWaitState, AntiTaskChecklistState } from '@/pages/AntiTaskProgress'
import type { PasteAttachment } from '@/api/types'
import { useTranscriptViewport } from '@/hooks/useTranscriptViewport'
import { useOverlayRegistration } from '@/hooks/useOverlayRegistration'
import { hasHigherLayerOverlay } from '@/utils/overlayStack'
import { usePageState } from '@/utils/pageState'
import { focusChatScrollFromUtilityRail } from '@/utils/utilityRailFocus'
import { CHAT_FONT_SCALE_EVENT, chatFontPercent, getChatFontScale } from '@/utils/chatAppearance'
import { extractErrorMessage, markErrorHandled } from '@/utils/errors'
import { markSessionRead } from '@/stores/sessionUnreadStore'
import { UI_SETTINGS_HYDRATED_EVENT } from '@/stores/uiSettingsStore'
import { useDraftStore } from '@/stores/draftStore'
import { dialog } from '@/stores/dialogStore'
import { toast } from '@/stores/toastStore'
import { queryKeys } from '@/queries/queryKeys'
import {
  antiApi,
  HttpError,
  type AgyProfiles,
  type AntiApprovalPrompt,
  type AntiMode,
  type AntiPermissionMode,
  type AntiQueuedPromptItem,
  type AntiQueueEnqueueSubmission,
  type AntiQueueState,
  type AntiRunOutlineItem,
  type AntiSteerSubmission,
  type AntiSubagentItem,
} from '@/api/client'
import {
  active,
  antiDisplayEntryKey,
  buildRunInputs,
  canPairFollowingRunAfterPreCompact,
  DEFAULT_COMPACT_COLD_MINUTES,
  DEFAULT_COMPACT_IDLE_MIN_TOKENS,
  DEFAULT_COMPACT_IDLE_MINUTES,
  DEFAULT_COMPACT_WINDOW_K,
  deriveInitialSessionPreferences,
  EMPTY_ATTACHMENTS,
  EMPTY_QUEUED_ITEMS,
  EMPTY_RUNS,
  EMPTY_SUBAGENTS,
  estimateAntiDisplayEntrySize,
  EXECUTION_POLICIES,
  extractCompactFocusInstruction,
  formatRateLimitResetHint,
  grantLabels,
  INITIAL_VISIBLE_TURNS,
  isAnyCompactRun,
  isAutoCompactQueuedPrompt,
  isAutoCompactRun,
  isCancelledStatus,
  isManualCompactPrompt,
  isManualCompactRun,
  isOrchestratorModelKey,
  isPostAutoCompactRun,
  isPreAutoCompactRun,
  isThresholdPreAutoCompactRun,
  normalizeAntiContextWindow,
  parseIsoMs,
  pickBestFallbackProfile,
  PLAN_POLICY_OPTION,
  queuedItemToAttachments,
  sessionsKey,
  SOFT_STOP_ESCALATION_MS,
  toAntiEffort,
  toUserAttachments,
  TRANSFER_PREFIX,
  TURN_WINDOW_STEP,
  VALID_PERMISSION_MODES,
  type AntiDisplayTurnEntry,
  type AntiEffort,
  type AutoCompactDraftHint,
  type PendingSubmission,
  type Run,
  type Session,
  type SessionPreferencePatch,
  type SessionPreferenceSnapshot,
  type Submission,
} from '@/utils/agyChatModel'

export const AgyConversation = memo(function AgyConversation({ session, headerActions, profileId, profilesData, supportsSteering, onOpenProfiles, onOpenOrchestratorSettings, onPreferencesChange }: {
  session: Session; headerActions: HTMLDivElement | null; profileId?: string; profilesData?: AgyProfiles; supportsSteering?: boolean | null; onOpenProfiles: () => void; onOpenOrchestratorSettings: () => void; onPreferencesChange?: (next: { sid: string; familyKey: string; preferences: SessionPreferenceSnapshot }) => void
}) {
  const { id: sid, project, workspace } = session
  const cache = useQueryClient()
  const draftKey = `antiChat:${sid}`
  const transferCount = useDraftStore(
    state => (state.attachments[draftKey] ?? EMPTY_ATTACHMENTS).filter(item => item.file_id.startsWith(TRANSFER_PREFIX)).length,
  )
  const setPrompt = useCallback((value: string) => useDraftStore.getState().setText(draftKey, value), [draftKey])
  const setAttachments = useCallback((value: PasteAttachment[]) => useDraftStore.getState().setAttachments(draftKey, value), [draftKey])
  const restoreDraftIfEmpty = useCallback((rawPrompt: string, rawAttachments: PasteAttachment[]) => {
    const store = useDraftStore.getState()
    const curText = store.texts[draftKey] ?? ''
    const curAtts = store.attachments[draftKey] ?? EMPTY_ATTACHMENTS
    if (curText === '' && curAtts.length === 0) {
      if (rawPrompt) store.setText(draftKey, rawPrompt)
      if (rawAttachments.length > 0) store.setAttachments(draftKey, rawAttachments)
    }
  }, [draftKey])
  const [pending, setPending] = useState<PendingSubmission>()
  const pendingRef = useRef<PendingSubmission | undefined>(undefined)
  pendingRef.current = pending
  const [pendingCancelling, setPendingCancelling] = useState(false)
  const pendingCancelRequestedRef = useRef(false)
  const [lastRateLimitedInput, setLastRateLimitedInput] = useState<Submission | null>(null)
  const [recoveryDismissed, setRecoveryDismissed] = useState(false)
  const [rateLimitDismissed, setRateLimitDismissed] = useState(false)
  const [dismissedQueryError, setDismissedQueryError] = useState<string | null>(null)
  const [pendingEditItem, setPendingEditItem] = useState<AntiQueuedPromptItem | null>(null)
  const [focusApprovalNonce, setFocusApprovalNonce] = useState(0)
  const effectiveProfileId = profileId ?? 'default'
  const [stoppingRunId, setStoppingRunId] = useState<string | null>(null)
  const [forceStopEligible, setForceStopEligible] = useState(false)
  const [healthyWaitState, setHealthyWaitState] = useState<AntiLiveWaitState | null>(null)
  const lastActivityAtRef = useRef(Date.now())
  const activityNotifyRef = useRef<(() => void) | null>(null)
  const prevActiveRunIdRef = useRef<string | null | undefined>(undefined)
  const initialPrefs = useMemo(() => deriveInitialSessionPreferences(session), [session.id])
  const [familyKey, setFamilyKey] = usePageState(`antiChat.session.${sid}.modelFamily`, initialPrefs.familyKey)
  const [preferredEffort, setEffort] = usePageState(`antiChat.session.${sid}.effort`, initialPrefs.effort)
  const [mode, setMode] = usePageState<AntiMode>(`antiChat.session.${sid}.mode`, initialPrefs.mode)
  const [permissionMode, setPermissionMode] = usePageState<AntiPermissionMode>(`antiChat.session.${sid}.permissionMode`, initialPrefs.permissionMode)
  const prevServerPrefsRef = useRef<{
    sid: string
    mode?: AntiMode
    permissionMode?: AntiPermissionMode
    model?: string
    effort?: string
  }>({ sid: '' })
  useEffect(() => {
    const prev = prevServerPrefsRef.current
    const switchedSession = prev.sid !== sid
    const serverMode = session.mode === 'plan' || session.mode === 'accept-edits' ? session.mode : undefined
    const serverPerm = session.permission_mode === 'approval-required'
      || session.permission_mode === 'auto-accept-edits'
      || session.permission_mode === 'full-access'
      ? session.permission_mode
      : undefined
    const serverModel = typeof session.model === 'string' && session.model.trim() ? session.model.trim() : undefined
    const serverEffort = typeof session.effort === 'string' && session.effort.trim() ? session.effort.trim() : undefined

    if (serverMode && (switchedSession || prev.mode !== serverMode)) {
      setMode(serverMode)
    }
    if (serverPerm && (switchedSession || prev.permissionMode !== serverPerm)) {
      if (serverMode !== 'plan' || switchedSession) {
        setPermissionMode(serverPerm === 'auto-accept-edits' ? 'auto-accept-edits' : 'full-access')
      }
    }
    if (serverModel && (switchedSession || prev.model !== serverModel)) {
      const parsed = splitModelVariantId(serverModel)
      if (parsed.familyKey) setFamilyKey(parsed.familyKey)
    }
    if (serverEffort && (switchedSession || prev.effort !== serverEffort)) {
      setEffort(toAntiEffort(serverEffort))
    }
    prevServerPrefsRef.current = {
      sid,
      mode: serverMode,
      permissionMode: serverPerm,
      model: serverModel,
      effort: serverEffort,
    }
  }, [sid, session.mode, session.permission_mode, session.model, session.effort, setMode, setPermissionMode, setFamilyKey, setEffort])
  const [policyOpen, setPolicyOpen] = useState(false)
  const [contextOpen, setContextOpen] = useState(false)
  const policyAnchorRef = useRef<HTMLDivElement>(null)
  const policyTriggerRef = useRef<HTMLButtonElement>(null)
  const policyMenuRef = useRef<HTMLDivElement>(null)
  const contextAnchorRef = useRef<HTMLDivElement>(null)
  const contextTriggerRef = useRef<HTMLButtonElement>(null)
  const contextMenuRef = useRef<HTMLDivElement>(null)
  const composerWrapRef = useRef<HTMLDivElement>(null)
  const activePolicy = mode === 'plan'
    ? PLAN_POLICY_OPTION
    : (EXECUTION_POLICIES.find(p => p.mode === 'accept-edits' && p.permissionMode === permissionMode)
      ?? EXECUTION_POLICIES[0])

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
  const [fontScale, setFontScale] = useState(getChatFontScale)
  useEffect(() => {
    const sync = (event: Event) => setFontScale((event as CustomEvent<number>).detail || getChatFontScale())
    const syncHydrated = () => setFontScale(getChatFontScale())
    window.addEventListener(CHAT_FONT_SCALE_EVENT, sync)
    window.addEventListener(UI_SETTINGS_HYDRATED_EVENT, syncHydrated)
    return () => {
      window.removeEventListener(CHAT_FONT_SCALE_EVENT, sync)
      window.removeEventListener(UI_SETTINGS_HYDRATED_EVENT, syncHydrated)
    }
  }, [])
  const messageFontStyle = useMemo(() => ({
    fontSize: `${chatFontPercent(fontScale)}%`,
    '--chat-scale': chatFontPercent(fontScale) / 100,
  }) as CSSProperties, [fontScale])
  const transcript = useRef<HTMLDivElement>(null)
  const utilityRailRef = useRef<HTMLElement>(null)
  const models = useQuery({
    queryKey: ['anti-models', effectiveProfileId],
    enabled: Boolean(effectiveProfileId),
    queryFn: ({ signal }) => antiApi.models(signal),
    staleTime: 60_000,
    gcTime: Infinity,
    refetchInterval: 5 * 60_000,
    refetchIntervalInBackground: false,
    retry: false,
  })
  const modelsConfig = useQuery({
    queryKey: ['anti-models-config'],
    enabled: Boolean(effectiveProfileId),
    queryFn: ({ signal }) => antiApi.modelsConfig(signal),
    staleTime: 60_000,
    retry: false,
  })
  const acpConfigQuery = useQuery({
    queryKey: queryKeys.anti.acpConfig,
    enabled: Boolean(effectiveProfileId),
    queryFn: ({ signal }) => antiApi.acpConfig(signal),
    staleTime: 60_000,
    retry: false,
  })
  const modelsCatalogReady = Boolean(models.data?.items && models.data.items.length > 0)
  const allUpstreamItems = useMemo(
    () => models.data?.items ?? [DEFAULT_MODEL],
    [models.data?.items],
  )
  const legalCompactFamilies = useMemo(
    () => modelFamilies(allUpstreamItems).filter(item => !item.isOrchestrator),
    [allUpstreamItems],
  )
  const normalizedPresets = useMemo(
    () => normalizeOrchestratorPresets(modelsConfig.data?.orchestrator_presets),
    [modelsConfig.data?.orchestrator_presets],
  )
  const hiddenModels = useMemo(
    () => (Array.isArray(modelsConfig.data?.hidden_models) ? modelsConfig.data.hidden_models : []),
    [modelsConfig.data?.hidden_models],
  )
  const families = useMemo(
    () => buildSelectorFamilies(allUpstreamItems, normalizedPresets, hiddenModels),
    [allUpstreamItems, normalizedPresets, hiddenModels],
  )
  const resolvedFamilyKey = useMemo(
    () => (modelsCatalogReady ? normalizeSelectedFamilyKey(familyKey, families, normalizedPresets) : familyKey),
    [modelsCatalogReady, familyKey, families, normalizedPresets],
  )
  const family = useMemo(
    () => families.find(item => item.key === resolvedFamilyKey) ?? families[0],
    [families, resolvedFamilyKey],
  )
  const isOrchestratorSelected = Boolean(
    modelsCatalogReady ? family?.isOrchestrator : isOrchestratorModelKey(familyKey),
  )
  const selectedOrchPreset = useMemo(() => {
    if (family?.preset) return family.preset
    if (!modelsCatalogReady && familyKey?.startsWith(ORCH_PRESET_KEY_PREFIX)) {
      const pid = familyKey.slice(ORCH_PRESET_KEY_PREFIX.length)
      return normalizedPresets.find(p => p.id === pid) ?? normalizedPresets[0]
    }
    return undefined
  }, [family?.preset, modelsCatalogReady, familyKey, normalizedPresets])
  const effortOptions = useMemo(() => (
    isOrchestratorSelected
      ? []
      : family?.efforts?.length
        ? EFFORT_OPTIONS.filter(option => family.efforts!.includes(option.key))
        : EFFORT_OPTIONS.filter(option => family?.plain || family?.variants[option.key])
  ), [isOrchestratorSelected, family])
  const effort = isOrchestratorSelected
    ? (family?.defaultEffort ?? DEFAULT_EFFORT)
    : (!modelsCatalogReady
      ? toAntiEffort(preferredEffort)
      : (effortOptions.find(option => option.key === preferredEffort)?.key
        ?? effortOptions.find(option => option.key === (family?.defaultEffort ?? DEFAULT_EFFORT))?.key
        ?? effortOptions[0]?.key ?? DEFAULT_EFFORT))
  const preservedSessionModel = typeof session.model === 'string' && session.model.trim() ? session.model.trim() : null
  const model = !modelsCatalogReady
    ? (isOrchestratorSelected
      ? resolveUpstreamOrchestratorModelId(allUpstreamItems, selectedOrchPreset?.planner)
      : (preservedSessionModel && !isOrchestratorModelKey(preservedSessionModel)
        ? preservedSessionModel
        : composeModelVariantId(familyKey || DEFAULT_FAMILY, effort)))
    : (isOrchestratorSelected
      ? resolveUpstreamOrchestratorModelId(allUpstreamItems, selectedOrchPreset?.planner)
      : (family?.variants[effort] ?? family?.plain ?? DEFAULT_MODEL.id))
  const sessionModelToPersist = isOrchestratorSelected ? (resolvedFamilyKey || DEFAULT_FAMILY) : model
  const sessionEffortToPersist = toAntiEffort(effort)
  const sessionPermissionToPersist: AntiPermissionMode = mode === 'plan'
    ? 'approval-required'
    : activePolicy.permissionMode
  useEffect(() => {
    if (models.isPending) return
    onPreferencesChange?.({
      sid,
      familyKey: resolvedFamilyKey ?? familyKey,
      preferences: {
        model: sessionModelToPersist,
        effort: sessionEffortToPersist,
        mode,
        permission_mode: sessionPermissionToPersist,
      },
    })
  }, [familyKey, mode, models.isPending, onPreferencesChange, resolvedFamilyKey, sessionEffortToPersist, sessionModelToPersist, sessionPermissionToPersist, sid])
  const prefSaveSeqRef = useRef(0)
  const persistSessionPreferences = useCallback((patch: SessionPreferencePatch) => {
    const seq = ++prefSaveSeqRef.current
    const prevPendingCount = (cache.getQueryData<Session[]>(sessionsKey)?.find(row => row.id === sid)?.pending_approvals ?? []).length
    cache.setQueryData<Session[]>(sessionsKey, old =>
      old?.map(row => (row.id === sid ? { ...row, ...patch } : row)),
    )
    void antiApi.updateSessionPreferences(sid, patch).then(updated => {
      if (updated?.id && prefSaveSeqRef.current === seq) {
        cache.setQueryData<Session[]>(sessionsKey, old =>
          old?.map(row => (row.id === updated.id ? { ...row, ...updated } : row)),
        )
        if (patch.mode !== undefined || patch.permission_mode !== undefined) {
          void cache.invalidateQueries({ queryKey: ['anti-live', sid] })
          void cache.invalidateQueries({ queryKey: ['anti-runs', sid] })
          const nextPendingCount = (updated.pending_approvals ?? []).length
          if (prevPendingCount > 0 && nextPendingCount < prevPendingCount) {
            toast.success('已切换执行策略并自动放行待审批项')
          }
        }
      }
    }).catch(err => {
      if (err instanceof HttpError && (err.status === 404 || err.status === 405)) return
      toast.error(extractErrorMessage(err, '保存会话偏好失败'))
    })
  }, [cache, sid])
  const handleSelectFamily = useCallback((nextKey: string) => {
    setFamilyKey(nextKey)
    const nextFamily = families.find(item => item.key === nextKey)
    const nextIsOrch = Boolean(nextFamily?.isOrchestrator) || isOrchestratorModelKey(nextKey)
    const nextEffort = nextIsOrch
      ? (nextFamily?.defaultEffort ?? DEFAULT_EFFORT)
      : resolveEffortForFamily(nextFamily, preferredEffort)
    const nextModel = nextIsOrch
      ? nextKey
      : (nextFamily?.variants[nextEffort] ?? nextFamily?.plain ?? composeModelVariantId(nextKey, nextEffort, nextFamily))
    persistSessionPreferences({ model: nextModel, effort: toAntiEffort(nextEffort) })
    if (nextFamily?.preset && effectiveProfileId) {
      void antiApi.updateProfileOrchestrator(effectiveProfileId, {
        planner: nextFamily.preset.planner ?? null,
        executor: nextFamily.preset.executor ?? null,
      }).then(updated => {
        cache.setQueryData(['anti-orchestrator', effectiveProfileId], updated)
      }).catch(err => {
        toast.error(extractErrorMessage(err, '保存预设配置失败'))
      })
    }
  }, [cache, effectiveProfileId, families, persistSessionPreferences, preferredEffort, setFamilyKey])
  const handleSelectEffort = useCallback((nextEffort: string) => {
    const validEffort = toAntiEffort(nextEffort)
    setEffort(validEffort)
    const activeFamilyKeyNow = family?.key ?? resolvedFamilyKey ?? familyKey ?? DEFAULT_FAMILY
    const nextModel = (isOrchestratorSelected || isOrchestratorModelKey(activeFamilyKeyNow))
      ? activeFamilyKeyNow
      : (family?.variants[validEffort] ?? family?.plain ?? composeModelVariantId(activeFamilyKeyNow, validEffort, family))
    persistSessionPreferences({ model: nextModel, effort: validEffort })
  }, [family, familyKey, isOrchestratorSelected, persistSessionPreferences, resolvedFamilyKey, setEffort])
  const key = ['anti-runs', sid]
  const queueKey = ['anti-queue', sid]
  const outlineCacheKey = useMemo(() => ['anti-runs-outline', sid] as const, [sid])
  const extraRunsCacheKey = useMemo(() => ['anti-runs-extra', sid] as const, [sid])
  const [outlineMeta, setOutlineMeta] = useState<{ sid: string; outline: AntiRunOutlineItem[]; total: number } | null>(
    () => cache.getQueryData<{ sid: string; outline: AntiRunOutlineItem[]; total: number }>(outlineCacheKey) ?? null,
  )
  const [extraRunsState, setExtraRunsState] = useState<{ sid: string; byId: Record<string, Run> }>(
    () => cache.getQueryData<{ sid: string; byId: Record<string, Run> }>(extraRunsCacheKey) ?? { sid, byId: {} },
  )
  const inFlightAntiWindowsRef = useRef<Set<string>>(new Set())
  useEffect(() => {
    inFlightAntiWindowsRef.current.clear()
    setOutlineMeta((prev) => (prev?.sid === sid ? prev : (cache.getQueryData<{ sid: string; outline: AntiRunOutlineItem[]; total: number }>(outlineCacheKey) ?? null)))
    setExtraRunsState((prev) => (prev.sid === sid ? prev : (cache.getQueryData<{ sid: string; byId: Record<string, Run> }>(extraRunsCacheKey) ?? { sid, byId: {} })))
  }, [cache, extraRunsCacheKey, outlineCacheKey, sid])
  const history = useQuery({
    queryKey: key,
    queryFn: async ({ signal }) => {
      if (typeof antiApi.runsWindow === 'function') {
        try {
          const win = await antiApi.runsWindow(sid, { limit: 80, includeOutline: true, signal })
          if (typeof win?.total === 'number' && Array.isArray(win?.runs)) {
            const nextMeta = { sid, outline: win.outline ?? [], total: win.total }
            cache.setQueryData(outlineCacheKey, nextMeta)
            setOutlineMeta(nextMeta)
            return win.runs
          }
        } catch (err) {
          if (signal?.aborted) throw err
          // Fallback to legacy /runs for older backends or partial test fetch mocks.
        }
      }
      return antiApi.runs(sid, signal)
    },
    refetchInterval: query => {
      if (pending) return 2500
      return query.state.data?.some(active) ? 15_000 : false
    },
    refetchIntervalInBackground: false,
  })
  const current = history.data?.find(active)
  useEffect(() => {
    const activeRunId = session.active_run_id
    if (!activeRunId || current?.id === activeRunId) return
    void cache.invalidateQueries({ queryKey: ['anti-runs', sid] })
  }, [cache, current?.id, session.active_run_id, sid])
  const queueQuery = useQuery({
    queryKey: queueKey,
    queryFn: ({ signal }) => antiApi.queue(sid, signal),
    refetchInterval: query => {
      const count = Array.isArray(query.state.data?.items) ? query.state.data.items.length : 0
      return Boolean(current || pending) || count > 0 || (session.queued_count ?? 0) > 0 ? 2500 : false
    },
    refetchIntervalInBackground: false,
  })
  const [autoCompactDraftHint, setAutoCompactDraftHint] = useState<AutoCompactDraftHint | null>(null)
  const queueItems = Array.isArray(queueQuery.data?.items) ? queueQuery.data.items : EMPTY_QUEUED_ITEMS
  const queuePauseReason = queueQuery.data?.pause_reason ?? null
  useEffect(() => {
    setAutoCompactDraftHint((prev) => (prev && queueItems.some(isAutoCompactQueuedPrompt) ? null : prev))
  }, [queueItems])
  useEffect(() => {
    setAutoCompactDraftHint(null)
  }, [sid])
  useEffect(() => {
    if (pendingEditItem && !queueItems.some(item => item.id === pendingEditItem.id)) {
      setPendingEditItem(null)
    }
  }, [pendingEditItem, queueItems])
  const live = useQuery({
    queryKey: ['anti-live', sid, current?.id], enabled: Boolean(current), refetchInterval: 5000, refetchIntervalInBackground: false,
    queryFn: async ({ signal }) => {
      const run = await antiApi.run(sid, current!.id, signal)
      if (!active(run)) {
        cache.setQueryData<Run[]>(key, old => old?.map(row => row.id === run.id ? run : row))
        void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
        void cache.invalidateQueries({ queryKey: queueKey })
        void cache.invalidateQueries({ queryKey: ['anti-stats'] })
        void cache.invalidateQueries({ queryKey: ['anti-quota'] })
        void cache.invalidateQueries({ queryKey: queryKeys.tokenStats })
      }
      return run
    },
  })
  useEffect(() => {
    if (!pending) return
    const matched = history.data?.find(run => run.operation === pending.body.operation)
    if (!matched) return
    setPending(undefined)
    send.reset()
    if (pendingCancelRequestedRef.current) {
      pendingCancelRequestedRef.current = false
      setPendingCancelling(false)
      if (active(matched)) {
        cancel.mutate({ rid: matched.id, force: false })
      }
    }
  }, [history.data, pending])
  const send = useMutation({
    mutationFn: (body: Submission) => antiApi.submitRun(sid, body),
    onSuccess: (run, body) => {
      setLastRateLimitedInput(null)
      setRateLimitDismissed(false)
      cache.setQueryData<Run[]>(key, old => [...(old ?? []).filter(row => row.id !== run.id), run])
      setPending(undefined)
      if (run.operation?.startsWith('auto_compact_') && !run.operation.startsWith('auto_compact_post_')) {
        setAutoCompactDraftHint({
          runId: run.id,
          prompt: body.prompt,
          attachments: body.attachments,
          references: body.references,
        })
        void cache.invalidateQueries({ queryKey: queueKey })
      }
      if (pendingCancelRequestedRef.current) {
        pendingCancelRequestedRef.current = false
        setPendingCancelling(false)
        if (active(run)) {
          cancel.mutate({ rid: run.id, force: false })
        }
      }
    },
    onError: (error, variables) => {
      pendingCancelRequestedRef.current = false
      setPendingCancelling(false)
      if (error instanceof HttpError && error.status === 429) {
        setLastRateLimitedInput(variables)
        setRateLimitDismissed(false)
      }
      // Only keep `pending` (uncertain delivery retry bar) for transport failures or gateway
      // timeouts where we cannot tell whether the backend accepted the request. Deterministic
      // HTTP responses (4xx/500/503) release the composer immediately and restore the draft if empty.
      const isUncertainDelivery =
        !(error instanceof HttpError)
        || error.status === 0
        || error.status === 408
        || error.status === 502
        || error.status === 504
      if (!isUncertainDelivery) {
        const failedPending = pendingRef.current
        setPending(undefined)
        if (failedPending?.fromDraft && failedPending.body.operation === variables.operation) {
          restoreDraftIfEmpty(failedPending.rawPrompt, failedPending.rawAttachments)
        }
        if (error instanceof HttpError && error.status !== 429) {
          toast.error(extractErrorMessage(error, '发送失败，请稍后重试'))
          send.reset()
        }
      }
    },
    onSettled: () => {
      void cache.invalidateQueries({ queryKey: key })
      void cache.invalidateQueries({ queryKey: sessionsKey })
    },
  })
  const activeRunId = current?.id ?? null
  const activeSubagents = session.active_subagents ?? EMPTY_SUBAGENTS
  const hasLiveSubagents = Boolean(
    session.subagent_state === 'working'
    || session.subagent_state === 'blocked'
    || activeSubagents.some(it => it.state === 'working' || it.state === 'blocked'),
  )
  const hasWorkingSubagents = Boolean(
    session.subagent_state === 'working'
    || activeSubagents.some(it => it.state === 'working'),
  )
  const latestSubagentActivityMs = useMemo(() => {
    let best: number | null = null
    for (const item of activeSubagents) {
      if (item.state !== 'working' && item.state !== 'blocked') continue
      if (typeof item.last_activity_at === 'number' && Number.isFinite(item.last_activity_at)) {
        const ms = Math.round(item.last_activity_at * 1000)
        if (best === null || ms > best) best = ms
      }
    }
    return best
  }, [activeSubagents])
  useEffect(() => {
    if (!activeRunId || latestSubagentActivityMs === null) return
    const clamped = Math.min(latestSubagentActivityMs, Date.now())
    if (clamped > lastActivityAtRef.current) {
      lastActivityAtRef.current = clamped
      activityNotifyRef.current?.()
    }
  }, [activeRunId, latestSubagentActivityMs])
  const [cancelSubagentConfirmOpen, setCancelSubagentConfirmOpen] = useState(false)
  const [liveContext, setLiveContext] = useState<AntiContextWindowState | null>(null)
  const [idleNowMs, setIdleNowMs] = useState(() => Date.now())
  const [compactSettingsOpen, setCompactSettingsOpen] = useState(false)
  const [compactCacheMinutesInput, setCompactCacheMinutesInput] = useState(String(DEFAULT_COMPACT_IDLE_MINUTES))
  const [compactColdMinutesInput, setCompactColdMinutesInput] = useState(String(DEFAULT_COMPACT_COLD_MINUTES))
  const [compactModelInput, setCompactModelInput] = useState('')
  const [compactColdWindowInput, setCompactColdWindowInput] = useState(String(DEFAULT_COMPACT_WINDOW_K))
  useEffect(() => {
    setLiveContext(null)
  }, [sid, activeRunId])
  const effectiveAutoCompactOverride = acpConfigQuery.data?.effective_auto_compact_override ?? null
  const compactIdleMinutes = acpConfigQuery.data?.compact_idle_minutes ?? DEFAULT_COMPACT_IDLE_MINUTES
  const compactColdMinutes = acpConfigQuery.data?.compact_cold_minutes ?? DEFAULT_COMPACT_COLD_MINUTES
  const savedCompactIdleModel = acpConfigQuery.data?.compact_idle_model ?? ''
  const compactIdleAuto = Boolean(acpConfigQuery.data?.compact_idle_auto)
  const compactIdleMinTokens = acpConfigQuery.data?.compact_idle_min_tokens || DEFAULT_COMPACT_IDLE_MIN_TOKENS
  const configuredIdleCompactFamily = useMemo(() => {
    if (!savedCompactIdleModel) return null
    const parsedFamily = splitModelVariantId(savedCompactIdleModel).familyKey
    return legalCompactFamilies.find(
      item => item.key === savedCompactIdleModel || item.key === parsedFamily,
    ) ?? null
  }, [legalCompactFamilies, savedCompactIdleModel])
  const sessionLastActivityMs = useMemo(() => {
    let latest: number | null = null
    const recentRuns = history.data ?? EMPTY_RUNS
    for (let i = recentRuns.length - 1; i >= 0; i -= 1) {
      const r = recentRuns[i]
      const ts = parseIsoMs(r.finished_at) ?? parseIsoMs(r.started_at)
      if (ts !== null) {
        latest = ts
        break
      }
    }
    const sessTs = parseIsoMs(session.updated_at)
    if (sessTs !== null && (latest === null || sessTs > latest)) {
      latest = sessTs
    }
    return latest
  }, [history.data, session.updated_at])
  const lastRunIsCompact = useMemo(() => {
    const recentRuns = history.data ?? EMPTY_RUNS
    const lastRun = recentRuns.length > 0 ? recentRuns[recentRuns.length - 1] : null
    if (!lastRun) return false
    const promptText = (lastRun.prompt ?? '').trim().toLowerCase()
    const op = lastRun.operation ?? ''
    return (
      promptText.startsWith('/compact')
      || op === 'compact'
      || op.startsWith('compact_')
      || op.startsWith('auto_compact_')
    )
  }, [history.data])
  const contextWindow = useMemo<AntiContextWindowState | null>(() => {
    if (liveContext && liveContext.size > 0) {
      return normalizeAntiContextWindow(liveContext, effectiveAutoCompactOverride)
    }
    if (typeof session.context_used === 'number' && typeof session.context_size === 'number' && session.context_size > 0) {
      return normalizeAntiContextWindow(
        { used: session.context_used, size: session.context_size },
        effectiveAutoCompactOverride,
      )
    }
    return null
  }, [effectiveAutoCompactOverride, liveContext, session.context_used, session.context_size])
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
    mutationFn: (payload: {
      compact_idle_minutes: number
      compact_cold_minutes: number
      compact_idle_model: string
      compact_idle_min_tokens: string
    }) => antiApi.saveAcpConfig(payload),
    onSuccess: (saved) => {
      cache.setQueryData(queryKeys.anti.acpConfig, saved)
      setCompactSettingsOpen(false)
      toast.success('已保存压缩设置')
    },
    onError: (error) => {
      toast.error(extractErrorMessage(error, '保存压缩设置失败'))
    },
  })
  const compactContext = useMutation({
    mutationFn: () => {
      let targetModel: string | undefined = model || undefined
      let targetEffort: string | undefined = effort || undefined
      if (configuredIdleCompactFamily && sessionLastActivityMs !== null) {
        const idleMins = Math.max(0, (Date.now() - sessionLastActivityMs) / 60_000)
        if (idleMins >= compactIdleMinutes) {
          const preferredEffort = configuredIdleCompactFamily.efforts?.includes('medium') || configuredIdleCompactFamily.variants.medium
            ? 'medium'
            : configuredIdleCompactFamily.efforts?.includes('low') || configuredIdleCompactFamily.variants.low
              ? 'low'
              : (configuredIdleCompactFamily.defaultEffort ?? DEFAULT_EFFORT)
          const resolvedEffort = resolveEffortForFamily(configuredIdleCompactFamily, preferredEffort)
          targetModel = composeModelVariantId(configuredIdleCompactFamily.key, resolvedEffort, configuredIdleCompactFamily)
          targetEffort = resolvedEffort
        }
      }
      return antiApi.compactSession(sid, {
        model: targetModel,
        effort: targetEffort,
        mode,
        permission_mode: sessionPermissionToPersist,
      })
    },
    onSuccess: (run) => {
      setLiveContext(null)
      cache.setQueryData<Run[]>(key, old => [...(old ?? []).filter(row => row.id !== run.id), run])
      followTail()
      void cache.invalidateQueries({ queryKey: key })
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
    },
    onError: (error) => {
      toast.error(extractErrorMessage(error, '压缩上下文失败，请稍后重试'))
    },
  })
  useEffect(() => {
    setCancelSubagentConfirmOpen(false)
  }, [activeRunId, hasLiveSubagents])
  useEffect(() => {
    const now = Date.now()
    lastActivityAtRef.current = now
    activityNotifyRef.current?.()
    setRecoveryDismissed(false)
    if (!activeRunId) {
      setStoppingRunId(null)
      setForceStopEligible(false)
      setHealthyWaitState(null)
      cancel.reset()
    } else {
      setStoppingRunId(prev => (prev === activeRunId ? prev : null))
      setForceStopEligible(false)
    }
  }, [activeRunId])
  useEffect(() => {
    if (!stoppingRunId || stoppingRunId !== activeRunId) return
    const timer = window.setTimeout(() => {
      setForceStopEligible(true)
      setRecoveryDismissed(false)
    }, SOFT_STOP_ESCALATION_MS)
    return () => window.clearTimeout(timer)
  }, [stoppingRunId, activeRunId])
  const cancel = useMutation({
    mutationFn: ({ rid, force = false }: { rid: string; force?: boolean }) => antiApi.cancelRun(sid, rid, force),
    onMutate: ({ rid }) => {
      setStoppingRunId(rid)
    },
    onSuccess: (run, vars) => {
      cache.setQueryData<Run[]>(key, old => old?.map(row => row.id === run.id ? run : row))
      if (!active(run)) {
        setStoppingRunId(null)
        setForceStopEligible(false)
        setRecoveryDismissed(false)
        void cache.invalidateQueries({ queryKey: ['anti-live', sid, run.id] })
        void cache.invalidateQueries({ queryKey: key })
        void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
      } else if (!vars.force) {
        setForceStopEligible(true)
        setRecoveryDismissed(false)
      }
    },
    onError: (error, vars) => {
      if (!vars.force) {
        setForceStopEligible(true)
        setRecoveryDismissed(false)
      }
      toast.error(extractErrorMessage(error, vars.force ? '强制终止失败，请稍后重试' : '停止任务失败，可直接尝试强制终止'))
      cancel.reset()
    },
  })
  const approve = useMutation({
    mutationFn: async ({ rid, approval_id, decision, option_id, persist }: {
      rid?: string | null
      approval_id: string
      decision: 'allow' | 'allow_always' | 'reject' | 'cancel'
      option_id?: string
      persist?: boolean
    }) => {
      if (rid) {
        const run = await antiApi.approveRun(sid, rid, {
          approval_id,
          decision,
          ...(option_id ? { option_id } : {}),
          ...(persist ? { persist: true } : {}),
        })
        return { kind: 'run' as const, run }
      }
      const remaining = await antiApi.decideSessionApproval(sid, approval_id, {
        decision,
        ...(option_id ? { option_id } : {}),
        ...(persist ? { persist: true } : {}),
      })
      return { kind: 'session' as const, remaining }
    },
    onSuccess: (res, vars) => {
      if (res.kind === 'run') {
        cache.setQueryData<Run[]>(key, old => old?.map(row => row.id === res.run.id ? res.run : row))
        // Optimistically remove the resolved approval from session.pending_approvals so rapid clicks
        // cannot re-submit the same approval_id and hit 409 before the next poll arrives.
        cache.setQueryData<Session[]>(sessionsKey, old =>
          old?.map(row => (row.id === sid
            ? {
                ...row,
                pending_approvals: (row.pending_approvals ?? []).filter(item => item.id !== vars.approval_id),
              }
            : row)),
        )
        void cache.invalidateQueries({ queryKey: ['anti-live', sid, res.run.id] })
      } else {
        cache.setQueryData<Session[]>(sessionsKey, old =>
          old?.map(row => row.id === sid ? { ...row, pending_approvals: res.remaining } : row))
        void cache.invalidateQueries({ queryKey: ['anti-live', sid] })
        void cache.invalidateQueries({ queryKey: ['anti-runs', sid] })
      }
      if (vars.persist) {
        void cache.invalidateQueries({ queryKey: ['anti-permission-allowlist'] })
      }
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '审批提交失败，请重试'))
      approve.reset()
    },
  })
  const resetAcp = useMutation({
    mutationFn: (force: boolean = false) => antiApi.resetSession(sid, force),
    onSuccess: updated => {
      setStoppingRunId(null)
      setForceStopEligible(false)
      setRecoveryDismissed(false)
      setLiveContext(null)
      cache.setQueryData<Session[]>(sessionsKey, old => old?.map(row => row.id === updated.id ? { ...row, ...updated } : row))
      void cache.invalidateQueries({ queryKey: key })
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '重连 ACP 失败，请稍后重试'))
      resetAcp.reset()
    },
  })

  const tailRuns = history.data ?? EMPTY_RUNS
  const runs = useMemo(() => {
    const meta = outlineMeta?.sid === sid ? outlineMeta : null
    if (!meta || meta.outline.length === 0) return tailRuns
    const loadedById = new Map<string, Run>()
    if (extraRunsState.sid === sid) {
      for (const item of Object.values(extraRunsState.byId)) loadedById.set(item.id, item)
    }
    for (const item of tailRuns) loadedById.set(item.id, item)

    const outlineIds = new Set<string>()
    const slots: Run[] = meta.outline.map((item) => {
      outlineIds.add(item.id)
      const loaded = loadedById.get(item.id)
      if (loaded) return loaded
      return {
        id: item.id,
        operation: item.id,
        prompt: item.prompt_snippet,
        status: item.status,
        started_at: item.started_at ?? null,
        mode: 'accept-edits',
        permission_mode: 'full-access',
        references: [],
        attachments: [],
        progress_messages: [],
        artifacts: [],
        __placeholder: true,
      }
    })
    for (const tailItem of tailRuns) {
      if (!outlineIds.has(tailItem.id)) slots.push(tailItem)
    }
    return slots
  }, [outlineMeta, extraRunsState, sid, tailRuns])

  const { displayEntries, hostedQueueItemIds } = useMemo(() => {
    const qAcItems = queueItems.filter(isAutoCompactQueuedPrompt)
    const entries: AntiDisplayTurnEntry[] = []
    const hosted = new Set<string>()

    let trailingAutoCompactIdx = -1
    for (let i = runs.length - 1; i >= 0; i -= 1) {
      const r = runs[i]
      if (r.__placeholder) continue
      if (isPreAutoCompactRun(r)) {
        if (!canPairFollowingRunAfterPreCompact(r, runs[i + 1])) {
          trailingAutoCompactIdx = i
        }
        break
      }
      if (!r.operation?.startsWith('compact_') && !isPostAutoCompactRun(r)) break
    }

    for (let i = 0; i < runs.length; i += 1) {
      const run = runs[i]
      if (isPostAutoCompactRun(run)) {
        const prevEntry = entries[entries.length - 1]
        if (
          prevEntry
          && !prevEntry.run.__placeholder
          && !prevEntry.postCompact
          && !isAutoCompactRun(prevEntry.run)
        ) {
          prevEntry.postCompact = run
          continue
        }
        entries.push({ run, sourceIndex: i, postCompact: run })
        continue
      }
      if (isPreAutoCompactRun(run)) {
        const next = runs[i + 1]
        if (canPairFollowingRunAfterPreCompact(run, next)) {
          entries.push({ run: next, sourceIndex: i, preCompact: run })
          i += 1
          continue
        }
        if (i === trailingAutoCompactIdx && qAcItems.length > 0) {
          const pairedQac = qAcItems[0]
          hosted.add(pairedQac.id)
          entries.push({
            run,
            sourceIndex: i,
            preCompact: run,
            hostedQueuedPrompt: pairedQac,
          })
          continue
        }
        entries.push({ run, sourceIndex: i, preCompact: run })
        continue
      }
      entries.push({ run, sourceIndex: i })
    }
    return { displayEntries: entries, hostedQueueItemIds: hosted }
  }, [queueItems, runs])

  const dockQueueItems = useMemo(
    () => (hostedQueueItemIds.size > 0
      ? queueItems.filter(item => !hostedQueueItemIds.has(item.id))
      : queueItems),
    [hostedQueueItemIds, queueItems],
  )
  const dockQueuePaused = Boolean(
    !current && dockQueueItems.length > 0 && (queueQuery.data?.paused || Boolean(queuePauseReason)),
  )

  useEffect(() => {
    if (!autoCompactDraftHint) return
    const target = runs.find(r => r.id === autoCompactDraftHint.runId)
    if (!target || !active(target)) {
      setAutoCompactDraftHint(null)
    }
  }, [autoCompactDraftHint, runs])

  const ensureAntiRangeLoaded = useCallback((startIdx: number, endIdx: number) => {
    if (typeof antiApi.runsWindow !== 'function') return
    const meta = outlineMeta?.sid === sid ? outlineMeta : null
    if (!meta || meta.outline.length === 0 || displayEntries.length === 0) return
    const clampedStart = Math.max(0, Math.min(displayEntries.length - 1, startIdx))
    const clampedEnd = Math.max(clampedStart, Math.min(displayEntries.length - 1, endIdx))
    const rawStart = displayEntries[clampedStart]?.sourceIndex ?? 0
    const rawEnd = displayEntries[clampedEnd]?.sourceIndex ?? (runs.length - 1)
    const lo = Math.max(0, rawStart - 6)
    const hi = Math.min(runs.length - 1, rawEnd + 6)
    let firstMissing = -1
    for (let i = lo; i <= hi; i += 1) {
      if (runs[i]?.__placeholder) {
        firstMissing = i
        break
      }
    }
    if (firstMissing < 0 || firstMissing >= meta.outline.length) return
    const startIndex = Math.max(0, firstMissing - 15)
    const reqKey = `${sid}:${startIndex}`
    if (inFlightAntiWindowsRef.current.has(reqKey)) return
    inFlightAntiWindowsRef.current.add(reqKey)
    const targetSid = sid
    void antiApi.runsWindow(targetSid, {
      start: startIndex,
      limit: 80,
      includeOutline: false,
    }).then((win) => {
      setExtraRunsState((prev) => {
        const base = prev.sid === targetSid ? prev.byId : {}
        const next = { ...base }
        for (const r of (win.runs ?? [])) next[r.id] = r
        const nextState = { sid: targetSid, byId: next }
        cache.setQueryData(['anti-runs-extra', targetSid], nextState)
        return nextState
      })
    }).catch(() => {
      // Ignore transient range failures; scrolling retries naturally.
    }).finally(() => {
      inFlightAntiWindowsRef.current.delete(reqKey)
    })
  }, [cache, displayEntries, outlineMeta, runs, sid])

  const virtualListRef = useRef<VirtualMessageListHandle>(null)
  const pinnedRunKeys = useMemo(() => {
    if (!current?.id) return undefined
    const keys = new Set([current.id])
    const owner = displayEntries.find(
      entry => entry.preCompact?.id === current.id || entry.postCompact?.id === current.id,
    )
    if (owner) keys.add(antiDisplayEntryKey(owner))
    return keys
  }, [current?.id, displayEntries])
  const turnItemIndexes = useMemo(() => displayEntries.map((_, index) => index), [displayEntries.length])
  const {
    stuckBottom,
    unread: unreadRuns,
    activeTurn,
    jumpToBottom,
    collapseToLatest,
    jumpToTurnIndex,
    jumpToTurn,
    followTail,
    pinScrollToBottom,
    releaseTailPin,
  } = useTranscriptViewport({
    sessionId: sid,
    storageKey: 'antiChat.scrollPositions',
    scrollRef: transcript,
    utilityRailRef,
    hasUtilityRail: displayEntries.length > 0,
    resumePolicy: 'restore-position',
    hydration: history.isError ? 'failed' : history.isSuccess ? 'ready' : 'loading-history',
    contentRevision: displayEntries,
    unreadTotalCount: displayEntries.length,
    unreadMode: 'delta',
    deferInitialLanding: displayEntries.length >= 6,
    adapter: {
      itemCount: displayEntries.length,
      getItemKey: (index) => (displayEntries[index] ? antiDisplayEntryKey(displayEntries[index]) : ''),
      findIndexByKey: (key) => displayEntries.findIndex((entry) => antiDisplayEntryKey(entry) === key),
      turnItemIndexes,
      getFirstVisibleIndex: (offsetPx = 48) => virtualListRef.current?.getFirstVisibleIndex(offsetPx) ?? 0,
      getVisibleAnchor: (offsetPx = 48) => virtualListRef.current?.getVisibleAnchor?.(offsetPx) ?? null,
      scrollToItem: (index, options) => virtualListRef.current?.scrollToIndex(index, options),
    },
  })

  const minimapTurns = useMemo(
    () => displayEntries.map((entry, idx) => {
      const isPreCompactOnly = Boolean(entry.preCompact && entry.preCompact.id === entry.run.id)
      const isPostCompactOnly = Boolean(entry.postCompact && entry.postCompact.id === entry.run.id)
      const isManualCompact = !isPreCompactOnly && !isPostCompactOnly && isManualCompactRun(entry.run)
      if (isManualCompact) {
        const focus = extractCompactFocusInstruction(entry.run.prompt)
        const label = focus ? `上下文压缩 · ${focus}` : '上下文压缩'
        return {
          id: entry.run.id,
          index: idx + 1,
          label: label.length > 120 ? `${label.slice(0, 119)}…` : label,
        }
      }
      const effectivePrompt = entry.hostedQueuedPrompt?.prompt
        ?? (isPreCompactOnly && autoCompactDraftHint?.runId === entry.run.id ? autoCompactDraftHint.prompt : undefined)
        ?? (isPreCompactOnly || isPostCompactOnly ? '' : entry.run.prompt)
      const raw = (effectivePrompt || '').replace(/\s+/g, ' ').trim()
      const snippet = raw.length > 120 ? `${raw.slice(0, 119)}…` : raw
      return {
        id: entry.run.id,
        index: idx + 1,
        label: snippet || (
          isPostCompactOnly
            ? '超阈值自动压缩'
            : isPreCompactOnly
              ? (isThresholdPreAutoCompactRun(entry.run) ? '超阈值自动压缩' : '冷启动预压缩')
              : ((entry.run.attachments?.length || entry.run.references?.length) ? '（附件消息）' : `第 ${idx + 1} 轮`)
        ),
      }
    }),
    [autoCompactDraftHint, displayEntries],
  )

  const handleEventsChanged = useCallback(() => {
    const now = Date.now()
    if (now - lastActivityAtRef.current >= 1000) {
      lastActivityAtRef.current = now
      activityNotifyRef.current?.()
    }
    pinScrollToBottom()
  }, [pinScrollToBottom])
  const pendingApprovals: AntiApprovalPrompt[] = useMemo(() => {
    const out: AntiApprovalPrompt[] = []
    const seen = new Set<string>()
    const addItem = (item?: AntiApprovalPrompt | null) => {
      if (!item || !item.id || seen.has(item.id)) return
      seen.add(item.id)
      out.push(item)
    }
    for (const item of session.pending_approvals ?? []) {
      addItem(item)
    }
    if (current) {
      addItem(live.data?.approval ?? null)
      addItem(current.approval ?? null)
    }
    return out
  }, [session.pending_approvals, current, live.data?.approval])
  const [approvalQueueIndex, setApprovalQueueIndex] = useState(0)
  useEffect(() => {
    if (pendingApprovals.length === 0) {
      setApprovalQueueIndex(0)
    } else if (approvalQueueIndex >= pendingApprovals.length) {
      setApprovalQueueIndex(pendingApprovals.length - 1)
    }
  }, [pendingApprovals.length, approvalQueueIndex])
  const clampedApprovalIndex = pendingApprovals.length > 0
    ? Math.min(approvalQueueIndex, pendingApprovals.length - 1)
    : 0
  const activeApproval: AntiApprovalPrompt | null = pendingApprovals[clampedApprovalIndex] ?? null
  const activeApprovalId = activeApproval?.id ?? null
  const isActiveQuestion = Boolean(activeApproval && activeApproval.prompt_type === 'question')
  const [replyingQuestion, setReplyingQuestion] = useState(false)
  const [approvalCollapsed, setApprovalCollapsed] = useState(false)
  const approvalDockRef = useRef<HTMLElement>(null)
  useEffect(() => {
    setApprovalCollapsed(false)
  }, [activeApprovalId])
  const canForceStop = Boolean(current && forceStopEligible && stoppingRunId === current.id)
  const canNativeSteer = Boolean(current && supportsSteering !== false && !canForceStop && !activeApprovalId && !isAnyCompactRun(current))
  const createSubmission = useCallback((rawPrompt: string, itemAttachments: PasteAttachment[]): Submission => {
    const effectivePermission = mode === 'plan' ? 'approval-required' : activePolicy.permissionMode
    return {
      ...buildRunInputs(rawPrompt, itemAttachments),
      model,
      effort,
      mode,
      permission_mode: effectivePermission,
      ...(isOrchestratorSelected && selectedOrchPreset ? {
        orchestrator_planner: selectedOrchPreset.planner ?? null,
        orchestrator_executor: selectedOrchPreset.executor ?? null,
      } : {}),
      operation: globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`,
    }
  }, [activePolicy.permissionMode, effort, isOrchestratorSelected, mode, model, selectedOrchPreset])
  const switchAndRetry = useMutation({
    mutationFn: async (targetProfileId: string) => {
      const updatedProfiles = await antiApi.switchProfile(targetProfileId)
      cache.setQueryData(['agy-profiles'], updatedProfiles)
      const fromPendingDraft = Boolean(lastRateLimitedInput)
      const lastRateRun = !lastRateLimitedInput ? [...runs].reverse().find(r => r.status === 'rate_limited') : undefined
      const baseBody = lastRateLimitedInput ?? (lastRateRun
        ? createSubmission(
            lastRateRun.prompt,
            toUserAttachments(lastRateRun.id, lastRateRun.attachments, lastRateRun.references),
          )
        : null)
      if (!baseBody) return { run: null as Run | null, fromPendingDraft, switched: true }
      const retryBody: Submission = {
        ...baseBody,
        operation: globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(36).slice(2)}`,
      }
      try {
        const run = await antiApi.submitRun(sid, retryBody)
        return { run, fromPendingDraft, switched: true }
      } catch (err) {
        // Profile already switched: refresh profile-scoped caches before surfacing submit error.
        void cache.invalidateQueries({ queryKey: ['agy-profiles'], exact: true })
        void cache.invalidateQueries({ queryKey: ['anti-daemon-status'] })
        void cache.invalidateQueries({ queryKey: ['anti-models'] })
        void cache.invalidateQueries({ queryKey: ['anti-commands'] })
        void cache.invalidateQueries({ queryKey: ['anti-workers'] })
        throw err
      }
    },
    onSuccess: ({ run, fromPendingDraft }, targetProfileId) => {
      setLastRateLimitedInput(null)
      setRateLimitDismissed(false)
      send.reset()
      if (run) {
        cache.setQueryData<Run[]>(key, old => [...(old ?? []).filter(row => row.id !== run.id), run])
        // Only clear composer draft when retrying the composer's own rate-limited submission;
        // retrying a historical rate-limited run must never wipe an unrelated unsent draft.
        if (fromPendingDraft) {
          useDraftStore.getState().clearDraft(draftKey)
        }
      }
      void cache.invalidateQueries({ queryKey: ['agy-profiles'], exact: true })
      void cache.invalidateQueries({ queryKey: ['anti-daemon-status'] })
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
      void cache.invalidateQueries({ queryKey: key })
      void cache.invalidateQueries({ queryKey: ['anti-models'] })
      void cache.invalidateQueries({ queryKey: ['anti-commands'] })
      void cache.invalidateQueries({ queryKey: ['anti-workers'] })
      const targetName = profilesData?.profiles.find(p => p.id === targetProfileId)?.name ?? targetProfileId
      toast.success(`已切换至「${targetName}」并沿用当前上下文重试`)
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '切换账号重试失败，请稍后重试'))
      switchAndRetry.reset()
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
  const lastRun = runs.at(-1)
  const lastRunId = lastRun?.id ?? null
  useEffect(() => {
    if (lastRun?.status === 'rate_limited') setRateLimitDismissed(false)
  }, [lastRunId, lastRun?.status])
  const isRateLimited = (send.error instanceof HttpError && send.error.status === 429)
    || (!current && lastRun?.status === 'rate_limited')
  const currentRateLimitProfile = isRateLimited
    ? profilesData?.profiles?.find(p => p.id === effectiveProfileId)
    : undefined
  const fallbackProfile = isRateLimited ? pickBestFallbackProfile(profilesData, effectiveProfileId) : null
  const rateLimitResetHint = isRateLimited ? formatRateLimitResetHint(currentRateLimitProfile) : null
  const grants = session.grants ?? []
  const submit = () => {
    const isRetryingPending = Boolean(pending && send.isError)
    const draftState = useDraftStore.getState()
    const currentPrompt = draftState.texts[draftKey] ?? ''
    const currentAttachments = draftState.attachments[draftKey] ?? EMPTY_ATTACHMENTS
    const trimmedPrompt = currentPrompt.trim()
    if (current || send.isPending || replyingQuestion || !history.isSuccess) return
    if (!isRetryingPending && !trimmedPrompt && !currentAttachments.length) return
    if (!isRetryingPending && isActiveQuestion) {
      void replyToQuestionFromComposer()
      return
    }
    const nextPending: PendingSubmission = isRetryingPending && pending
      ? pending
      : {
          body: createSubmission(currentPrompt, currentAttachments),
          rawPrompt: currentPrompt,
          rawAttachments: currentAttachments,
          fromDraft: true,
        }
    if (!isRetryingPending) {
      useDraftStore.getState().clearDraftIfMatch(draftKey, currentPrompt, currentAttachments)
    }
    pendingCancelRequestedRef.current = false
    setPendingCancelling(false)
    setRateLimitDismissed(false)
    send.reset()
    cancel.reset()
    resetAcp.reset()
    followTail()
    setPending(nextPending)
    send.mutate(nextPending.body)
  }
  const buildQueuePayload = useCallback((rawPrompt: string, itemAttachments: PasteAttachment[]): AntiQueueEnqueueSubmission => {
    const { operation: _ignored, ...rest } = createSubmission(rawPrompt, itemAttachments)
    return rest
  }, [createSubmission])
  const appendOptimisticQueueItem = useCallback((optimisticId: string, payload: AntiQueueEnqueueSubmission) => {
    const optimisticItem: AntiQueuedPromptItem = {
      id: optimisticId,
      session_id: sid,
      position: 0,
      prompt: payload.prompt,
      model: payload.model ?? null,
      effort: payload.effort ?? null,
      mode: payload.mode ?? 'accept-edits',
      permission_mode: payload.permission_mode ?? 'full-access',
      references: payload.references ?? [],
      attachments: payload.attachments ?? [],
      created_at: new Date().toISOString(),
    }
    cache.setQueryData<AntiQueueState>(queueKey, old => {
      const prevItems = Array.isArray(old?.items) ? old.items : []
      return {
        items: [...prevItems, { ...optimisticItem, position: prevItems.length }],
        paused: old?.paused ?? false,
        pause_reason: old?.pause_reason ?? null,
      }
    })
  }, [cache, sid])
  const enqueue = useMutation({
    mutationFn: ({ payload }: {
      payload: AntiQueueEnqueueSubmission
      rawPrompt: string
      rawAttachments: PasteAttachment[]
      optimisticId?: string
      restoreOnError?: boolean
      silent?: boolean
    }) => antiApi.enqueuePrompt(sid, payload),
    onSuccess: (updated, vars) => {
      cache.setQueryData<AntiQueueState>(queueKey, updated)
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
      if (!vars.silent) {
        toast.info('已加入待发队列，本轮完成后自动发送')
      }
    },
    onError: (error, vars) => {
      if (vars.optimisticId) {
        cache.setQueryData<AntiQueueState>(queueKey, old => {
          if (!old || !Array.isArray(old.items)) return old
          return { ...old, items: old.items.filter(item => item.id !== vars.optimisticId) }
        })
      }
      if (vars.restoreOnError !== false) {
        restoreDraftIfEmpty(vars.rawPrompt, vars.rawAttachments)
      }
      toast.error(extractErrorMessage(error, '加入待发队列失败'))
      enqueue.reset()
    },
  })
  const removeQueued = useMutation({
    mutationFn: (qid: string) => antiApi.removeQueuedPrompt(sid, qid),
    onSuccess: updated => {
      cache.setQueryData<AntiQueueState>(queueKey, updated)
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
    },
    onError: error => {
      if (!(error instanceof HttpError && error.status === 404)) {
        toast.error(extractErrorMessage(error, '移除排队消息失败'))
      }
      removeQueued.reset()
    },
  })
  const clearQueue = useMutation({
    mutationFn: () => antiApi.clearQueue(sid),
    onSuccess: updated => {
      setPendingEditItem(null)
      cache.setQueryData<AntiQueueState>(queueKey, updated)
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '清空队列失败'))
      clearQueue.reset()
    },
  })
  const clearQueueConfirmRef = useRef(false)
  const confirmClearQueue = async () => {
    if (clearQueue.isPending || clearQueueConfirmRef.current) return
    clearQueueConfirmRef.current = true
    try {
      const ok = await dialog.confirm(
        '清空待发队列？',
        `将移除队列中的全部 ${queueItems.length} 条待发消息，清空后无法恢复。`,
        { confirmText: '清空队列', tone: 'danger' },
      )
      if (ok) clearQueue.mutate()
    } finally {
      clearQueueConfirmRef.current = false
    }
  }
  const moveQueued = useMutation({
    mutationFn: ({ qid, direction }: { qid: string; direction: 'up' | 'down' | 'top' }) =>
      antiApi.moveQueuedPrompt(sid, qid, direction),
    onSuccess: updated => {
      cache.setQueryData<AntiQueueState>(queueKey, updated)
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '调整队列顺序失败'))
      moveQueued.reset()
    },
  })
  const steerQueued = useMutation({
    mutationFn: (qid: string) => antiApi.steerQueuedPrompt(sid, qid),
    onSuccess: res => {
      if (res.run) {
        cache.setQueryData<Run[]>(key, old => old?.map(row => row.id === res.run.id ? res.run : row))
        void cache.invalidateQueries({ queryKey: ['anti-live', sid, res.run.id] })
      }
      cache.setQueryData<AntiQueueState>(queueKey, res.queue)
      void cache.invalidateQueries({ queryKey: key })
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
      toast.success('已将该排队消息作为插话发出')
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '排队消息插话失败'))
      steerQueued.reset()
    },
  })
  const dispatchQueued = useMutation({
    mutationFn: (qid?: string) => antiApi.dispatchQueuedPrompt(sid, qid),
    onSuccess: res => {
      followTail()
      if (res.run) {
        cache.setQueryData<Run[]>(key, old => [...(old ?? []).filter(row => row.id !== res.run.id), res.run])
      }
      cache.setQueryData<AntiQueueState>(queueKey, res.queue)
      void cache.invalidateQueries({ queryKey: key })
      void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
    },
    onError: error => {
      toast.error(extractErrorMessage(error, '立即发送排队消息失败'))
      dispatchQueued.reset()
    },
  })
  const steer = useMutation({
    mutationFn: ({ rid, body }: {
      rid: string
      body: AntiSteerSubmission
      rawPrompt: string
      rawAttachments: PasteAttachment[]
      successMessage?: string
    }) => antiApi.steerRun(sid, rid, body),
    onSuccess: (updated, { rid, successMessage }) => {
      cache.setQueryData<Run[]>(key, old => old?.map(row => row.id === updated.id ? updated : row))
      void cache.invalidateQueries({ queryKey: ['anti-live', sid, rid] })
      void cache.invalidateQueries({ queryKey: key })
      toast.success(successMessage ?? '已向当前任务发送插话纠偏')
    },
    onError: (error, vars) => {
      if (error instanceof HttpError && error.status === 409) {
        if (vars.rawPrompt.trim() || vars.rawAttachments.length > 0) {
          const payload = buildQueuePayload(vars.rawPrompt, vars.rawAttachments)
          const optimisticId = `optimistic-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`
          appendOptimisticQueueItem(optimisticId, payload)
          enqueue.mutate(
            {
              payload,
              rawPrompt: vars.rawPrompt,
              rawAttachments: vars.rawAttachments,
              optimisticId,
              silent: true,
            },
            {
              onSuccess: () => {
                toast.info('当前任务暂无法实时插话，已加入待发队列')
              },
            },
          )
        } else {
          toast.info('当前任务暂无法实时插话，已加入待发队列')
        }
      } else {
        restoreDraftIfEmpty(vars.rawPrompt, vars.rawAttachments)
        toast.error(extractErrorMessage(error, '插话纠偏失败'))
      }
      steer.reset()
    },
  })
  const queueCurrentInput = () => {
    if (!current || enqueue.isPending || send.isPending || !history.isSuccess) return
    const draftState = useDraftStore.getState()
    const currentPrompt = draftState.texts[draftKey] ?? ''
    const currentAttachments = draftState.attachments[draftKey] ?? EMPTY_ATTACHMENTS
    const trimmed = currentPrompt.trim()
    if (!trimmed && !currentAttachments.length) return
    const payload = buildQueuePayload(currentPrompt, currentAttachments)
    const optimisticId = `optimistic-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`
    useDraftStore.getState().clearDraftIfMatch(draftKey, currentPrompt, currentAttachments)
    appendOptimisticQueueItem(optimisticId, payload)
    enqueue.mutate({
      payload,
      rawPrompt: currentPrompt,
      rawAttachments: currentAttachments,
      optimisticId,
    })
  }
  const steerCurrentInput = () => {
    if (!current || !canNativeSteer || steer.isPending || send.isPending || !history.isSuccess) return
    const draftState = useDraftStore.getState()
    const currentPrompt = draftState.texts[draftKey] ?? ''
    const currentAttachments = draftState.attachments[draftKey] ?? EMPTY_ATTACHMENTS
    const trimmed = currentPrompt.trim()
    if (!trimmed && !currentAttachments.length) return
    const body = buildRunInputs(currentPrompt, currentAttachments)
    useDraftStore.getState().clearDraftIfMatch(draftKey, currentPrompt, currentAttachments)
    steer.mutate({
      rid: current.id,
      body,
      rawPrompt: currentPrompt,
      rawAttachments: currentAttachments,
    })
  }
  const replyToQuestionFromComposer = async () => {
    if (
      !activeApproval
      || activeApproval.prompt_type !== 'question'
      || replyingQuestion
      || approve.isPending
      || steer.isPending
      || enqueue.isPending
      || send.isPending
      || !history.isSuccess
    ) return
    const draftState = useDraftStore.getState()
    const rawPrompt = draftState.texts[draftKey] ?? ''
    const rawAttachments = draftState.attachments[draftKey] ?? EMPTY_ATTACHMENTS
    const trimmed = rawPrompt.trim()
    if (!trimmed && !rawAttachments.length) return
    const targetApprovalId = activeApproval.id
    const targetRunId = current?.id ?? null
    useDraftStore.getState().clearDraftIfMatch(draftKey, rawPrompt, rawAttachments)
    setReplyingQuestion(true)
    try {
      let runStillActive = Boolean(targetRunId)
      try {
        const res = await approve.mutateAsync({
          rid: targetRunId,
          approval_id: targetApprovalId,
          decision: 'cancel',
        })
        if (res.kind === 'run' && !active(res.run)) {
          runStillActive = false
        }
      } catch (err) {
        if (!(err instanceof HttpError && err.status === 409)) {
          restoreDraftIfEmpty(rawPrompt, rawAttachments)
          return
        }
        // Re-check whether the run is still active after 409 (the turn may have already ended).
        try {
          const latestRun = targetRunId ? await antiApi.run(sid, targetRunId) : null
          runStillActive = Boolean(latestRun && active(latestRun))
        } catch {
          runStillActive = false
        }
      }
      if (runStillActive && targetRunId) {
        if (supportsSteering !== false && !canForceStop) {
          steer.mutate({
            rid: targetRunId,
            body: buildRunInputs(rawPrompt, rawAttachments),
            rawPrompt,
            rawAttachments,
            successMessage: '已跳过预设选项并发送自定义回答',
          })
        } else {
          const payload = buildQueuePayload(rawPrompt, rawAttachments)
          const optimisticId = `optimistic-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`
          appendOptimisticQueueItem(optimisticId, payload)
          enqueue.mutate({
            payload,
            rawPrompt,
            rawAttachments,
            optimisticId,
          })
        }
      } else {
        const body = createSubmission(rawPrompt, rawAttachments)
        pendingCancelRequestedRef.current = false
        setPendingCancelling(false)
        setRateLimitDismissed(false)
        send.reset()
        cancel.reset()
        resetAcp.reset()
        followTail()
        setPending({ body, rawPrompt, rawAttachments, fromDraft: true })
        send.mutate(body)
      }
    } finally {
      setReplyingQuestion(false)
    }
  }
  const applyEditQueuedItem = async (item: AntiQueuedPromptItem, stashCurrentDraft: boolean) => {
    if (enqueue.isPending || removeQueued.isPending) return
    const draftState = useDraftStore.getState()
    const currentPrompt = draftState.texts[draftKey] ?? ''
    const currentAttachments = draftState.attachments[draftKey] ?? EMPTY_ATTACHMENTS
    if (stashCurrentDraft && (currentPrompt.trim() || currentAttachments.length > 0)) {
      const payload = buildQueuePayload(currentPrompt, currentAttachments)
      useDraftStore.getState().clearDraftIfMatch(draftKey, currentPrompt, currentAttachments)
      await enqueue.mutateAsync({
        payload,
        rawPrompt: currentPrompt,
        rawAttachments: currentAttachments,
        restoreOnError: true,
        silent: true,
      })
    }
    try {
      await removeQueued.mutateAsync(item.id)
    } catch (error) {
      if (error instanceof HttpError && error.status === 404) {
        removeQueued.reset()
        setPendingEditItem(null)
        void cache.invalidateQueries({ queryKey: queueKey })
        void cache.invalidateQueries({ queryKey: key })
        toast.info('该排队消息已开始发送，无法再编辑')
        return
      }
      throw error
    }
    setPrompt(item.prompt)
    setAttachments(queuedItemToAttachments(item))
    setPendingEditItem(null)
    requestAnimationFrame(() => composerWrapRef.current?.querySelector('textarea')?.focus())
  }
  const handleEditQueuedItem = (item: AntiQueuedPromptItem) => {
    const draftState = useDraftStore.getState()
    const currentPrompt = draftState.texts[draftKey] ?? ''
    const currentAttachments = draftState.attachments[draftKey] ?? EMPTY_ATTACHMENTS
    if (currentPrompt.trim() || currentAttachments.length > 0) {
      setPendingEditItem(item)
    } else {
      void applyEditQueuedItem(item, false).catch(() => undefined)
    }
  }
  useEffect(() => {
    const prevId = prevActiveRunIdRef.current
    prevActiveRunIdRef.current = activeRunId
    if (prevId === undefined || prevId === activeRunId) return
    void cache.invalidateQueries({ queryKey: queueKey })
  }, [activeRunId, cache, sid])
  const queryError = history.error ?? live.error ?? null
  const queryErrorMessage = queryError ? extractErrorMessage(queryError, '状态同步失败') : null
  const showUncertainSendNotice = Boolean(pending && send.isError && !current)
  const isStoppingPending = Boolean(pending && send.isPending && !current)
  const composerStopActive = Boolean(current) || isStoppingPending
  const composerStopState: 'idle' | 'stopping' | 'force' = canForceStop
    ? 'force'
    : (cancel.isPending || pendingCancelling || (Boolean(current) && stoppingRunId === current?.id))
      ? 'stopping'
      : 'idle'
  const antiFileLinkContext = useMemo(
    () => ({ sessionId: sid, projectPath: workspace, project, engine: 'anti' as const }),
    [sid, workspace, project],
  )
  const antiTransferContext = useMemo(
    () => ({ engine: 'anti' as const, sessionId: sid, project }),
    [sid, project],
  )
  const modelDisplayById = useMemo(
    () => new Map((models.data?.items ?? []).map(item => [item.id, item.display_name])),
    [models.data?.items],
  )
  const lastRunFallbackChecklist = useMemo<AntiTaskChecklistState | null>(
    () => ((session.task_steps?.length ?? 0) > 0
      ? { steps: session.task_steps!, focus: session.task_focus ?? null }
      : null),
    [session.task_steps, session.task_focus],
  )
  const resetAcpMutate = resetAcp.mutate
  const handleGuideBlockedSubagent = useCallback((item: AntiSubagentItem) => {
    const label = item.role || item.type_name || item.conversation_id.slice(0, 8)
    const hint = item.blocked_reason
      ? `请检查并处理子代理「${label}」的阻塞状态（${item.blocked_reason}），协助其继续推进任务。`
      : `请检查并处理子代理「${label}」的等待状态，协助其继续推进任务。`
    const existing = useDraftStore.getState().texts[draftKey] ?? ''
    const nextText = existing.trim() && !existing.includes(hint)
      ? `${existing.trimEnd()}\n${hint}`
      : hint
    setPrompt(nextText)
    composerWrapRef.current?.querySelector('textarea')?.focus()
  }, [draftKey, setPrompt])
  const handleStopBackgroundSubagents = useCallback(() => {
    resetAcpMutate(true)
  }, [resetAcpMutate])
  const backgroundWatching = Boolean(session.background_watching)
  const hasActiveRun = Boolean(current)
  const liveSubagentWait = useMemo(() => {
    if (!hasActiveRun || !healthyWaitState) return null
    if (healthyWaitState.kind !== 'subagent' && healthyWaitState.kind !== 'subagent_blocked') return null
    return {
      kind: healthyWaitState.kind,
      title: healthyWaitState.title,
      detail: healthyWaitState.detail,
    }
  }, [hasActiveRun, healthyWaitState])
  const showSubagentPill = Boolean(
    backgroundWatching
    || session.subagent_state === 'working'
    || session.subagent_state === 'blocked'
    || Boolean(liveSubagentWait)
    || (hasActiveRun && activeSubagents.length > 0),
  )
  const canStopBackgroundSubagents = !hasActiveRun && (backgroundWatching || hasLiveSubagents)
  const turnSubagentProps = useMemo<AntiSubagentStripProps | null>(() => {
    if (!showSubagentPill) return null
    return {
      backgroundWatching,
      hasActiveRun,
      subagentState: session.subagent_state,
      subagentCount: session.subagent_count ?? 0,
      items: activeSubagents,
      liveWait: liveSubagentWait,
      onGuideBlocked: handleGuideBlockedSubagent,
      onStopBackground: canStopBackgroundSubagents ? handleStopBackgroundSubagents : undefined,
      stopPending: resetAcp.isPending,
    }
  }, [
    showSubagentPill,
    backgroundWatching,
    hasActiveRun,
    session.subagent_state,
    session.subagent_count,
    activeSubagents,
    liveSubagentWait,
    handleGuideBlockedSubagent,
    canStopBackgroundSubagents,
    handleStopBackgroundSubagents,
    resetAcp.isPending,
  ])
  const subagentHostRunId = showSubagentPill
    ? (current?.id ?? history.data?.[history.data.length - 1]?.id ?? null)
    : null
  const canRetryTurn = Boolean(!current && !pending && !send.isPending)
  // Keep retry handler referentially stable so React.memo(AntiTurnCard) stays intact
  // across polling/state renders (useMutation result objects change reference per render).
  const retryDepsRef = useRef({
    createSubmission,
    followTail,
    sendReset: send.reset,
    sendMutate: send.mutate,
    cancelReset: cancel.reset,
    resetAcpReset: resetAcp.reset,
  })
  retryDepsRef.current = {
    createSubmission,
    followTail,
    sendReset: send.reset,
    sendMutate: send.mutate,
    cancelReset: cancel.reset,
    resetAcpReset: resetAcp.reset,
  }
  const handleRetryTurn = useCallback((displayRun: Run) => {
    const deps = retryDepsRef.current
    const retryAttachments = toUserAttachments(displayRun.id, displayRun.attachments, displayRun.references)
    const body = deps.createSubmission(
      displayRun.prompt,
      retryAttachments,
    )
    pendingCancelRequestedRef.current = false
    setPendingCancelling(false)
    setRateLimitDismissed(false)
    deps.sendReset()
    deps.cancelReset()
    deps.resetAcpReset()
    deps.followTail()
    setPending({ body, rawPrompt: displayRun.prompt, rawAttachments: retryAttachments, fromDraft: false })
    deps.sendMutate(body)
  }, [])
  const showOptimisticPending = Boolean(
    pending && !runs.some(run => run.operation === pending.body.operation),
  )
  const pendingOperation = showOptimisticPending ? pending?.body.operation : undefined
  useLayoutEffect(() => {
    if (pendingOperation) pinScrollToBottom()
  }, [pendingOperation, pinScrollToBottom])
  const handleTurnApprovalRequested = useCallback((rid: string) => {
    void cache.invalidateQueries({ queryKey: ['anti-live', sid, rid] })
    void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
  }, [cache, sid])
  const handleTurnStreamEnded = useCallback((rid: string) => {
    void cache.invalidateQueries({ queryKey: ['anti-live', sid, rid] })
    void cache.invalidateQueries({ queryKey: ['anti-runs', sid] })
    void cache.invalidateQueries({ queryKey: ['anti-queue', sid] })
    void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
    void cache.invalidateQueries({ queryKey: ['anti-stats'] })
    void cache.invalidateQueries({ queryKey: ['anti-quota'] })
    void cache.invalidateQueries({ queryKey: queryKeys.tokenStats })
  }, [cache, sid])
  const pendingApprovalsRef = useRef(pendingApprovals)
  pendingApprovalsRef.current = pendingApprovals
  const handleJumpToApproval = useCallback((approvalId: string) => {
    const idx = pendingApprovalsRef.current.findIndex(item => item.id === approvalId)
    if (idx >= 0) setApprovalQueueIndex(idx)
    setApprovalCollapsed(false)
    setFocusApprovalNonce(n => n + 1)
    requestAnimationFrame(() => approvalDockRef.current?.focus())
  }, [])
  const composerActionsRef = useRef({
    submit,
    replyToQuestionFromComposer,
    queueCurrentInput,
    steerCurrentInput,
    onStop: () => {},
  })
  composerActionsRef.current = {
    submit,
    replyToQuestionFromComposer,
    queueCurrentInput,
    steerCurrentInput,
    onStop: () => {
      if (current) {
        if (hasLiveSubagents && !canForceStop && !cancelSubagentConfirmOpen) {
          setCancelSubagentConfirmOpen(true)
          return
        }
        setCancelSubagentConfirmOpen(false)
        cancel.mutate({ rid: current.id, force: canForceStop })
        return
      }
      if (isStoppingPending && !pendingCancelRequestedRef.current) {
        pendingCancelRequestedRef.current = true
        setPendingCancelling(true)
      }
    },
  }
  const handleComposerSubmit = useCallback(() => composerActionsRef.current.submit(), [])
  const handleComposerReplyToQuestion = useCallback(() => { void composerActionsRef.current.replyToQuestionFromComposer() }, [])
  const handleComposerQueue = useCallback(() => composerActionsRef.current.queueCurrentInput(), [])
  const handleComposerSteer = useCallback(() => composerActionsRef.current.steerCurrentInput(), [])
  const handleComposerStop = useCallback(() => composerActionsRef.current.onStop(), [])
  const hasActiveOrPending = Boolean(current || pending || compactContext.isPending)
  const hasCurrentRun = Boolean(current)
  const isCompactingNow = Boolean(
    isAnyCompactRun(current)
    || compactContext.isPending
    || (showOptimisticPending && pending && isManualCompactPrompt(pending.rawPrompt)),
  )
  useEffect(() => {
    if (!contextOpen) setCompactSettingsOpen(false)
  }, [contextOpen])
  const pendingApprovalsCount = session.pending_approvals?.length ?? 0
  const composerSubmitAccessory = useMemo(() => (
    <AgyComposerAccessory
      contextWindow={contextWindow}
      sessionLastActivityMs={sessionLastActivityMs}
      idleNowMs={idleNowMs}
      configuredIdleCompactFamily={configuredIdleCompactFamily}
      compactIdleMinutes={compactIdleMinutes}
      compactColdMinutes={compactColdMinutes}
      compactIdleMinTokens={compactIdleMinTokens}
      compactIdleAuto={compactIdleAuto}
      hasConversation={session.has_conversation}
      lastRunIsCompact={lastRunIsCompact}
      hasActiveOrPending={hasActiveOrPending}
      hasCurrentRun={hasCurrentRun}
      hasLiveSubagents={hasLiveSubagents}
      pendingApprovalsCount={pendingApprovalsCount}
      queueLength={queueItems.length}
      isCompactingNow={isCompactingNow}
      contextOpen={contextOpen}
      setContextOpen={setContextOpen}
      policyOpen={policyOpen}
      setPolicyOpen={setPolicyOpen}
      compactSettingsOpen={compactSettingsOpen}
      setCompactSettingsOpen={setCompactSettingsOpen}
      compactModelInput={compactModelInput}
      setCompactModelInput={setCompactModelInput}
      compactCacheMinutesInput={compactCacheMinutesInput}
      setCompactCacheMinutesInput={setCompactCacheMinutesInput}
      compactColdMinutesInput={compactColdMinutesInput}
      setCompactColdMinutesInput={setCompactColdMinutesInput}
      compactColdWindowInput={compactColdWindowInput}
      setCompactColdWindowInput={setCompactColdWindowInput}
      legalCompactFamilies={legalCompactFamilies}
      contextAnchorRef={contextAnchorRef}
      contextTriggerRef={contextTriggerRef}
      contextMenuRef={contextMenuRef}
      policyAnchorRef={policyAnchorRef}
      policyTriggerRef={policyTriggerRef}
      policyMenuRef={policyMenuRef}
      activePolicy={activePolicy}
      grants={grants}
      allowlistRules={allowlistRules}
      allowlistLoading={allowlistQuery.isLoading}
      saveCompactSettingsPending={saveCompactSettings.isPending}
      toggleColdAutoCompactPending={toggleColdAutoCompact.isPending}
      compactContextPending={compactContext.isPending}
      clearGrantsPending={clearGrants.isPending}
      removeAllowRulePending={removeAllowRule.isPending}
      onSaveCompactSettings={saveCompactSettings.mutate}
      onToggleColdAutoCompact={toggleColdAutoCompact.mutate}
      onCompactContext={() => compactContext.mutate()}
      onClearGrants={clearGrants.mutate}
      onRemoveAllowRule={removeAllowRule.mutate}
      setMode={setMode}
      setPermissionMode={setPermissionMode}
      persistSessionPreferences={persistSessionPreferences}
    />
  ), [
    activePolicy,
    allowlistQuery.isLoading,
    allowlistRules,
    clearGrants.isPending,
    clearGrants.mutate,
    compactCacheMinutesInput,
    compactColdMinutes,
    compactColdMinutesInput,
    compactColdWindowInput,
    compactContext.isPending,
    compactContext.mutate,
    compactIdleAuto,
    compactIdleMinTokens,
    compactIdleMinutes,
    compactModelInput,
    compactSettingsOpen,
    configuredIdleCompactFamily,
    contextOpen,
    contextWindow,
    grants,
    hasActiveOrPending,
    hasCurrentRun,
    hasLiveSubagents,
    idleNowMs,
    isCompactingNow,
    lastRunIsCompact,
    legalCompactFamilies,
    pendingApprovalsCount,
    persistSessionPreferences,
    policyOpen,
    queueItems.length,
    removeAllowRule.isPending,
    removeAllowRule.mutate,
    saveCompactSettings.isPending,
    saveCompactSettings.mutate,
    session.has_conversation,
    sessionLastActivityMs,
    setMode,
    setPermissionMode,
    toggleColdAutoCompact.isPending,
    toggleColdAutoCompact.mutate,
  ])
  const handleContinueAfterPreCompact = useCallback((queuedItem: AntiQueuedPromptItem) => {
    dispatchQueued.mutate(queuedItem.id)
  }, [dispatchQueued])
  const handleRemoveHostedQueueItem = useCallback((queuedItemId: string) => {
    removeQueued.mutate(queuedItemId)
  }, [removeQueued])
  const compactActionDepsRef = useRef({
    cancelMutate: cancel.mutate,
    compactMutate: compactContext.mutate,
    handleRetryTurn,
    canForceStop,
  })
  compactActionDepsRef.current = {
    cancelMutate: cancel.mutate,
    compactMutate: compactContext.mutate,
    handleRetryTurn,
    canForceStop,
  }
  const handleCancelCompactRun = useCallback((rid: string) => {
    const deps = compactActionDepsRef.current
    deps.cancelMutate({ rid, force: deps.canForceStop })
  }, [])
  const handleRetryCompactRun = useCallback((displayRun: Run) => {
    const deps = compactActionDepsRef.current
    const focus = extractCompactFocusInstruction(displayRun.prompt)
    if (!focus && (displayRun.operation === 'compact' || displayRun.operation?.startsWith('compact_'))) {
      deps.compactMutate()
      return
    }
    deps.handleRetryTurn(displayRun)
  }, [])
  const handleBeforeDisclosureExpand = useCallback(() => {
    virtualListRef.current?.cancelNavigation?.()
    releaseTailPin()
  }, [releaseTailPin])

  const renderAntiTurn = useCallback((entry: AntiDisplayTurnEntry, runIndex: number, meta: { isLast: boolean }) => {
    const { run, preCompact, postCompact, hostedQueuedPrompt } = entry
    if (run.__placeholder) {
      return (
        <article className="space-y-2 rounded-lg border border-dashed border-line/65 bg-bg-soft/50 p-3 opacity-85" data-anti-turn={runIndex} data-anti-placeholder="true">
          {run.prompt && (
            <div className="line-clamp-2 text-xs leading-relaxed text-ink">{run.prompt}</div>
          )}
          <div className="text-[11px] text-ink-faint">正在加载该轮执行记录…</div>
        </article>
      )
    }
    const liveRun = current?.id === run.id ? live.data : undefined
    const livePostCompact = postCompact && current?.id === postCompact.id ? (live.data ?? current) : undefined
    const displayRun = liveRun ?? run
    const rawRunModel = displayRun.effective_model || displayRun.model
    const runModelLabel = rawRunModel
      ? (modelDisplayById.get(rawRunModel) ?? rawRunModel)
      : null
    const rawPreCompactModel = preCompact ? (preCompact.effective_model || preCompact.model) : null
    const preCompactModelLabel = rawPreCompactModel
      ? (modelDisplayById.get(rawPreCompactModel) ?? rawPreCompactModel)
      : null
    const effectivePostCompactRun = livePostCompact ?? postCompact
    const rawPostCompactModel = effectivePostCompactRun ? (effectivePostCompactRun.effective_model || effectivePostCompactRun.model) : null
    const postCompactModelLabel = rawPostCompactModel
      ? (modelDisplayById.get(rawPostCompactModel) ?? rawPostCompactModel)
      : null
    return (
      <AgyTurnCard
        sid={sid}
        project={project}
        run={run}
        preCompact={preCompact}
        postCompact={postCompact}
        hostedQueuedPrompt={hostedQueuedPrompt}
        autoCompactDraftHint={autoCompactDraftHint}
        liveRun={liveRun}
        livePostCompact={livePostCompact}
        runIndex={runIndex}
        runModelLabel={runModelLabel}
        preCompactModelLabel={preCompactModelLabel}
        postCompactModelLabel={postCompactModelLabel}
        fontScale={fontScale}
        messageFontStyle={messageFontStyle}
        antiFileLinkContext={antiFileLinkContext}
        antiTransferContext={antiTransferContext}
        fallbackChecklist={meta.isLast ? lastRunFallbackChecklist : null}
        subagentPill={run.id === subagentHostRunId ? turnSubagentProps : null}
        canRetryTurn={canRetryTurn}
        continuePending={dispatchQueued.isPending || removeQueued.isPending}
        cancelPending={cancel.isPending}
        contextUsedHint={contextWindow?.used ?? session.context_used ?? null}
        onRetryTurn={handleRetryTurn}
        onRetryCompactRun={handleRetryCompactRun}
        onCancelCompactRun={handleCancelCompactRun}
        onContinueAfterPreCompact={handleContinueAfterPreCompact}
        onRemoveHostedQueueItem={handleRemoveHostedQueueItem}
        onEventsChanged={handleEventsChanged}
        onTurnApprovalRequested={handleTurnApprovalRequested}
        onTurnStreamEnded={handleTurnStreamEnded}
        onWaitStateChange={setHealthyWaitState}
        onContextChange={setLiveContext}
        onBeforeExpand={handleBeforeDisclosureExpand}
        onJumpToApproval={handleJumpToApproval}
      />
    )
  }, [
    antiFileLinkContext,
    antiTransferContext,
    autoCompactDraftHint,
    cancel.isPending,
    canRetryTurn,
    contextWindow?.used,
    current,
    dispatchQueued.isPending,
    fontScale,
    handleBeforeDisclosureExpand,
    handleCancelCompactRun,
    handleContinueAfterPreCompact,
    handleEventsChanged,
    handleJumpToApproval,
    handleRemoveHostedQueueItem,
    handleRetryCompactRun,
    handleRetryTurn,
    handleTurnApprovalRequested,
    handleTurnStreamEnded,
    lastRunFallbackChecklist,
    live.data,
    messageFontStyle,
    modelDisplayById,
    project,
    removeQueued.isPending,
    session.context_used,
    sid,
    subagentHostRunId,
    turnSubagentProps,
  ])

  return <>
    {headerActions && createPortal(<>
      <AntiModelSelector
        families={families}
        selectedFamilyKey={family?.key}
        effort={effort}
        effortOptions={effortOptions}
        isOrchestrator={isOrchestratorSelected}
        disabled={Boolean(current || pending) || models.isPending}
        title={models.error ? '模型列表加载失败' : undefined}
        onSelectFamily={handleSelectFamily}
        onSelectEffort={handleSelectEffort}
        onOpenOrchestratorSettings={onOpenOrchestratorSettings}
      />
      {models.error && <button type="button" className="ga-btn-icon h-[35px] w-[35px] rounded-[9px]" title="重试加载模型" aria-label="重试加载模型" onClick={() => void models.refetch()}><RotateCw size={16} aria-hidden="true" /></button>}
    </>, headerActions)}
    <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
      <ConversationCollapseProvider key={sid} onAfterCollapse={collapseToLatest}>
        <ChatUtilityDock fileTransfer={{
        canInsert: !current && !pending && !send.isPending && transferCount < 8,
        insertDisabledReason: transferCount >= 8
          ? '单次最多引用 8 个中转箱文件，请先移除部分后再添加'
          : (current || pending || send.isPending)
            ? '任务运行或提交中，暂不可插入中转文件'
            : undefined,
        source: { engine: 'anti', sessionId: sid, ...(project ? { project } : {}) },
        onInsert: (file: TransferredFile) => {
          const currentDraft = useDraftStore.getState().attachments[draftKey] ?? []
          if (currentDraft.some(item => item.path === file.path)) return
          const currentTransferCount = currentDraft.filter(item => item.file_id.startsWith(TRANSFER_PREFIX)).length
          if (currentTransferCount >= 8) {
            toast.warning('单次最多引用 8 个中转箱文件，请先移除部分后再添加')
            return
          }
          useDraftStore.getState().setAttachments(draftKey, [...currentDraft, {
            file_id: `${TRANSFER_PREFIX}${file.id}`,
            url: '',
            path: file.path,
            name: file.name,
            size: file.size,
            mime: guessTransferMime(file.name),
            source: 'local_ref',
          }])
        },
      }}>
        {displayEntries.length > 0 && (
          <TranscriptUtilityRail
            railRef={utilityRailRef}
            className="pointer-events-auto hidden min-h-0 w-14 flex-1 flex-col items-center gap-2 sm:flex"
            onPointerDown={(event) => focusChatScrollFromUtilityRail(event, transcript.current)}
            minimap={displayEntries.length > 1 ? (
              <ConversationTurnMinimap
                items={minimapTurns}
                activeIndex={activeTurn >= 0 ? activeTurn : (stuckBottom ? Math.max(0, displayEntries.length - 1) : 0)}
                onSelect={(index) => {
                  jumpToTurnIndex(index)
                  ensureAntiRangeLoaded(index, index)
                }}
              />
            ) : null}
            navDock={(
              <TranscriptNavDock
                stuckBottom={stuckBottom}
                canPrev={activeTurn > 0}
                canNext={activeTurn >= 0 && activeTurn < displayEntries.length - 1}
                unread={unreadRuns}
                onJumpToBottom={jumpToBottom}
                onPrev={() => jumpToTurn(-1)}
                onNext={() => jumpToTurn(1)}
              />
            )}
          />
        )}
      </ChatUtilityDock>
      <ConversationCollapseControl />
      <div ref={transcript} tabIndex={-1} className={clsx(chatTranscriptClass, '[contain:layout_style]')} data-anti-chat-scroll data-chat-scope>
        {!history.data?.length && !showOptimisticPending && !compactContext.isPending && !history.error && <div className="flex h-full flex-col items-center justify-center gap-3 p-4 text-center text-sm text-ink-faint">
          <AntiIcon className="h-11 w-11 text-accent" />
          {history.isPending ? '正在加载 Agy 会话…' : '想让 Agy 为这个项目做什么？'}
        </div>}
        {displayEntries.length > 0 && (
          <VirtualMessageList
            key={sid}
            ref={virtualListRef}
            items={displayEntries}
            scrollRef={transcript}
            pinnedToBottom={stuckBottom}
            virtualizationThreshold={24}
            minVirtualizeItems={6}
            rowGap="0.75rem"
            pinnedKeys={pinnedRunKeys}
            cacheScope={`anti:${sid}`}
            itemKey={antiDisplayEntryKey}
            estimateSize={estimateAntiDisplayEntrySize}
            renderItem={renderAntiTurn}
            onVisibleRangeChange={(range) => ensureAntiRangeLoaded(range.start, range.end)}
          />
        )}
        {compactContext.isPending && !current && (
          <div className={displayEntries.length > 0 ? 'mt-3' : undefined}>
            <article className="space-y-1.5" data-anti-turn={displayEntries.length} data-anti-pending-turn="true">
              <div
                data-anti-compact-card="optimistic"
                data-anti-compact-state="active"
                className="w-full rounded-xl border border-accent/35 bg-accent-soft/20 px-3.5 py-2.5 text-xs text-ink"
              >
                <div className="flex items-center gap-2 font-medium">
                  <Minimize2 size={13} className="shrink-0 animate-pulse text-accent" aria-hidden="true" />
                  <span>正在发起上下文压缩…</span>
                  <span className="rounded bg-bg-panel/85 px-1.5 py-0.5 font-mono text-[10px] leading-none text-ink-faint">
                    手动按钮
                  </span>
                </div>
                <p className="mt-1 text-[11px] text-ink-faint">
                  压缩过程无流式正文输出，大上下文通常需 30–120 秒
                </p>
              </div>
            </article>
          </div>
        )}
        {showOptimisticPending && pending && (
          <div className={displayEntries.length > 0 ? 'mt-3' : undefined}>
            {isManualCompactPrompt(pending.rawPrompt) ? (
              <article
                className="space-y-1.5"
                key={`pending-${pending.body.operation}`}
                data-anti-turn={displayEntries.length}
                data-anti-pending-turn="true"
              >
                <div
                  data-anti-compact-card="optimistic"
                  data-anti-compact-state={send.isError ? 'error' : 'active'}
                  className={clsx(
                    'w-full rounded-xl border px-3.5 py-2.5 text-xs text-ink',
                    send.isError
                      ? 'border-status-warning-line/70 bg-status-warning-soft/45'
                      : 'border-accent/35 bg-accent-soft/20',
                  )}
                >
                  <div className="flex items-center gap-2 font-medium">
                    <Minimize2 size={13} className={clsx('shrink-0 text-accent', !send.isError && 'animate-pulse')} aria-hidden="true" />
                    <span>
                      {send.isError
                        ? '压缩请求状态未确认'
                        : pendingCancelling
                          ? '正在取消本次压缩…'
                          : '正在发起上下文压缩…'}
                    </span>
                    <span className="rounded bg-bg-panel/85 px-1.5 py-0.5 font-mono text-[10px] leading-none text-ink-faint">
                      /compact
                    </span>
                  </div>
                  {extractCompactFocusInstruction(pending.rawPrompt) && (
                    <p data-anti-compact-focus className="mt-1 text-[11px] text-ink-muted">
                      聚焦要求：{extractCompactFocusInstruction(pending.rawPrompt)}
                    </p>
                  )}
                  {!send.isError && (
                    <p className="mt-1 text-[11px] text-ink-faint">
                      压缩过程无流式正文输出，大上下文通常需 30–120 秒
                    </p>
                  )}
                </div>
              </article>
            ) : (
            <article
              className="space-y-2"
              key={`pending-${pending.body.operation}`}
              data-anti-turn={displayEntries.length}
              data-anti-pending-turn="true"
            >
              {(pending.rawPrompt || pending.rawAttachments.length > 0) && (
                <div className="flex justify-start">
                  <div className="max-w-[80%] flex items-end gap-1.5">
                    <div className="min-w-0 flex flex-col items-start gap-2">
                      {pending.rawAttachments.length > 0 && <UserAttachments atts={pending.rawAttachments} />}
                      {pending.rawPrompt && (
                        <div
                          data-chat-box
                          className={`min-w-0 max-w-full rounded-lg px-3.5 py-2.5 leading-7 shadow-[0_2px_6px_rgba(45,34,22,0.16)] ${bubbleTone('user').surfaceClass}`}
                          style={messageFontStyle}
                        >
                          <UserPromptContent content={pending.rawPrompt} fontScalePercent={chatFontPercent(fontScale)} />
                        </div>
                      )}
                    </div>
                    <span className="mb-1 shrink-0 select-none whitespace-nowrap text-[10px] leading-none text-ink-faint">
                      {send.isError ? '发送状态未确认' : '发送中…'}
                    </span>
                  </div>
                </div>
              )}
              {!send.isError && (
                <div className="flex justify-start">
                  <div className="max-w-full min-w-0 w-full flex flex-col items-start gap-1.5">
                    <div
                      data-chat-box
                      className={clsx(
                        'w-full min-w-0 max-w-full relative rounded-lg px-3.5 py-3 shadow-[0_2px_6px_rgba(45,34,22,0.13)]',
                        bubbleTone('assistant').surfaceClass,
                      )}
                    >
                      <div className="mb-1.5 flex items-center gap-1.5 text-[11px] font-semibold text-accent">
                        <AntiIcon className="h-3.5 w-3.5 shrink-0" />
                        <span>Agy</span>
                      </div>
                      <div className="flex items-center gap-2 text-xs text-ink-muted">
                        <span aria-hidden="true" className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-accent" />
                        <span>{pendingCancelling ? '正在取消本次发送…' : '正在提交并启动任务…'}</span>
                      </div>
                    </div>
                  </div>
                </div>
              )}
            </article>
            )}
          </div>
        )}
      </div>
      </ConversationCollapseProvider>
      <AntiDockTray
        sessionId={sid}
        className="sm:mr-[76px]"
      hasActiveRun={Boolean(current)}
      onLayoutChange={pinScrollToBottom}
      approval={activeApproval}
      approvalQueueCount={pendingApprovals.length}
      approvalQueueIndex={clampedApprovalIndex}
      onSelectApprovalIndex={setApprovalQueueIndex}
      approvalPending={approve.isPending}
      approvalCollapsed={approvalCollapsed}
      onToggleApprovalCollapsed={() => setApprovalCollapsed(prev => !prev)}
      onDecideApproval={(decision, optionId, persist) => {
        if (!activeApproval) return
        approve.mutate({
          rid: current?.id ?? null,
          approval_id: activeApproval.id,
          decision,
          ...(optionId ? { option_id: optionId } : {}),
          ...(persist ? { persist: true } : {}),
        })
      }}
      approvalDockRef={approvalDockRef}
      focusApprovalNonce={focusApprovalNonce}
      queueItems={dockQueueItems}
      queuePaused={dockQueuePaused}
      queuePauseReason={dockQueueItems.length > 0 ? queuePauseReason : null}
      canNativeSteer={canNativeSteer}
      queueSubagentWaiting={
        (session.background_watching || hasLiveSubagents)
          ? {
              state: session.subagent_state === 'blocked' ? 'blocked' : 'working',
              count: Math.max(session.subagent_count ?? 0, activeSubagents.length),
            }
          : null
      }
      queueBusy={enqueue.isPending || removeQueued.isPending || clearQueue.isPending || moveQueued.isPending}
      steerPending={steerQueued.isPending}
      dispatchPending={dispatchQueued.isPending}
      pendingEditItem={pendingEditItem}
      onClearQueue={() => { void confirmClearQueue() }}
      onMoveQueueItem={(qid, direction) => moveQueued.mutate({ qid, direction })}
      onSteerQueueItem={(item) => steerQueued.mutate(item.id)}
      onDispatchQueueItem={(item) => dispatchQueued.mutate(item.id)}
      onEditQueueItem={handleEditQueuedItem}
      onRemoveQueueItem={(qid) => removeQueued.mutate(qid)}
      onConfirmEditStashDraft={() => {
        if (pendingEditItem) void applyEditQueuedItem(pendingEditItem, true).catch(() => undefined)
      }}
      onConfirmEditOverwriteDraft={() => {
        if (pendingEditItem) void applyEditQueuedItem(pendingEditItem, false).catch(() => undefined)
      }}
      onCancelPendingEdit={() => setPendingEditItem(null)}
    />
      </div>
    <div ref={composerWrapRef}>
      <ChatComposerFrame>
        <AgyComposerBanners
          current={current}
          activeApprovalId={activeApprovalId}
          healthyWaitState={healthyWaitState}
          hasWorkingSubagents={hasWorkingSubagents}
          lastActivityAtRef={lastActivityAtRef}
          activityNotifyRef={activityNotifyRef}
          canForceStop={canForceStop}
          recoveryDismissed={recoveryDismissed}
          showUncertainSendNotice={showUncertainSendNotice}
          isRateLimited={isRateLimited}
          rateLimitDismissed={rateLimitDismissed}
          queryErrorMessage={queryErrorMessage}
          dismissedQueryError={dismissedQueryError}
          cancelSubagentConfirmOpen={cancelSubagentConfirmOpen}
          subagentCount={Math.max(session.subagent_count ?? 0, activeSubagents.length)}
          sendPending={send.isPending}
          cancelPending={cancel.isPending}
          cancelForce={Boolean(cancel.variables?.force)}
          resetAcpPending={resetAcp.isPending}
          switchAndRetryPending={switchAndRetry.isPending}
          fallbackProfile={fallbackProfile}
          rateLimitResetHint={rateLimitResetHint}
          onConfirmStopSubagents={() => {
            if (!current) return
            setCancelSubagentConfirmOpen(false)
            cancel.mutate({ rid: current.id, force: false })
          }}
          onCancelStopSubagents={() => setCancelSubagentConfirmOpen(false)}
          onRetryUncertain={submit}
          onAbandonUncertain={() => {
            const abandoned = pendingRef.current
            setPending(undefined)
            send.reset()
            if (abandoned?.fromDraft) {
              restoreDraftIfEmpty(abandoned.rawPrompt, abandoned.rawAttachments)
            }
          }}
          onForceCancel={() => { if (current) cancel.mutate({ rid: current.id, force: true }) }}
          onForceResetAcp={() => resetAcp.mutate(true)}
          onDismissRecovery={() => setRecoveryDismissed(true)}
          onSwitchAndRetry={(targetProfileId) => switchAndRetry.mutate(targetProfileId)}
          onOpenProfiles={onOpenProfiles}
          onDismissRateLimit={() => { setRateLimitDismissed(true); send.reset() }}
          onRetryQueries={() => {
            void history.refetch()
            if (current) void live.refetch()
          }}
          onDismissQueryError={(msg) => setDismissedQueryError(msg)}
        />
        <AgyComposerInput
          draftKey={draftKey}
          effectiveProfileId={effectiveProfileId}
          hasConversation={Boolean(session.has_conversation)}
          composerWrapRef={composerWrapRef}
          hasCurrent={Boolean(current)}
          hasPending={Boolean(pending)}
          isCompacting={isCompactingNow}
          isActiveQuestion={isActiveQuestion}
          activeApprovalId={activeApprovalId}
          canNativeSteer={canNativeSteer}
          historyIsSuccess={history.isSuccess}
          sendIsPending={send.isPending}
          sendIsError={send.isError}
          replyingQuestion={replyingQuestion}
          approveIsPending={approve.isPending}
          steerIsPending={steer.isPending}
          enqueueIsPending={enqueue.isPending}
          hasLiveSubagents={hasLiveSubagents}
          canForceStop={canForceStop}
          composerStopActive={composerStopActive}
          composerStopState={composerStopState}
          isStoppingPending={isStoppingPending}
          pendingCancelling={pendingCancelling}
          cancelIsPending={cancel.isPending}
          cancelForce={Boolean(cancel.variables?.force)}
          onSubmit={handleComposerSubmit}
          onReplyToQuestion={handleComposerReplyToQuestion}
          onQueueCurrentInput={handleComposerQueue}
          onSteerCurrentInput={handleComposerSteer}
          onStop={handleComposerStop}
          submitAccessory={composerSubmitAccessory}
        />
      </ChatComposerFrame>
    </div>
  </div>
  </>
})
