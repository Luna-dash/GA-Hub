import { Fragment, memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type MutableRefObject, type ReactNode, type RefObject } from 'react'
import { createPortal } from 'react-dom'
import { useInRouterContext, useLocation, useNavigate } from 'react-router-dom'
import clsx from 'clsx'
import { guessTransferMime, type TransferredFile } from '@/components/FileTransferBox'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AntiTaskProgress, usePromotedWaitState, WAIT_BANNER_SLOW_START_DELAY_MS, type AntiCompactPhaseState, type AntiContextWindowState, type AntiEvent, type AntiLiveWaitState, type AntiTaskChecklistState, type AntiTaskProgressMeta } from './AntiTaskProgress'
import { AlertCircle, AlertTriangle, ArrowRight, Check, ChevronDown, ClipboardList, Clock, Flag, HelpCircle, ListChecks, ListTree, MessageSquareText, Minimize2, Play, RefreshCw, Settings2, ShieldAlert, ShieldCheck, Snowflake, X, Zap } from 'lucide-react'
import { CloseIconButton, RotateCw, Square } from '@/components/ActionIcons'
import { ChatComposerFrame, ChatUtilityDock, FinalConclusionDivider, TranscriptUtilityRail, chatTranscriptClass } from '@/components/ChatLayout'
import { ConversationCollapseControl, ConversationCollapseProvider, useConversationCollapse } from '@/components/ConversationCollapse'
import { ConversationTurnMinimap } from '@/components/ConversationTurnMinimap'
import { TranscriptNavDock } from '@/components/TranscriptNavDock'
import { VirtualMessageList, type VirtualMessageListHandle } from '@/components/VirtualMessageList'
import { bubbleTone } from '@/components/bubbleTone'
import { Z_LAYERS } from '@/config/zLayers'
import { ImagePasteInput } from '@/components/ImagePasteInput'
import { DEFAULT_ANTI_COMMANDS, filterAntiSlashCommands } from '@/components/antiSlashCommands'
import { AntiDaemonControl, useAntiDaemonStatus } from '@/components/AntiDaemonControl'
import { AntiAgyProfiles, useAgyProfiles } from '@/components/AntiAgyProfiles'
import { AntiAccountUsageButton } from '@/components/AntiAccountUsageButton'
import { formatQuotaTime } from '@/components/AntiQuotaProgressList'
import { AntiOrchestratorModal } from '@/components/AntiOrchestratorModal'
import { AntiArtifactBar } from '@/components/AntiArtifactBar'
import { AntiDockTray } from '@/components/AntiDockTray'
import { AntiSubagentStrip, type AntiSubagentStripProps } from '@/components/AntiSubagentStrip'
import { summarizeChecklist, useTranslatedChecklist } from '@/components/AntiTaskChecklistDock'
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
import { MessageContent } from '@/components/MessageContent'
import { FileLinkContext, FileTransferConclusion } from '@/components/FileCitation'
import { UserAttachments } from '@/components/MessageBubble'
import { UserPromptContent } from '@/components/UserPromptContent'
import { ReplyActions } from '@/components/ReplyActions'
import { PageShell } from '@/components/PageShell'
import { ProjectSelect } from '@/components/ProjectSelect'
import { SessionRail } from '@/components/SessionRail'
import { ModalOverlay } from '@/components/ModalOverlay'
import type { HubSession, PasteAttachment, SessionRuntime } from '@/api/types'
import { useTranscriptViewport } from '@/hooks/useTranscriptViewport'
import { useOverlayRegistration } from '@/hooks/useOverlayRegistration'
import { hasHigherLayerOverlay } from '@/utils/overlayStack'
import { deletePageStateByPrefix, usePageState } from '@/utils/pageState'
import { focusChatScrollFromUtilityRail } from '@/utils/utilityRailFocus'
import { CHAT_FONT_SCALE_EVENT, chatFontPercent, getChatFontScale } from '@/utils/chatAppearance'
import {
  describeQuotaReset,
  fiveHourGeminiReading,
  formatRunUsage,
  geminiPreferredRemainingPct,
  mergeAntiRunUsage,
  weeklyGeminiReading,
} from '@/utils/antiUsage'
import { extractErrorMessage, markErrorHandled } from '@/utils/errors'
import { antiSessionToRuntime, sessionActivity } from '@/utils/sessionUi'
import { markSessionRead } from '@/stores/sessionUnreadStore'
import { UI_SETTINGS_HYDRATED_EVENT } from '@/stores/uiSettingsStore'
import { useDraftStore } from '@/stores/draftStore'
import { dialog } from '@/stores/dialogStore'
import { toast } from '@/stores/toastStore'
import { resolveApiUrl } from '@/runtime/runtimeConfig'
import { queryKeys } from '@/queries/queryKeys'
import {
  antiApi, api, HttpError,
  type AgyProfiles, type AntiApprovalPrompt, type AntiArtifactItem, type AntiAttachmentRef, type AntiMode,
  type AntiPermissionMode, type AntiQueuedPromptItem, type AntiQueueEnqueueSubmission,
  type AntiQueueState, type AntiRun, type AntiRunOutlineItem, type AntiRunUsage, type AntiSession, type AntiSteerSubmission, type AntiSubagentItem, type AntiSubmission,
} from '@/api/client'

type Session = AntiSession
type Run = AntiRun & { __placeholder?: boolean }
const active = (run: Run) => ['submitting', 'queued', 'running', 'unknown'].includes(run.status)
const isCancelledStatus = (status?: string | null) => status === 'cancelled' || status === 'canceled'
const sessionsKey = queryKeys.antiSessions
type Submission = AntiSubmission
interface PendingSubmission {
  body: Submission
  rawPrompt: string
  rawAttachments: PasteAttachment[]
  fromDraft: boolean
}
const EMPTY_QUEUED_ITEMS: AntiQueuedPromptItem[] = []
const EMPTY_ARTIFACTS: AntiArtifactItem[] = []
const EMPTY_SUBAGENTS: AntiSubagentItem[] = []
const EMPTY_RUNS: Run[] = []

interface AntiDisplayTurnEntry {
  run: Run
  sourceIndex: number
  preCompact?: Run
  postCompact?: Run
  hostedQueuedPrompt?: AntiQueuedPromptItem
}

interface AutoCompactDraftHint {
  runId: string
  prompt: string
  attachments?: AntiAttachmentRef[]
  references?: { id: number; path: string }[]
}

const isPostAutoCompactRun = (run: Run) =>
  !run.__placeholder && Boolean(run.operation?.startsWith('auto_compact_post_'))

const isThresholdPreAutoCompactRun = (run: Run) =>
  !run.__placeholder && Boolean(run.operation?.startsWith('auto_compact_threshold_'))

const isPreAutoCompactRun = (run: Run) =>
  !run.__placeholder && Boolean(run.operation?.startsWith('auto_compact_')) && !isPostAutoCompactRun(run)

const isAutoCompactRun = (run: Run) =>
  !run.__placeholder && Boolean(run.operation?.startsWith('auto_compact_'))

const isManualCompactPrompt = (raw?: string | null) => {
  const trimmed = (raw ?? '').trim().toLowerCase()
  return trimmed === '/compact' || /^\/compact(?:\s|$)/.test(trimmed)
}

const isManualCompactRun = (run: Run) => {
  if (run.__placeholder || isAutoCompactRun(run)) return false
  const op = run.operation ?? ''
  return op === 'compact' || op.startsWith('compact_') || isManualCompactPrompt(run.prompt)
}

const isAnyCompactRun = (run?: Run | null) =>
  Boolean(run && (isAutoCompactRun(run) || isManualCompactRun(run)))

function extractCompactFocusInstruction(rawPrompt?: string | null): string | null {
  const raw = (rawPrompt ?? '').trim()
  const match = /^\/compact(?:\s+([\s\S]+))?$/i.exec(raw)
  const focus = match?.[1]?.trim() ?? ''
  return focus || null
}

function formatCompactContextDelta(usage?: AntiRunUsage | null): { text: string; savedPct: number | null } | null {
  const before = typeof usage?.context_before_tokens === 'number' && usage.context_before_tokens > 0
    ? usage.context_before_tokens
    : null
  const after = typeof usage?.context_after_tokens === 'number' && usage.context_after_tokens > 0
    ? usage.context_after_tokens
    : null
  if (before === null || after === null) return null
  const savedPct = before > after
    ? Math.max(0, Math.min(99, Math.round(((before - after) / before) * 100)))
    : null
  const rangeText = `${formatKTokens(before)} → ${formatKTokens(after)}`
  return {
    text: savedPct !== null && savedPct > 0 ? `${rangeText}（节省 ${savedPct}%）` : rangeText,
    savedPct,
  }
}

const isAutoCompactQueuedPrompt = (item: AntiQueuedPromptItem) =>
  item.id.startsWith('q_ac_')

const canPairFollowingRunAfterPreCompact = (preCompact: Run, next?: Run) => {
  if (!next || next.__placeholder) return false
  if (next.operation?.startsWith('compact_') || next.operation?.startsWith('auto_compact_')) return false
  if (next.operation?.startsWith('q_q_ac_')) return true
  return !isCancelledStatus(preCompact.status)
}

function antiRunKey(run: Run): string {
  return run.__placeholder ? `${run.id}:placeholder` : run.id
}

function antiDisplayEntryKey(entry: AntiDisplayTurnEntry): string {
  return antiRunKey(entry.run)
}

function estimateAntiTurnSize(run: Run): number {
  if (run.__placeholder) return 118
  const promptLen = run.prompt?.length ?? 0
  const promptHeight = promptLen > 0
    ? Math.min(200, 48 + Math.ceil(promptLen / 80) * 24)
    : 0
  const answerLen = run.answer?.length ?? 0
  const hasProgress = (run.progress_messages?.length ?? 0) > 0
  const assistantHeight = Math.min(
    540,
    58 + (hasProgress && answerLen === 0 ? 40 : 0) + Math.ceil(Math.min(answerLen, 4000) / 85) * 22,
  )
  return promptHeight + assistantHeight + 24
}

function estimateAntiDisplayEntrySize(entry: AntiDisplayTurnEntry): number {
  if (isManualCompactRun(entry.run) || (entry.postCompact && entry.postCompact.id === entry.run.id)) {
    return 84
  }
  return estimateAntiTurnSize(entry.run)
}

type AntiEffort = NonNullable<AntiSession['effort']>

type SessionPreferencePatch = {
  model?: string
  effort?: AntiEffort
  mode?: AntiMode
  permission_mode?: AntiPermissionMode
}

interface SessionPreferenceSnapshot {
  model: string
  effort: AntiEffort
  mode: AntiMode
  permission_mode: AntiPermissionMode
}

const VALID_EFFORTS = new Set<AntiEffort>(['low', 'medium', 'high', 'xhigh', 'max'])
const VALID_PERMISSION_MODES = new Set<AntiPermissionMode>([
  'approval-required',
  'auto-accept-edits',
  'full-access',
])

function toAntiEffort(value?: string | null): AntiEffort {
  const clean = (value || '').trim().toLowerCase() as AntiEffort
  return VALID_EFFORTS.has(clean) ? clean : 'high'
}

function isOrchestratorModelKey(value?: string | null): boolean {
  const clean = (value || '').trim()
  return clean.startsWith(ORCH_PRESET_KEY_PREFIX) || /orchestrator/i.test(clean)
}

function deriveInitialSessionPreferences(session: Session): {
  familyKey: string
  effort: AntiEffort
  mode: AntiMode
  permissionMode: AntiPermissionMode
} {
  const rawModel = (session.model || '').trim()
  let initialFamily = DEFAULT_FAMILY
  let parsedEffort: AntiEffort = DEFAULT_EFFORT
  if (rawModel) {
    if (isOrchestratorModelKey(rawModel)) {
      initialFamily = rawModel
    } else {
      const split = splitModelVariantId(rawModel)
      initialFamily = split.familyKey || DEFAULT_FAMILY
      parsedEffort = toAntiEffort(split.effort)
    }
  }
  const rawEffort = (session.effort || '').trim().toLowerCase() as AntiEffort
  const initialEffort: AntiEffort = VALID_EFFORTS.has(rawEffort)
    ? rawEffort
    : parsedEffort
  const initialMode: AntiMode = session.mode === 'plan' || session.mode === 'accept-edits'
    ? session.mode
    : 'accept-edits'
  const rawPerm = (session.permission_mode || '').trim() as AntiPermissionMode
  const initialPerm: AntiPermissionMode = rawPerm === 'auto-accept-edits'
    ? 'auto-accept-edits'
    : 'full-access'
  return {
    familyKey: initialFamily,
    effort: initialEffort,
    mode: initialMode,
    permissionMode: initialPerm,
  }
}

function AntiRouteSessionSync({
  sid,
  onSession,
  syncUrlRef,
}: {
  sid: string
  onSession: (id: string) => void
  syncUrlRef: React.MutableRefObject<((id: string, opts?: { replace?: boolean }) => void) | null>
}) {
  const { pathname, search } = useLocation()
  const navigate = useNavigate()
  const onSessionRef = useRef(onSession)
  onSessionRef.current = onSession
  const sidRef = useRef(sid)
  sidRef.current = sid

  useEffect(() => {
    syncUrlRef.current = (id: string, opts?: { replace?: boolean }) => {
      const next = new URLSearchParams(search)
      if (!id) {
        if (!next.has('session')) return
        next.delete('session')
        const qs = next.toString()
        navigate(qs ? `${pathname}?${qs}` : pathname, { replace: true })
        return
      }
      if (next.get('session') === id) return
      next.set('session', id)
      navigate(`${pathname}?${next.toString()}`, { replace: opts?.replace })
    }
    return () => {
      syncUrlRef.current = null
    }
  }, [navigate, pathname, search, syncUrlRef])

  useEffect(() => {
    const requested = new URLSearchParams(search).get('session')
    if (!requested || requested === sidRef.current) return
    onSessionRef.current(requested)
  }, [search])

  return null
}

const permissionLabels: Record<AntiPermissionMode, string> = {
  'approval-required': '逐次审批',
  'auto-accept-edits': 'Auto',
  'full-access': 'Turbo',
}

interface ExecutionPolicyOption {
  id: string
  mode: AntiMode
  permissionMode: AntiPermissionMode
  label: string
  shortLabel: string
  description: string
}

const PLAN_POLICY_OPTION: ExecutionPolicyOption = {
  id: 'plan',
  mode: 'plan',
  permissionMode: 'approval-required',
  label: 'Plan · 规划模式',
  shortLabel: 'Plan',
  description: '当前由 /plan 进入只读规划模式，选择 Turbo 或 Auto 可切回执行',
}

const EXECUTION_POLICIES: readonly ExecutionPolicyOption[] = [
  {
    id: 'accept-edits:full-access',
    mode: 'accept-edits',
    permissionMode: 'full-access',
    label: 'Turbo',
    shortLabel: 'Turbo',
    description: '全放行直通所有文件、命令与子代理工具，不做破坏性拦截',
  },
  {
    id: 'accept-edits:auto-accept-edits',
    mode: 'accept-edits',
    permissionMode: 'auto-accept-edits',
    label: 'Auto',
    shortLabel: 'Auto',
    description: '读写、改代码与常规命令自动放行，仅在删除、清空或不可逆破坏前确认',
  },
]

function PolicyModeIcon({ policyId, size = 15 }: { policyId: string; size?: number }) {
  switch (policyId) {
    case 'plan':
      return <ClipboardList size={size} className="shrink-0 text-ink-muted" aria-hidden="true" />
    case 'accept-edits:full-access':
      return <Zap size={size} className="shrink-0 text-status-danger" aria-hidden="true" />
    default:
      return <ShieldCheck size={size} className="shrink-0 text-accent" aria-hidden="true" />
  }
}

const AGY_BUILTIN_CONTEXT_SIZE = 512_000
const DEFAULT_COMPACT_IDLE_MINUTES = 30
const DEFAULT_COMPACT_COLD_MINUTES = 45
const DEFAULT_COMPACT_WINDOW_K = 256
const DEFAULT_COMPACT_IDLE_MIN_TOKENS = '256K'

function parsePositiveTokensOrNull(raw?: string | null): number | null {
  if (!raw || typeof raw !== 'string') return null
  const text = raw.trim()
  if (!text) return null
  if (/^\d+$/.test(text)) {
    const val = Number.parseInt(text, 10)
    return Number.isFinite(val) && val > 0 ? val : null
  }
  const unitMatch = /^(\d+(?:\.\d+)?)([kKmM])$/.exec(text)
  if (unitMatch) {
    const num = Number.parseFloat(unitMatch[1])
    const factor = unitMatch[2].toLowerCase() === 'm' ? 1_000_000 : 1_000
    const val = Math.round(num * factor)
    return Number.isFinite(val) && val > 0 ? val : null
  }
  return null
}

function parseAutoCompactThresholdTokens(
  raw: string | null | undefined,
  physicalSize: number,
): number {
  const fallback = AGY_BUILTIN_CONTEXT_SIZE
  const absVal = parsePositiveTokensOrNull(raw)
  if (absVal !== null) return absVal
  const text = (raw || '').trim()
  const pctMatch = /^(\d+(?:\.\d+)?)%$/.exec(text)
  if (pctMatch && physicalSize > 0) {
    const pct = Number.parseFloat(pctMatch[1])
    if (Number.isFinite(pct) && pct > 0 && pct <= 100) {
      return Math.max(1, Math.round((physicalSize * pct) / 100))
    }
  }
  return fallback
}

function normalizeAntiContextWindow(
  ctx: AntiContextWindowState,
  autoCompactOverride?: string | null,
): AntiContextWindowState {
  const threshold = parseAutoCompactThresholdTokens(autoCompactOverride, ctx.size)
  return {
    used: ctx.used,
    size: Math.min(ctx.size, threshold),
  }
}

function formatKTokens(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) return '0K'
  if (tokens < 1000) return `${(tokens / 1000).toFixed(1)}K`
  return `${Math.round(tokens / 1000)}K`
}

function parsePositiveIntInput(raw: string): number | null {
  const t = raw.trim()
  if (!/^[1-9]\d*$/.test(t)) return null
  const n = Number.parseInt(t, 10)
  return Number.isSafeInteger(n) && n >= 1 ? n : null
}

const EMPTY_ATTACHMENTS: PasteAttachment[] = []
const TRANSFER_PREFIX = 'transfer:'
const SOFT_STOP_ESCALATION_MS = 3500
const SILENT_STUCK_SECONDS = 90
const COMPACT_SILENT_STUCK_SECONDS = 300
const COMPACT_LONG_HINT_SECONDS = 120
const INITIAL_VISIBLE_TURNS = 24
const TURN_WINDOW_STEP = 24

function parseIsoMs(raw?: string | null): number | null {
  if (!raw) return null
  const ms = Date.parse(raw)
  return Number.isFinite(ms) ? ms : null
}

function formatRunTime(ms: number | null): string | null {
  if (ms === null) return null
  const date = new Date(ms)
  const now = new Date()
  const time = date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  if (date.toDateString() === now.toDateString()) return time
  const day = date.toLocaleDateString([], { year: 'numeric', month: '2-digit', day: '2-digit' })
  return `${day} ${time}`
}

function formatDuration(milliseconds: number): string {
  const seconds = Math.floor(milliseconds / 1000)
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  const rest = seconds % 60
  return hours > 0
    ? `${hours}:${String(minutes).padStart(2, '0')}:${String(rest).padStart(2, '0')}`
    : `${minutes}:${String(rest).padStart(2, '0')}`
}

function resolveBannerPlacement({
  isRunActive,
  hasApproval,
  runStatus,
  liveWait,
  awaitingFirstActivity,
  hasVisibleSteps,
  hasProgress,
  hasPartial,
}: {
  isRunActive: boolean
  hasApproval: boolean
  runStatus: string
  liveWait: AntiLiveWaitState | null
  awaitingFirstActivity: boolean
  hasVisibleSteps: boolean
  hasProgress: boolean
  hasPartial: boolean
}): { wait: AntiLiveWaitState | null; placement: 'before-process' | 'after-progress' } {
  if (!isRunActive || hasApproval) return { wait: null, placement: 'after-progress' }
  // Subagent running/blocked wait heartbeats are surfaced directly on the bubble-header subagent capsule.
  if (liveWait && (liveWait.kind === 'subagent' || liveWait.kind === 'subagent_blocked')) {
    return { wait: null, placement: 'after-progress' }
  }
  const wait: AntiLiveWaitState | null = liveWait
    ? liveWait
    : runStatus === 'queued'
      ? {
          kind: 'queued',
          title: '排队等待执行',
          detail: '等待前序任务完成后自动开始',
          waitUntilMs: null,
          source: 'run',
          key: 'run:queued',
          promoteAfterMs: 0,
        }
      : runStatus === 'submitting'
        ? {
            kind: 'queued',
            title: '任务启动偏慢',
            detail: '正在连接并派发请求至 Agy…',
            waitUntilMs: null,
            source: 'run',
            key: 'run:submitting',
            promoteAfterMs: WAIT_BANNER_SLOW_START_DELAY_MS,
          }
        : runStatus === 'running' && awaitingFirstActivity
          ? {
              kind: 'queued',
              title: '响应启动偏慢',
              detail: '正在连接 Agy 或等待模型首字响应…',
              waitUntilMs: null,
              source: 'run',
              key: 'run:starting',
              promoteAfterMs: WAIT_BANNER_SLOW_START_DELAY_MS,
            }
          : null
  if (!wait) return { wait: null, placement: 'after-progress' }
  // Pre-execution waits (queued/slow-start or empty process/output) belong above the collapsed details bar;
  // mid-execution waits belong after process & progress outputs so chronological flow stays intact.
  const beforeProcess = wait.source === 'run' || (!hasVisibleSteps && !hasProgress && !hasPartial)
  return { wait, placement: beforeProcess ? 'before-process' : 'after-progress' }
}

function AntiLiveWaitBanner({
  wait,
  startedMs,
  className = 'mb-2.5',
}: {
  wait: AntiLiveWaitState | null
  startedMs?: number | null
  className?: string
}) {
  const promoted = usePromotedWaitState(wait, wait?.source === 'run' ? startedMs : null)
  const [now, setNow] = useState(Date.now)
  const waitUntilMs = promoted?.waitUntilMs ?? null
  const hasDeadline = typeof waitUntilMs === 'number' && Number.isFinite(waitUntilMs)
  useEffect(() => {
    if (!hasDeadline) return
    let timer: number | null = null
    const start = () => {
      if (timer !== null) return
      setNow(Date.now())
      timer = window.setInterval(() => setNow(Date.now()), 1000)
    }
    const stop = () => {
      if (timer !== null) {
        window.clearInterval(timer)
        timer = null
      }
    }
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') stop()
      else start()
    }
    if (typeof document === 'undefined' || document.visibilityState !== 'hidden') start()
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility)
    return () => {
      stop()
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [hasDeadline, waitUntilMs])

  if (!promoted) return null

  const remainingLabel = hasDeadline && waitUntilMs !== null
    ? (waitUntilMs > now ? `预计剩余 ${formatDuration(waitUntilMs - now)}` : '即将到期唤醒')
    : null

  const isBlockedSubagent = promoted.kind === 'subagent_blocked'

  return (
    <div
      data-anti-live-wait-banner={promoted.kind}
      role={isBlockedSubagent ? 'alert' : 'status'}
      className={clsx(
        className,
        'flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs text-ink',
        isBlockedSubagent
          ? 'border-status-warning-line bg-status-warning-soft/75'
          : 'border-accent/30 bg-accent-soft/20',
      )}
    >
      <span className="inline-flex min-w-0 flex-1 items-center gap-2">
        <span
          aria-hidden="true"
          className={clsx(
            'h-2 w-2 shrink-0 animate-pulse rounded-full',
            isBlockedSubagent ? 'bg-status-warning' : 'bg-accent',
          )}
        />
        {isBlockedSubagent
          ? <AlertTriangle size={13} className="shrink-0 text-status-warning" aria-hidden="true" />
          : <Clock size={13} className="shrink-0 text-accent" aria-hidden="true" />}
        <span className={clsx('shrink-0 font-medium', isBlockedSubagent ? 'text-status-warning' : 'text-ink')}>
          {promoted.title}
        </span>
        {promoted.detail && (
          <span className="min-w-0 truncate text-ink-muted" title={promoted.detail}>
            · {promoted.detail}
          </span>
        )}
      </span>
      {remainingLabel && (
        <span className="shrink-0 whitespace-nowrap font-mono text-[11px] tabular-nums text-accent">
          {remainingLabel}
        </span>
      )}
    </div>
  )
}

function formatRunStatusLabel(status: string): string {
  switch (status) {
    case 'submitting': return '提交中'
    case 'queued': return '排队中'
    case 'running': return '运行中'
    case 'unknown': return '状态同步中'
    case 'cancelled':
    case 'canceled': return '任务中止'
    case 'timeout': return '响应超时'
    case 'rate_limited': return '额度受限'
    case 'rejected': return '已拒绝'
    case 'cli_error': return '运行异常'
    default: return status
  }
}

const grantLabels: Record<string, string> = {
  execute: '执行命令',
  edit: '修改文件',
  delete: '删除文件',
  move: '移动文件',
  other: '其他操作',
  '*': '全部权限',
}

function formatRateLimitResetHint(profile?: AgyProfiles['profiles'][number]): string | null {
  if (!profile) return null
  const nowMs = Date.now()
  const candidates = [
    { label: '5h', reading: fiveHourGeminiReading(profile.usage) },
    { label: '周', reading: weeklyGeminiReading(profile.usage) },
  ]
  for (const { label, reading } of candidates) {
    if (!reading?.resets_at) continue
    const reset = describeQuotaReset(reading.resets_at, nowMs)
    if (reset && !reset.expired && reset.countdownText) {
      const abs = formatQuotaTime(reading.resets_at)
      return `Gemini ${label} 约 ${reset.countdownText} 后重置${abs ? `（${abs}）` : ''}`
    }
  }
  const cooldownSec = profile.cooldown_seconds ?? 0
  if (cooldownSec > 0) return `风控冷却约 ${cooldownSec}s`
  return null
}

function pickBestFallbackProfile(profilesData: AgyProfiles | undefined, currentProfileId: string) {
  if (!profilesData?.profiles?.length) return null
  const candidates = profilesData.profiles
    .filter(p => p.id !== currentProfileId && (p.cooldown_seconds ?? 0) <= 0)
    .filter(p => p.auth_state === 'authenticated' || p.has_credentials === true || p.id === 'default')
  if (!candidates.length) return null
  candidates.sort((a, b) => {
    const pa = geminiPreferredRemainingPct(a.usage)
    const pb = geminiPreferredRemainingPct(b.usage)
    if (typeof pa === 'number' && typeof pb === 'number' && pb !== pa) return pb - pa
    if (typeof pa === 'number' && typeof pb !== 'number') return -1
    if (typeof pa !== 'number' && typeof pb === 'number') return 1
    if (a.auth_state === 'authenticated' && b.auth_state !== 'authenticated') return -1
    if (b.auth_state === 'authenticated' && a.auth_state !== 'authenticated') return 1
    return 0
  })
  const chosen = candidates[0]
  return { profile: chosen, pct: geminiPreferredRemainingPct(chosen.usage) ?? undefined }
}

function Errors({ items }: { items: (Error | null)[] }) {
  return <>{items.filter(Boolean).map((error, index) =>
    <p role="alert" className="rounded-lg border border-status-danger-line bg-status-danger-soft px-3 py-2 text-sm text-status-danger [overflow-wrap:anywhere]" key={index}>{extractErrorMessage(error, '请求失败')}</p>)}</>
}

function toUserAttachments(
  runId: string,
  list?: AntiAttachmentRef[],
  references?: { id: number; path: string }[],
): PasteAttachment[] {
  const attList: PasteAttachment[] = (list ?? []).map((item, index) => {
    const name = item.name || item.path.split(/[/\\]/).pop() || 'attachment'
    const ext = name.split('.').pop()?.toLowerCase() ?? ''
    const isImg = ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'].includes(ext)
    const mime = isImg ? `image/${ext === 'jpg' ? 'jpeg' : ext}` : ''
    const url = item.source === 'managed_upload' ? api.fileUrlByPath(item.path) : ''
    return {
      file_id: `${runId}-att-${index}`,
      name,
      path: item.path,
      url,
      mime,
      size: item.size ?? 0,
      source: item.source,
    }
  })
  const refList: PasteAttachment[] = (references ?? []).map((ref) => {
    const name = ref.path.split(/[/\\]/).pop() || ref.path
    return {
      file_id: `${TRANSFER_PREFIX}${ref.id}`,
      name,
      path: ref.path,
      url: '',
      mime: guessTransferMime(name),
      size: 0,
      source: 'local_ref',
    }
  })
  return [...attList, ...refList]
}

function queuedItemToAttachments(item: AntiQueuedPromptItem): PasteAttachment[] {
  const attList: PasteAttachment[] = (item.attachments ?? []).map((att, index) => {
    const name = att.name || att.path.split(/[/\\]/).pop() || 'attachment'
    const ext = name.split('.').pop()?.toLowerCase() ?? ''
    const isImg = ['png', 'jpg', 'jpeg', 'gif', 'webp'].includes(ext)
    const mime = isImg ? `image/${ext === 'jpg' ? 'jpeg' : ext}` : ''
    const url = att.source === 'managed_upload' ? api.fileUrlByPath(att.path) : ''
    return {
      file_id: `${item.id}-att-${index}`,
      name,
      path: att.path,
      url,
      mime,
      size: att.size ?? 0,
      source: att.source ?? 'managed_upload',
      ...(isImg && url ? { preview: url } : {}),
    }
  })
  const refList: PasteAttachment[] = (item.references ?? []).map((ref) => {
    const name = ref.path.split(/[/\\]/).pop() || ref.path
    return {
      file_id: `${TRANSFER_PREFIX}${ref.id}`,
      name,
      path: ref.path,
      url: '',
      mime: guessTransferMime(name),
      size: 0,
      source: 'local_ref',
    }
  })
  return [...attList, ...refList]
}

function buildRunInputs(rawPrompt: string, itemAttachments: PasteAttachment[]): AntiSteerSubmission {
  const trimmed = rawPrompt.trim()
  const transferRefs = itemAttachments
    .filter(item => item.file_id.startsWith(TRANSFER_PREFIX))
    .map(item => ({ id: Number(item.file_id.slice(TRANSFER_PREFIX.length)), path: item.path }))
    .filter(item => Number.isFinite(item.id) && item.id > 0)
  const regularAtts = itemAttachments
    .filter(item => !item.file_id.startsWith(TRANSFER_PREFIX))
    .map(({ path, name, source, size }) => ({
      path,
      name,
      source: source ?? 'managed_upload',
      ...(size != null ? { size } : {}),
    }))
  return {
    prompt: trimmed,
    ...(transferRefs.length ? { references: transferRefs } : {}),
    ...(regularAtts.length ? { attachments: regularAtts } : {}),
  }
}

export default function AntiChat() {
  const cache = useQueryClient()
  const inRouter = useInRouterContext()
  const [project, setProject] = useState<string | null>(null)
  const [sid, setSid] = usePageState('antiChat.currentSession', '')
  const syncUrlRef = useRef<((id: string, opts?: { replace?: boolean }) => void) | null>(null)
  const selectSession = useCallback((id: string, opts?: { replace?: boolean }) => {
    setSid(id)
    syncUrlRef.current?.(id, opts)
  }, [setSid])
  const [creating, setCreating] = useState(false)
  const [profilesOpen, setProfilesOpen] = useState(false)
  const [daemonDiagOpen, setDaemonDiagOpen] = useState(false)
  const [orchestratorOpen, setOrchestratorOpen] = useState(false)
  const [headerActions, setHeaderActions] = useState<HTMLDivElement | null>(null)
  const daemon = useAntiDaemonStatus()
  const profiles = useAgyProfiles()
  const projects = useQuery({ queryKey: queryKeys.projects, queryFn: api.projects })
  const sessions = useQuery({
    queryKey: sessionsKey,
    queryFn: ({ signal }) => antiApi.sessions(signal),
    gcTime: Infinity,
    refetchInterval: 15_000,
    refetchIntervalInBackground: false,
  })
  const updateList = async (update: (rows: Session[]) => Session[]) => {
    await cache.cancelQueries({ queryKey: sessionsKey, exact: true })
    cache.setQueryData<Session[]>(sessionsKey, old => update(old ?? []))
    void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
  }
  const activeSessionPrefsRef = useRef<{
    sid: string
    familyKey: string
    preferences: SessionPreferenceSnapshot
  } | null>(null)
  const [activeFamilyKey, setActiveFamilyKey] = useState<string>(DEFAULT_FAMILY)
  const handleActivePreferencesChange = useCallback((next: {
    sid: string
    familyKey: string
    preferences: SessionPreferenceSnapshot
  }) => {
    activeSessionPrefsRef.current = next
    setActiveFamilyKey(prev => (prev === next.familyKey ? prev : next.familyKey))
  }, [])
  const create = useMutation({
    mutationFn: ({ projectName, preferences }: { projectName: string; preferences?: SessionPreferencePatch }) =>
      antiApi.createSession(projectName, preferences),
    onSuccess: async (session, vars) => {
      const mergedSession: Session = {
        ...session,
        model: session.model ?? vars.preferences?.model,
        effort: session.effort ?? vars.preferences?.effort,
        mode: session.mode ?? vars.preferences?.mode,
        permission_mode: session.permission_mode ?? vars.preferences?.permission_mode,
      }
      await updateList(rows => [mergedSession, ...rows.filter(row => row.id !== mergedSession.id)])
      selectSession(mergedSession.id, { replace: true })
      setCreating(false)
    },
  })
  const rename = useMutation({
    mutationFn: ({ id, title }: { id: string; title: string }) =>
      antiApi.renameSession(id, title),
    onSuccess: session => updateList(rows => rows.map(row => row.id === session.id ? { ...row, ...session } : row)),
    onError: error => {
      markErrorHandled(error)
      toast.error(extractErrorMessage(error, '重命名会话失败'))
      rename.reset()
    },
  })
  const remove = useMutation({
    mutationFn: (id: string) => antiApi.deleteSession(id),
    onSuccess: async (_, id) => {
      markSessionRead('anti', id)
      await updateList(rows => rows.filter(row => row.id !== id))
      setSid(current => {
        if (current === id) {
          syncUrlRef.current?.('', { replace: true })
          return ''
        }
        return current
      })
      cache.removeQueries({ queryKey: ['anti-runs', id] })
      cache.removeQueries({ queryKey: ['anti-queue', id] })
      cache.removeQueries({ queryKey: ['anti-live', id] })
      cache.removeQueries({
        predicate: q => Array.isArray(q.queryKey) && q.queryKey[0] === 'anti-run-events' && String(q.queryKey[1] ?? '').startsWith(`${id}/`),
      })
      useDraftStore.getState().clearDraft(`antiChat:${id}`)
      deletePageStateByPrefix(`antiChat.session.${id}.`)
    },
    onError: error => {
      markErrorHandled(error)
      toast.error(extractErrorMessage(error, '删除会话失败'))
      remove.reset()
    },
  })
  const selected = sessions.data?.find(row => row.id === sid) ?? sessions.data?.[0]
  const available = useMemo(() => projects.data?.items.filter(item => !item.dangling) ?? [], [projects.data?.items])
  const selectedProject = available.find(item => item.name === project)
  const railSessions: HubSession[] = useMemo(
    () => (sessions.data ?? []).map(row => ({
      id: row.id, title: row.title, project_name: row.project, project_path: row.workspace,
      created_at: '', updated_at: row.updated_at ?? '', llm_index: null, archive_path: null,
    })),
    [sessions.data],
  )
  const railRuntimes: Record<string, SessionRuntime> = useMemo(
    () => Object.fromEntries(
      (sessions.data ?? []).map(row => [row.id, antiSessionToRuntime(row)]),
    ),
    [sessions.data],
  )
  const hasActiveAntiRun = (daemon.status.data?.active_count ?? 0) > 0
    || Object.values(railRuntimes).some(rt => sessionActivity(rt) === 'active')
  const openCreate = useCallback(() => {
    create.reset()
    setProject(available.some(item => item.name === selected?.project) ? selected?.project ?? null : null)
    setCreating(true)
  }, [available, create, selected?.project])
  const handleRailRename = useCallback(
    (id: string, title: string) => rename.mutateAsync({ id, title }).then(() => undefined),
    [rename],
  )
  const handleRailDelete = useCallback(
    (id: string) => remove.mutateAsync(id),
    [remove],
  )
  const handleOpenProfiles = useCallback(() => setProfilesOpen(true), [])
  const handleOpenOrchestratorSettings = useCallback(() => setOrchestratorOpen(true), [])
  const closeCreate = () => { if (!create.isPending) setCreating(false) }
  const selectedProfile = profiles.data?.profiles.find(item => item.id === profiles.data?.active)
  const cachedUsage = selectedProfile?.usage
  return <PageShell title="Agy 会话" wrapHeader scrollBody={false}
    titleExtra={<>{inRouter && <AntiRouteSessionSync sid={sid} onSession={setSid} syncUrlRef={syncUrlRef} />}<AntiDaemonControl {...daemon} diagnosticsOpen={daemonDiagOpen} onDiagnosticsOpenChange={setDaemonDiagOpen} /></>}
    actions={<>
      <div ref={setHeaderActions} className="empty:hidden flex min-w-0 max-w-full flex-wrap items-center justify-end gap-2" />
      <AntiAgyProfiles
        profiles={profiles}
        refresh={daemon.refresh}
        daemon={daemon}
        open={profilesOpen}
        onOpenChange={setProfilesOpen}
      />
      <AntiOrchestratorModal
        open={orchestratorOpen}
        onClose={() => setOrchestratorOpen(false)}
        profileId={profiles.data?.active || 'default'}
        activeFamilyKey={selected ? activeFamilyKey : null}
      />
      <AntiAccountUsageButton
        key={profiles.data?.active ?? 'default'}
        running={daemon.running}
        hasActiveRun={hasActiveAntiRun}
        profileName={selectedProfile?.name}
        cachedUsage={cachedUsage}
        onChecked={() => {
          daemon.refresh()
          void cache.invalidateQueries({ queryKey: ['agy-profiles'], exact: true })
        }}
      />
    </>}>
    <div className="flex h-full min-h-0 min-w-0 flex-col md:flex-row">
      <SessionRail storageScope="anti" projects={projects.data?.items} sessions={railSessions}
        runtimes={railRuntimes} currentId={selected?.id ?? null} creating={create.isPending} onSelect={selectSession} onCreate={openCreate}
        onRename={handleRailRename}
        onDelete={handleRailDelete}
        deleteDetail="将删除此会话及消息记录，不删除本地项目文件。" />
      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {daemon.state === 'stopped' && !daemon.busy && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-bg-soft px-4 py-2 text-xs text-ink-muted">
            <span>Agy ACP 运行时当前已停止，需要启用后才能发送消息或检测额度。</span>
            <button type="button" className="ga-btn-primary shrink-0" onClick={() => daemon.start.mutate()}>
              启用 Agy
            </button>
          </div>
        )}
        {daemon.state === 'unavailable' && !daemon.busy && (
          <div role="alert" className="flex flex-wrap items-center justify-between gap-2 border-b border-status-danger-line bg-status-danger-soft px-4 py-2 text-xs text-status-danger">
            <span>{daemon.status.data?.detail || (daemon.status.error ? extractErrorMessage(daemon.status.error, '') : '') || 'Agy ACP 运行时当前不可用，请检查官方 agy CLI 安装。'}</span>
            <div className="flex shrink-0 items-center gap-1.5">
              {daemon.managed && (
                <button type="button" className="ga-btn shrink-0" onClick={() => daemon.restart.mutate(false)}>
                  重置运行时
                </button>
              )}
              <button type="button" className="ga-btn shrink-0" onClick={() => setDaemonDiagOpen(true)}>
                运行诊断
              </button>
            </div>
          </div>
        )}
        {daemon.running && daemon.status.data?.agy_available === false && (
          <div role="alert" className="flex flex-wrap items-center justify-between gap-2 border-b border-status-danger-line bg-status-danger-soft px-4 py-2 text-xs text-status-danger">
            <span>未找到官方 agy CLI。请安装 agy 并确保位于 PATH（或 ~/.gemini/bin）后重试。</span>
            <button type="button" className="ga-btn shrink-0" onClick={() => setDaemonDiagOpen(true)}>
              查看运行详情
            </button>
          </div>
        )}
        {daemon.running && daemon.status.data?.agy_available && daemon.status.data?.auth_state === 'login_required' && (
          <div role="status" className="flex flex-wrap items-center justify-between gap-2 border-b border-status-warning-line bg-status-warning-soft px-4 py-2 text-xs text-status-warning">
            <span>当前 Agy 账号尚未登录或凭据已过期，请先完成官方登录后再发起对话。</span>
            <button type="button" className="ga-btn shrink-0" onClick={() => setProfilesOpen(true)}>
              去登录账号
            </button>
          </div>
        )}
        <Errors items={[sessions.error]} />
        {selected ? <Conversation key={selected.id} session={selected} headerActions={headerActions}
          profileId={profiles.data?.active}
          profilesData={profiles.data}
          supportsSteering={daemon.status.data?.supports_steering}
          onOpenProfiles={handleOpenProfiles}
          onOpenOrchestratorSettings={handleOpenOrchestratorSettings}
          onPreferencesChange={handleActivePreferencesChange} /> :
          <div className="relative flex flex-1 overflow-hidden">
            <ChatUtilityDock fileTransfer={{ canInsert: false, onInsert: () => { } }} />
            <div className="m-auto flex max-w-sm flex-col items-center gap-3 px-5 text-center text-sm text-ink-muted">
              <AntiIcon className="h-11 w-11 text-accent" />
              {sessions.isError ? (
                <>
                  <p>会话列表读取失败，请确认服务正常后重试。</p>
                  <button type="button" className="ga-btn-sm" onClick={() => void sessions.refetch()}>
                    <RefreshCw size={13} aria-hidden="true" />
                    <span>重新加载</span>
                  </button>
                </>
              ) : (
                <p>{sessions.isPending ? '正在加载 Agy 会话…' : '点击「新建会话」，选择该会话的项目。'}</p>
              )}
            </div>
          </div>}
      </div>
    </div>
    {creating && <ModalOverlay onClose={closeCreate} closeOnBackdrop={false} labelledBy="anti-create-session-title" panelClassName="w-[28rem] max-w-[92vw] p-5">
      <form className="space-y-4" onSubmit={event => {
        event.preventDefault()
        if (!selectedProject || create.isPending) return
        let inheritedPreferences: SessionPreferencePatch | undefined
        if (selected) {
          if (activeSessionPrefsRef.current?.sid === selected.id) {
            inheritedPreferences = { ...activeSessionPrefsRef.current.preferences }
          } else {
            const candidate: SessionPreferencePatch = {}
            if (selected.model) candidate.model = selected.model
            if (selected.effort) candidate.effort = toAntiEffort(selected.effort)
            if (selected.mode === 'plan' || selected.mode === 'accept-edits') candidate.mode = selected.mode
            if (selected.permission_mode && VALID_PERMISSION_MODES.has(selected.permission_mode as AntiPermissionMode)) {
              candidate.permission_mode = selected.permission_mode as AntiPermissionMode
            }
            if (Object.keys(candidate).length > 0) inheritedPreferences = candidate
          }
        }
        create.mutate({ projectName: selectedProject.name, preferences: inheritedPreferences })
      }}>
        <h2 id="anti-create-session-title" className="text-base font-semibold text-ink">新建会话</h2>
        <ProjectSelect standalone aria-label="项目目录" placeholder="选择项目目录" value={project ?? ''} onChange={setProject}
          options={available.map(item => ({ key: item.name, name: item.display_name ?? item.name }))} />
        {selectedProject && <p className="break-all text-xs text-ink-muted">{selectedProject.path}</p>}
        {!projects.isPending && !projects.error && !available.length && <p className="text-sm text-ink-muted">暂无可用项目，请先在项目页添加一个项目。</p>}
        <Errors items={[projects.error, create.error]} />
        <div className="flex justify-end gap-2">
          <button type="button" className="ga-btn" onClick={closeCreate} disabled={create.isPending}>取消</button>
          <button type="submit" className="ga-btn-primary" disabled={!selectedProject || create.isPending}>{create.isPending ? '创建中…' : '创建会话'}</button>
        </div>
      </form>
    </ModalOverlay>}
  </PageShell>
}

const LiveRunElapsed = memo(function LiveRunElapsed({ startedMs, prefix = '已运行 ' }: { startedMs: number; prefix?: string }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const tick = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      setNow(Date.now())
    }
    const timer = window.setInterval(tick, 1000)
    const onVis = () => { if (document.visibilityState !== 'hidden') setNow(Date.now()) }
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVis)
    return () => {
      window.clearInterval(timer)
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVis)
    }
  }, [])
  return <>{prefix}{formatDuration(Math.max(0, now - startedMs))}</>
})

const CompactLiveStatusLine = memo(function CompactLiveStatusLine({
  phase,
  startedMs,
  contextUsed,
  inline = false,
}: {
  phase?: AntiCompactPhaseState | null
  startedMs: number | null
  contextUsed?: number | null
  inline?: boolean
}) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const tick = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      setNow(Date.now())
    }
    const timer = window.setInterval(tick, 1000)
    const onVis = () => { if (document.visibilityState !== 'hidden') setNow(Date.now()) }
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVis)
    return () => {
      window.clearInterval(timer)
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVis)
    }
  }, [])
  const elapsedSec = startedMs !== null ? Math.max(0, Math.floor((now - startedMs) / 1000)) : 0
  const hasBigContext = typeof contextUsed === 'number' && contextUsed >= 120_000
  const headline = phase?.detail
    || (elapsedSec >= 15
      ? (hasBigContext ? `正在整理并压缩约 ${formatKTokens(contextUsed!)} 上下文…` : '正在整理并压缩上下文…')
      : '正在连接会话并准备压缩…')
  const subtext = elapsedSec >= COMPACT_LONG_HINT_SECONDS
    ? '上下文体量较大，仍在后台整理中，请耐心等待…'
    : phase?.phase === 'resuming'
      ? '大上下文冷启动恢复会话耗时偏长，属正常现象'
      : (elapsedSec >= 15 || hasBigContext)
        ? (hasBigContext
            ? `待压缩上下文约 ${formatKTokens(contextUsed!)} · 无流式正文属正常现象，通常需 30–120 秒`
            : '大上下文压缩不产生流式正文，通常需 30–120 秒')
        : '压缩过程无流式正文输出，完成后将自动更新上下文占用'
  if (inline) {
    return (
      <span
        data-anti-compact-live-phase={phase?.phase || 'running'}
        className="min-w-0 truncate text-ink-faint"
        title={subtext}
      >
        {elapsedSec >= COMPACT_LONG_HINT_SECONDS ? '上下文较大，仍在后台整理中…' : headline}
      </span>
    )
  }
  return (
    <div
      data-anti-compact-live-phase={phase?.phase || 'running'}
      role="status"
      className="mt-1.5 flex flex-col gap-0.5 text-[11px]"
    >
      <div className="flex items-center gap-1.5 text-ink">
        <span aria-hidden="true" className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-accent" />
        <span>{headline}</span>
      </div>
      <p className="pl-3 text-[11px] leading-snug text-ink-faint">{subtext}</p>
    </div>
  )
})

const AntiPostCompactLiveStrip = memo(function AntiPostCompactLiveStrip({
  sid,
  postCompactRun,
  modelLabel,
  contextUsed,
  cancelPending,
  onEventsChanged,
  onTurnApprovalRequested,
  onTurnStreamEnded,
  onContextChange,
  onCancelCompact,
}: {
  sid: string
  postCompactRun: Run
  modelLabel?: string | null
  contextUsed?: number | null
  cancelPending?: boolean
  onEventsChanged: () => void
  onTurnApprovalRequested: (rid: string) => void
  onTurnStreamEnded: (rid: string) => void
  onContextChange?: (ctx: AntiContextWindowState | null) => void
  onCancelCompact?: (rid: string) => void
}) {
  const [phase, setPhase] = useState<AntiCompactPhaseState | null>(null)
  const startedMs = parseIsoMs(postCompactRun.started_at)
  const loadEvents = useCallback(
    (signal: AbortSignal) => antiApi.runEvents<AntiEvent[]>(sid, postCompactRun.id, signal),
    [sid, postCompactRun.id],
  )
  const handleApprovalRequested = useCallback(
    () => onTurnApprovalRequested(postCompactRun.id),
    [onTurnApprovalRequested, postCompactRun.id],
  )
  const handleStreamEnded = useCallback(
    () => onTurnStreamEnded(postCompactRun.id),
    [onTurnStreamEnded, postCompactRun.id],
  )
  return (
    <div
      data-anti-postcompact-status
      className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-accent/25 bg-accent-soft/20 px-2.5 py-1.5 text-[11px] text-ink-muted"
    >
      <AntiTaskProgress
        active
        hideProcessChrome
        loadEvents={loadEvents}
        streamUrl={resolveApiUrl(`/api/anti/sessions/${sid}/runs/${postCompactRun.id}/events/stream`)}
        runKey={`${sid}/${postCompactRun.id}`}
        onEventsChanged={onEventsChanged}
        onApprovalRequested={handleApprovalRequested}
        onStreamEnded={handleStreamEnded}
        onContextChange={onContextChange}
        onCompactPhaseChange={setPhase}
      />
      <Minimize2 size={12} className="shrink-0 animate-pulse text-accent" aria-hidden="true" />
      <span className="shrink-0 font-medium text-ink">
        热缓存自动压缩中{modelLabel ? ` (${modelLabel})` : ''}
      </span>
      <span aria-hidden="true" className="text-ink-faint">·</span>
      <CompactLiveStatusLine phase={phase} startedMs={startedMs} contextUsed={contextUsed} inline />
      {startedMs !== null && (
        <span className="ml-auto shrink-0 whitespace-nowrap font-mono text-[10px] tabular-nums text-ink-faint">
          <LiveRunElapsed startedMs={startedMs} />
        </span>
      )}
      {onCancelCompact && (
        <button
          type="button"
          data-anti-postcompact-stop
          disabled={cancelPending}
          onClick={() => onCancelCompact(postCompactRun.id)}
          title="停止后台自动压缩（不影响本轮已完成回复）"
          className="ga-btn-link shrink-0 rounded px-1.5 py-0.5 text-[11px] text-ink-faint hover:text-status-warning disabled:opacity-45"
        >
          停止
        </button>
      )}
    </div>
  )
})

const AntiTurnCard = memo(function AntiTurnCard({
  sid,
  project,
  run,
  preCompact,
  postCompact,
  hostedQueuedPrompt,
  autoCompactDraftHint,
  liveRun,
  livePostCompact,
  runIndex,
  runModelLabel,
  preCompactModelLabel,
  postCompactModelLabel,
  fontScale,
  messageFontStyle,
  antiFileLinkContext,
  antiTransferContext,
  fallbackChecklist,
  subagentPill,
  canRetryTurn,
  continuePending = false,
  cancelPending = false,
  contextUsedHint,
  onRetryTurn,
  onRetryCompactRun,
  onCancelCompactRun,
  onContinueAfterPreCompact,
  onRemoveHostedQueueItem,
  onEventsChanged,
  onTurnApprovalRequested,
  onTurnStreamEnded,
  onWaitStateChange,
  onContextChange,
  onBeforeExpand,
  onJumpToApproval,
}: {
  sid: string
  project: string
  run: Run
  preCompact?: Run
  postCompact?: Run
  hostedQueuedPrompt?: AntiQueuedPromptItem
  autoCompactDraftHint?: AutoCompactDraftHint | null
  liveRun?: Run
  livePostCompact?: Run
  runIndex: number
  runModelLabel: string | null
  preCompactModelLabel?: string | null
  postCompactModelLabel?: string | null
  fontScale: number
  messageFontStyle: CSSProperties
  antiFileLinkContext: { sessionId: string; projectPath: string; project: string; engine: 'anti' }
  antiTransferContext: { engine: 'anti'; sessionId: string; project: string }
  fallbackChecklist: AntiTaskChecklistState | null
  subagentPill?: AntiSubagentStripProps | null
  canRetryTurn: boolean
  continuePending?: boolean
  cancelPending?: boolean
  contextUsedHint?: number | null
  onRetryTurn: (displayRun: Run) => void
  onRetryCompactRun?: (displayRun: Run) => void
  onCancelCompactRun?: (rid: string) => void
  onContinueAfterPreCompact?: (queuedItem: AntiQueuedPromptItem) => void
  onRemoveHostedQueueItem?: (queuedItemId: string) => void
  onEventsChanged: () => void
  onTurnApprovalRequested: (rid: string) => void
  onTurnStreamEnded: (rid: string) => void
  onWaitStateChange?: (wait: AntiLiveWaitState | null) => void
  onContextChange?: (ctx: AntiContextWindowState | null) => void
  onBeforeExpand?: () => void
  onJumpToApproval: (approvalId: string) => void
}) {
  const displayRun = liveRun ?? run
  const isRunActive = active(displayRun)
  const isPreCompactOnly = Boolean(preCompact && preCompact.id === displayRun.id)
  const isPostCompactOnly = Boolean(postCompact && postCompact.id === displayRun.id)
  const isManualCompact = !isPreCompactOnly && !isPostCompactOnly && isManualCompactRun(displayRun)
  const isDedicatedCompactCard = isManualCompact || isPreCompactOnly || isPostCompactOnly
  const effectivePreCompact = isPreCompactOnly ? displayRun : preCompact
  const effectivePostCompact = isPostCompactOnly ? displayRun : (livePostCompact ?? postCompact)
  const isPostCompactActive = Boolean(effectivePostCompact && !isPostCompactOnly && active(effectivePostCompact))
  const [processOpen, setProcessOpen] = useState(false)
  const [processMeta, setProcessMeta] = useState<AntiTaskProgressMeta>({
    stepCount: 0,
    loaded: false,
    isError: false,
    liveProgressCount: 0,
  })
  const [progressExpanded, setProgressExpanded] = useState(isRunActive)
  const [checklistState, setChecklistState] = useState<AntiTaskChecklistState | null>(() => fallbackChecklist ?? null)
  const [checklistExpanded, setChecklistExpanded] = useState(isRunActive)
  const [compactInlineExpanded, setCompactInlineExpanded] = useState(false)
  const [compactSummaryOpen, setCompactSummaryOpen] = useState(false)
  const [compactPhase, setCompactPhase] = useState<AntiCompactPhaseState | null>(null)
  const userToggledProgressRef = useRef(false)
  const userToggledChecklistRef = useRef(false)
  useEffect(() => {
    if (isRunActive) {
      setProgressExpanded(true)
      setChecklistExpanded(true)
    } else {
      if (!userToggledProgressRef.current) setProgressExpanded(false)
      if (!userToggledChecklistRef.current) setChecklistExpanded(false)
    }
  }, [isRunActive])
  const collapseProgress = useCallback(() => {
    userToggledProgressRef.current = true
    setProgressExpanded(false)
  }, [])
  const collapseChecklist = useCallback(() => {
    userToggledChecklistRef.current = true
    setChecklistExpanded(false)
  }, [])
  const checklistSteps = checklistState?.steps ?? []
  const translatedChecklist = useTranslatedChecklist(checklistSteps, checklistState?.focus)
  const checklistSummary = useMemo(
    () => summarizeChecklist(translatedChecklist.displaySteps, translatedChecklist.displayFocus),
    [translatedChecklist.displayFocus, translatedChecklist.displaySteps],
  )
  const persistedProgressCount = displayRun.progress_messages?.length ?? 0
  const headerProgressCount = persistedProgressCount > 0 ? persistedProgressCount : processMeta.liveProgressCount
  const hasPersistedFinalAnswer = !isRunActive && Boolean((displayRun.answer ?? '').trim())
  const showProcessPill = !isRunActive && (processOpen || !processMeta.loaded || processMeta.stepCount > 0 || processMeta.isError)
  const showChecklistPill = checklistSteps.length > 0
  const showProgressPill = hasPersistedFinalAnswer && headerProgressCount > 0
  const hasHeaderPills = Boolean(subagentPill || showProcessPill || showChecklistPill || showProgressPill)
  useConversationCollapse(showProgressPill && progressExpanded, collapseProgress)
  useConversationCollapse(showChecklistPill && checklistExpanded, collapseChecklist)
  const hintForThisPreCompact = isPreCompactOnly && autoCompactDraftHint?.runId === displayRun.id
    ? autoCompactDraftHint
    : null
  const displayUserPrompt = isPreCompactOnly
    ? (hostedQueuedPrompt?.prompt ?? hintForThisPreCompact?.prompt ?? '')
    : isPostCompactOnly
      ? ''
      : displayRun.prompt
  const rawAttachmentList = isPreCompactOnly
    ? (hostedQueuedPrompt?.attachments ?? hintForThisPreCompact?.attachments)
    : isPostCompactOnly
      ? undefined
      : (displayRun.attachments?.length ? displayRun.attachments : run.attachments)
  const rawReferenceList = isPreCompactOnly
    ? (hostedQueuedPrompt?.references ?? hintForThisPreCompact?.references)
    : isPostCompactOnly
      ? undefined
      : (displayRun.references?.length ? displayRun.references : run.references)
  const rawAttachmentSourceId = isPreCompactOnly
    ? (hostedQueuedPrompt?.id ?? run.id)
    : run.id
  const userAttachments = useMemo(
    () => toUserAttachments(rawAttachmentSourceId, rawAttachmentList, rawReferenceList),
    [rawAttachmentList, rawReferenceList, rawAttachmentSourceId],
  )
  const approval: AntiApprovalPrompt | null | undefined = liveRun?.approval ?? run.approval
  const startedMs = parseIsoMs(displayRun.started_at)
  const finishedMs = parseIsoMs(displayRun.finished_at)
  const preCompactStartedMs = effectivePreCompact ? parseIsoMs(effectivePreCompact.started_at) : null
  const preCompactFinishedMs = effectivePreCompact ? parseIsoMs(effectivePreCompact.finished_at) : null
  const preCompactDurationMs = (!isPreCompactOnly && preCompactStartedMs !== null && preCompactFinishedMs !== null)
    ? Math.max(0, preCompactFinishedMs - preCompactStartedMs)
    : 0
  const postCompactStartedMs = effectivePostCompact ? parseIsoMs(effectivePostCompact.started_at) : null
  const userStartMs = preCompactStartedMs ?? startedMs
  const userTimeLabel = formatRunTime(userStartMs)
  const assistantTimeLabel = formatRunTime(finishedMs ?? startedMs)
  const liveStartedMs = startedMs !== null ? startedMs - preCompactDurationMs : null
  const durationNode = startedMs !== null
    ? (isRunActive && liveStartedMs !== null
      ? <LiveRunElapsed startedMs={liveStartedMs} />
      : finishedMs !== null
        ? `用时 ${formatDuration(Math.max(0, finishedMs - startedMs) + preCompactDurationMs)}`
        : null)
    : null
  const policyLabel = displayRun.mode === 'accept-edits'
    ? (permissionLabels[displayRun.permission_mode] ?? displayRun.permission_mode)
    : 'Plan'
  const pairedCompletedPreCompact = effectivePreCompact && !isPreCompactOnly && !active(effectivePreCompact)
    ? effectivePreCompact
    : null
  const pairedCompletedPostCompact = effectivePostCompact && !isPostCompactOnly && !active(effectivePostCompact)
    ? effectivePostCompact
    : null
  const mergedUsage = useMemo(() => {
    if (!pairedCompletedPreCompact && !pairedCompletedPostCompact) return displayRun.usage
    return mergeAntiRunUsage([
      pairedCompletedPreCompact
        ? {
            usage: pairedCompletedPreCompact.usage,
            model: pairedCompletedPreCompact.effective_model || pairedCompletedPreCompact.model,
            displayName: preCompactModelLabel,
            role: 'compaction',
          }
        : null,
      {
        usage: displayRun.usage,
        model: displayRun.effective_model || displayRun.model,
        displayName: runModelLabel,
        role: 'model',
      },
      pairedCompletedPostCompact
        ? {
            usage: pairedCompletedPostCompact.usage,
            model: pairedCompletedPostCompact.effective_model || pairedCompletedPostCompact.model,
            displayName: postCompactModelLabel,
            role: 'compaction',
          }
        : null,
    ])
  }, [
    displayRun.effective_model,
    displayRun.model,
    displayRun.usage,
    pairedCompletedPostCompact,
    pairedCompletedPreCompact,
    postCompactModelLabel,
    preCompactModelLabel,
    runModelLabel,
  ])
  const usageInfo = formatRunUsage(mergedUsage)
  const completedCompactItems = useMemo(() => {
    const items: Array<{
      run: Run
      succeeded: boolean
      statusLabel: string
      inlineText: string
      usageTitle?: string
    }> = []
    const pushItem = (compactRun: Run, kind: 'pre' | 'post', modelLabel?: string | null) => {
      const succeeded = compactRun.status === 'success'
      const cancelled = isCancelledStatus(compactRun.status)
      const isThresholdPre = kind === 'pre' && isThresholdPreAutoCompactRun(compactRun)
      const baseLabel = kind === 'post'
        ? '后压缩'
        : isThresholdPre
          ? '阈值预压缩'
          : '预压缩'
      const statusLabel = succeeded
        ? baseLabel
        : kind === 'pre'
          ? `${baseLabel}未成功(已直发)`
          : cancelled
            ? `${baseLabel}已取消`
            : `${baseLabel}未成功`
      const sMs = parseIsoMs(compactRun.started_at)
      const fMs = parseIsoMs(compactRun.finished_at)
      const elapsedText = sMs !== null && fMs !== null ? formatDuration(Math.max(0, fMs - sMs)) : null
      const formattedUsage = formatRunUsage(compactRun.usage)
      const compactDelta = succeeded ? formatCompactContextDelta(compactRun.usage) : null
      const errSnippet = !succeeded && !cancelled
        ? (compactRun.error_detail || compactRun.error || '').trim()
        : ''
      const segments = [
        modelLabel ? `${statusLabel} ${modelLabel}` : statusLabel,
        compactDelta?.text ?? null,
        elapsedText,
        formattedUsage?.text ?? null,
        errSnippet || null,
      ].filter(Boolean)
      items.push({
        run: compactRun,
        succeeded,
        statusLabel,
        inlineText: segments.join(' · '),
        usageTitle: formattedUsage?.title,
      })
    }
    if (pairedCompletedPreCompact) pushItem(pairedCompletedPreCompact, 'pre', preCompactModelLabel)
    if (pairedCompletedPostCompact) pushItem(pairedCompletedPostCompact, 'post', postCompactModelLabel)
    return items
  }, [pairedCompletedPostCompact, pairedCompletedPreCompact, postCompactModelLabel, preCompactModelLabel])
  const anyCompactFailed = completedCompactItems.some(item => !item.succeeded)
  const compactToggleTitle = completedCompactItems.length > 0
    ? `${completedCompactItems.map(item => item.statusLabel).join(' / ')}（点击${compactInlineExpanded ? '收起' : '展开'}压缩消耗）`
    : ''
  const timeAndDurationNode = (assistantTimeLabel || durationNode)
    ? <>{assistantTimeLabel}{assistantTimeLabel && durationNode ? ' · ' : ''}{durationNode}</>
    : null
  const metaParts = [
    timeAndDurationNode,
    runModelLabel,
    policyLabel,
  ].filter(Boolean)
  const isSubagentWakeup = Boolean(displayRun.operation?.startsWith('subagent_wakeup'))
  const showUserRow = isPreCompactOnly
    ? (Boolean(displayUserPrompt) || userAttachments.length > 0)
    : isPostCompactOnly
      ? false
      : (!isSubagentWakeup || Boolean(displayUserPrompt) || userAttachments.length > 0)
  const loadEvents = useCallback(
    (signal: AbortSignal) => antiApi.runEvents<AntiEvent[]>(sid, run.id, signal),
    [sid, run.id],
  )
  const handleApprovalRequested = useCallback(
    () => onTurnApprovalRequested(run.id),
    [onTurnApprovalRequested, run.id],
  )
  const handleStreamEnded = useCallback(
    () => onTurnStreamEnded(run.id),
    [onTurnStreamEnded, run.id],
  )
  const artifacts = displayRun.artifacts && displayRun.artifacts.length > 0
    ? displayRun.artifacts
    : EMPTY_ARTIFACTS

  if (isDedicatedCompactCard) {
    const compactDelta = displayRun.status === 'success' ? formatCompactContextDelta(displayRun.usage) : null
    const compactUsage = formatRunUsage(displayRun.usage)
    const compactElapsedText = !isRunActive && startedMs !== null && finishedMs !== null
      ? `用时 ${formatDuration(Math.max(0, finishedMs - startedMs))}`
      : null
    const compactCancelled = isCancelledStatus(displayRun.status)
    const compactSucceeded = !isRunActive && displayRun.status === 'success'
    const compactFailed = !isRunActive && !compactSucceeded && !compactCancelled
    const compactAnswer = !isRunActive ? (displayRun.answer ?? '').trim() : ''
    const compactStateAttr = isRunActive ? 'active' : compactSucceeded ? 'success' : compactCancelled ? 'cancelled' : 'error'

    if (isManualCompact) {
      const focusInstruction = extractCompactFocusInstruction(displayRun.prompt)
      const sourceBadge = displayRun.operation === 'compact' || displayRun.operation?.startsWith('compact_')
        ? '手动按钮'
        : '/compact'
      const manualTitle = isRunActive
        ? '正在压缩上下文'
        : compactSucceeded
          ? '上下文已压缩'
          : compactCancelled
            ? '上下文压缩已取消'
            : displayRun.status === 'timeout'
              ? '上下文压缩超时'
              : '上下文压缩未完成'
      const footerBits = [assistantTimeLabel, compactElapsedText].filter(Boolean).join(' · ')
      return (
        <article className="space-y-1.5" data-anti-turn={runIndex}>
          <div
            data-anti-compact-card="manual"
            data-anti-compact-state={compactStateAttr}
            className={clsx(
              'w-full rounded-xl border px-3.5 py-2.5 text-xs transition-colors',
              isRunActive
                ? 'border-accent/35 bg-accent-soft/20 text-ink shadow-[0_1px_4px_rgba(45,34,22,0.06)]'
                : compactSucceeded
                  ? 'border-line/70 bg-bg-soft/65 text-ink'
                  : 'border-status-warning-line/70 bg-status-warning-soft/45 text-ink',
            )}
          >
            {isRunActive && (
              <AntiTaskProgress
                active
                hideProcessChrome
                loadEvents={loadEvents}
                streamUrl={resolveApiUrl(`/api/anti/sessions/${sid}/runs/${run.id}/events/stream`)}
                runKey={`${sid}/${run.id}`}
                onEventsChanged={onEventsChanged}
                onApprovalRequested={handleApprovalRequested}
                onStreamEnded={handleStreamEnded}
                onContextChange={onContextChange}
                onCompactPhaseChange={setCompactPhase}
              />
            )}
            <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
              <span className="inline-flex items-center gap-1.5 font-medium">
                {isRunActive ? (
                  <Minimize2 size={13} className="shrink-0 animate-pulse text-accent" aria-hidden="true" />
                ) : compactSucceeded ? (
                  <Check size={13} className="shrink-0 text-status-success" aria-hidden="true" />
                ) : compactCancelled ? (
                  <Square size={10} className="shrink-0 fill-current text-status-warning" aria-hidden="true" />
                ) : (
                  <AlertTriangle size={13} className="shrink-0 text-status-warning" aria-hidden="true" />
                )}
                <span>{manualTitle}</span>
              </span>
              <span className="rounded bg-bg-panel/85 px-1.5 py-0.5 font-mono text-[10px] leading-none text-ink-faint">
                {sourceBadge}
              </span>
              {runModelLabel && (
                <span className="text-[11px] text-ink-muted">{runModelLabel}</span>
              )}
              {compactDelta && (
                <span
                  data-anti-compact-delta
                  className="rounded-full bg-status-success-soft/80 px-2 py-0.5 text-[11px] font-medium tabular-nums text-status-success"
                >
                  {compactDelta.text}
                </span>
              )}
              <div className="ml-auto flex shrink-0 flex-wrap items-center gap-x-2 gap-y-1 text-[11px] tabular-nums text-ink-faint">
                {isRunActive && startedMs !== null && (
                  <span className="font-mono text-[11px] text-ink-muted">
                    <LiveRunElapsed startedMs={startedMs} />
                  </span>
                )}
                {isRunActive && onCancelCompactRun && (
                  <button
                    type="button"
                    data-anti-compact-stop
                    disabled={cancelPending}
                    onClick={() => onCancelCompactRun(displayRun.id)}
                    className="ga-btn-sm rounded px-2 py-0.5 text-[11px] text-ink-muted hover:text-status-warning disabled:opacity-45"
                  >
                    停止压缩
                  </button>
                )}
                {!isRunActive && footerBits && <span>{footerBits}</span>}
                {!isRunActive && compactUsage && (
                  <span data-anti-run-usage title={compactUsage.title} className="cursor-help">
                    {compactUsage.text}
                  </span>
                )}
                {!isRunActive && !compactSucceeded && canRetryTurn && onRetryCompactRun && (
                  <button
                    type="button"
                    data-anti-compact-retry
                    onClick={() => onRetryCompactRun(displayRun)}
                    className="ga-btn-link inline-flex items-center gap-1 text-[11px] font-medium text-accent"
                  >
                    <RefreshCw size={11} aria-hidden="true" />
                    <span>重新压缩</span>
                  </button>
                )}
              </div>
            </div>
            {focusInstruction && (
              <p data-anti-compact-focus className="mt-1 text-[11px] text-ink-muted">
                聚焦要求：{focusInstruction}
              </p>
            )}
            {isRunActive && (
              <CompactLiveStatusLine
                phase={compactPhase}
                startedMs={startedMs}
                contextUsed={contextUsedHint}
              />
            )}
            {compactFailed && (displayRun.error || displayRun.error_detail) && (
              <p role="status" className="mt-1.5 text-[11px] text-status-warning">
                {displayRun.error || formatRunStatusLabel(displayRun.status)}
                {displayRun.error_detail && <span className="mt-0.5 block text-ink-muted">{displayRun.error_detail}</span>}
              </p>
            )}
            {displayRun.fallback_notice && (
              <p data-anti-fallback-notice role="status" className="mt-1.5 text-[11px] text-status-warning">
                {displayRun.fallback_notice}
              </p>
            )}
            {compactAnswer && (
              <div className="mt-1.5 border-t border-line/50 pt-1.5">
                <button
                  type="button"
                  data-anti-compact-summary-toggle
                  aria-expanded={compactSummaryOpen}
                  onClick={() => setCompactSummaryOpen(prev => !prev)}
                  className="ga-btn-link inline-flex items-center gap-1 text-[11px] text-ink-muted hover:text-ink"
                >
                  <ChevronDown
                    size={11}
                    aria-hidden="true"
                    className={clsx('transition-transform duration-150', compactSummaryOpen && 'rotate-180')}
                  />
                  <span>{compactSummaryOpen ? '收起压缩说明' : '查看压缩说明'}</span>
                </button>
                {compactSummaryOpen && (
                  <div className="mt-1.5 text-xs text-ink-muted" style={messageFontStyle}>
                    <MessageContent format="markdown" content={compactAnswer} cache />
                  </div>
                )}
              </div>
            )}
          </div>
        </article>
      )
    }

    if (isPreCompactOnly) {
      const isThresholdPre = isThresholdPreAutoCompactRun(displayRun)
      return (
        <article className="space-y-2" data-anti-turn={runIndex}>
          {showUserRow && (
            <div className="flex justify-start">
              <div className="max-w-[80%] flex items-end gap-1.5">
                <div className="min-w-0 flex flex-col items-start gap-2">
                  {userAttachments.length > 0 && <UserAttachments atts={userAttachments} />}
                  {displayUserPrompt && (
                    <div data-chat-box className={`min-w-0 max-w-full rounded-lg px-3.5 py-2.5 leading-7 shadow-[0_2px_6px_rgba(45,34,22,0.16)] ${bubbleTone('user').surfaceClass}`} style={messageFontStyle}>
                      <UserPromptContent content={displayUserPrompt} fontScalePercent={chatFontPercent(fontScale)} />
                    </div>
                  )}
                </div>
                {userTimeLabel && (
                  <span className="mb-1 shrink-0 select-none whitespace-nowrap text-[10px] leading-none text-ink-faint">
                    {userTimeLabel}
                  </span>
                )}
              </div>
            </div>
          )}
          <div
            data-anti-compact-card="pre"
            data-anti-compact-state={compactStateAttr}
            className={clsx(
              'w-full rounded-xl border px-3.5 py-2.5 text-xs',
              compactCancelled || compactFailed
                ? 'border-status-warning-line/70 bg-status-warning-soft/45 text-ink'
                : isRunActive
                  ? 'border-accent/35 bg-accent-soft/20 text-ink shadow-[0_1px_4px_rgba(45,34,22,0.06)]'
                  : 'border-line/70 bg-bg-soft/65 text-ink-muted',
            )}
          >
            {isRunActive && (
              <AntiTaskProgress
                active
                hideProcessChrome
                loadEvents={loadEvents}
                streamUrl={resolveApiUrl(`/api/anti/sessions/${sid}/runs/${run.id}/events/stream`)}
                runKey={`${sid}/${run.id}`}
                onEventsChanged={onEventsChanged}
                onApprovalRequested={handleApprovalRequested}
                onStreamEnded={handleStreamEnded}
                onContextChange={onContextChange}
                onCompactPhaseChange={setCompactPhase}
              />
            )}
            <div
              data-anti-precompact-stepper
              className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px]"
            >
              <span className="inline-flex items-center gap-1.5 font-medium">
                {isThresholdPre
                  ? <Minimize2 size={12} className={clsx('shrink-0', isRunActive ? 'animate-pulse text-accent' : '')} aria-hidden="true" />
                  : <Snowflake size={12} className={clsx('shrink-0', isRunActive ? 'animate-spin text-accent' : '')} aria-hidden="true" />}
                <span>
                  ① {isThresholdPre ? '超阈值自动压缩' : '冷启动预压缩'}{preCompactModelLabel ? ` (${preCompactModelLabel})` : ''}
                </span>
                <span className="rounded bg-bg-panel/85 px-1.5 py-0.5 text-[10px] leading-none text-ink-muted">
                  {isRunActive
                    ? '进行中'
                    : compactCancelled
                      ? '已取消'
                      : compactSucceeded
                        ? '已完成'
                        : '未成功'}
                </span>
              </span>
              <ArrowRight size={12} className="shrink-0 text-ink-faint" aria-hidden="true" />
              <span className="text-ink-faint">
                ② {hostedQueuedPrompt ? '回答原提问' : '原提问'}
              </span>
              <div className="ml-auto flex shrink-0 items-center gap-2 text-[11px] tabular-nums text-ink-faint">
                {isRunActive && startedMs !== null && (
                  <span className="font-mono text-[11px] text-ink-muted">
                    <LiveRunElapsed startedMs={startedMs} />
                  </span>
                )}
                {isRunActive && onCancelCompactRun && (
                  <button
                    type="button"
                    data-anti-compact-stop
                    disabled={cancelPending}
                    onClick={() => onCancelCompactRun(displayRun.id)}
                    title="停止预压缩，稍后可选择直接发送原提问"
                    className="ga-btn-sm rounded px-2 py-0.5 text-[11px] text-ink-muted hover:text-status-warning disabled:opacity-45"
                  >
                    停止压缩
                  </button>
                )}
              </div>
            </div>
            {isRunActive && (
              <CompactLiveStatusLine
                phase={compactPhase}
                startedMs={startedMs}
                contextUsed={contextUsedHint}
              />
            )}
            {!isRunActive && !hostedQueuedPrompt && compactFailed && (displayRun.error || displayRun.error_detail) && (
              <p role="status" className="mt-1.5 text-[11px] text-status-warning">
                {formatRunStatusLabel(displayRun.status)}{displayRun.error ? ` · ${displayRun.error}` : ''}
                {displayRun.error_detail && <span className="mt-0.5 block text-ink-muted">{displayRun.error_detail}</span>}
              </p>
            )}
            {displayRun.fallback_notice && (
              <p data-anti-fallback-notice role="status" className="mt-1.5 text-[11px] text-status-warning">
                {displayRun.fallback_notice}
              </p>
            )}
            {!isRunActive && hostedQueuedPrompt && (
              <div
                data-anti-precompact-paused-actions
                className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-status-warning-line/70 bg-bg-panel/60 px-3 py-2 text-xs text-ink"
              >
                <span className="text-[11px] text-ink-muted">
                  {compactCancelled
                    ? '预压缩已取消，原提问尚未发送。'
                    : '预压缩未完成，可直接发送原提问。'}
                </span>
                <div className="flex shrink-0 items-center gap-2">
                  {onRemoveHostedQueueItem && (
                    <button
                      type="button"
                      data-anti-precompact-discard
                      disabled={continuePending}
                      onClick={() => onRemoveHostedQueueItem(hostedQueuedPrompt.id)}
                      className="ga-btn-link text-[11px] text-ink-faint hover:text-ink disabled:opacity-50"
                    >
                      取消发送
                    </button>
                  )}
                  {onContinueAfterPreCompact && (
                    <button
                      type="button"
                      data-anti-precompact-continue
                      disabled={continuePending}
                      onClick={() => onContinueAfterPreCompact(hostedQueuedPrompt)}
                      className="ga-btn ga-btn-primary inline-flex items-center gap-1 rounded px-2.5 py-1 text-[11px] font-medium disabled:opacity-50"
                    >
                      <Play size={10} className="fill-current" aria-hidden="true" />
                      <span>继续发送</span>
                    </button>
                  )}
                </div>
              </div>
            )}
          </div>
        </article>
      )
    }

    // Standalone (unpaired) post-turn auto-compact card
    const postFooterBits = [assistantTimeLabel, compactElapsedText].filter(Boolean).join(' · ')
    return (
      <article className="space-y-1.5" data-anti-turn={runIndex}>
        <div
          data-anti-compact-card="post"
          data-anti-compact-state={compactStateAttr}
          data-anti-postcompact-status
          className={clsx(
            'w-full rounded-xl border px-3.5 py-2 text-xs',
            compactCancelled || compactFailed
              ? 'border-status-warning-line/70 bg-status-warning-soft/45 text-ink'
              : isRunActive
                ? 'border-accent/30 bg-accent-soft/20 text-ink'
                : 'border-line/70 bg-bg-soft/65 text-ink-muted',
          )}
        >
          {isRunActive && (
            <AntiTaskProgress
              active
              hideProcessChrome
              loadEvents={loadEvents}
              streamUrl={resolveApiUrl(`/api/anti/sessions/${sid}/runs/${run.id}/events/stream`)}
              runKey={`${sid}/${run.id}`}
              onEventsChanged={onEventsChanged}
              onApprovalRequested={handleApprovalRequested}
              onStreamEnded={handleStreamEnded}
              onContextChange={onContextChange}
              onCompactPhaseChange={setCompactPhase}
            />
          )}
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px]">
            <Minimize2 size={12} className={clsx('shrink-0', isRunActive ? 'animate-pulse text-accent' : '')} aria-hidden="true" />
            <span className="font-medium text-ink">
              超阈值自动压缩{postCompactModelLabel ? ` (${postCompactModelLabel})` : ''}
            </span>
            <span className="rounded bg-bg-panel/85 px-1.5 py-0.5 text-[10px] leading-none text-ink-muted">
              {isRunActive ? '进行中' : compactSucceeded ? '已完成' : compactCancelled ? '已取消' : '未成功'}
            </span>
            {compactDelta && (
              <span
                data-anti-compact-delta
                className="rounded-full bg-status-success-soft/80 px-2 py-0.5 text-[11px] font-medium tabular-nums text-status-success"
              >
                {compactDelta.text}
              </span>
            )}
            <div className="ml-auto flex shrink-0 items-center gap-2 text-[11px] tabular-nums text-ink-faint">
              {isRunActive && startedMs !== null && (
                <span className="font-mono text-ink-muted">
                  <LiveRunElapsed startedMs={startedMs} />
                </span>
              )}
              {isRunActive && onCancelCompactRun && (
                <button
                  type="button"
                  data-anti-postcompact-stop
                  disabled={cancelPending}
                  onClick={() => onCancelCompactRun(displayRun.id)}
                  className="ga-btn-link text-[11px] text-ink-faint hover:text-status-warning disabled:opacity-45"
                >
                  停止
                </button>
              )}
              {!isRunActive && postFooterBits && <span>{postFooterBits}</span>}
              {!isRunActive && compactUsage && (
                <span data-anti-run-usage title={compactUsage.title} className="cursor-help">
                  {compactUsage.text}
                </span>
              )}
            </div>
          </div>
          {isRunActive && (
            <CompactLiveStatusLine
              phase={compactPhase}
              startedMs={startedMs}
              contextUsed={contextUsedHint}
            />
          )}
          {compactFailed && (displayRun.error || displayRun.error_detail) && (
            <p role="status" className="mt-1 text-[11px] text-status-warning">
              {displayRun.error || formatRunStatusLabel(displayRun.status)}
            </p>
          )}
        </div>
      </article>
    )
  }

  return (
    <article
      className="space-y-2"
      data-anti-turn={runIndex}
      data-anti-subagent-wakeup={isSubagentWakeup ? 'true' : undefined}
    >
      {showUserRow && (
        <div className="flex justify-start">
          <div className="max-w-[80%] flex items-end gap-1.5">
            <div className="min-w-0 flex flex-col items-start gap-2">
              {userAttachments.length > 0 && <UserAttachments atts={userAttachments} />}
              {displayUserPrompt && (
                <div data-chat-box className={`min-w-0 max-w-full rounded-lg px-3.5 py-2.5 leading-7 shadow-[0_2px_6px_rgba(45,34,22,0.16)] ${bubbleTone('user').surfaceClass}`} style={messageFontStyle}>
                  <UserPromptContent content={displayUserPrompt} fontScalePercent={chatFontPercent(fontScale)} />
                </div>
              )}
            </div>
            {userTimeLabel && (
              <span className="mb-1 shrink-0 select-none whitespace-nowrap text-[10px] leading-none text-ink-faint">
                {userTimeLabel}
              </span>
            )}
          </div>
        </div>
      )}
      <div className="flex justify-start">
        <div className="w-full max-w-full min-w-0 flex flex-col items-start gap-1.5">
          <FileLinkContext.Provider value={antiFileLinkContext}>
            <div
              data-chat-box
              className={clsx(
                'group/msg w-full min-w-0 max-w-full relative rounded-lg px-3.5 py-3 shadow-[0_2px_6px_rgba(45,34,22,0.13)]',
                bubbleTone('assistant').surfaceClass,
              )}
            >
              <div data-chat-box-chrome className="mb-2 flex min-h-6 select-none flex-wrap items-center gap-x-2.5 gap-y-1.5 text-[11px] font-medium text-ink-muted">
                <span className="inline-flex shrink-0 items-center gap-1.5">
                  <span className="h-1.5 w-1.5 rounded-full bg-accent" />
                  <span>Agy Agent</span>
                  {isSubagentWakeup && (
                    <span
                      data-anti-subagent-wakeup-badge
                      className="rounded bg-accent-soft/60 px-1.5 py-0.5 text-[10px] font-medium leading-none text-accent"
                    >
                      子代理自动汇总
                    </span>
                  )}
                </span>
                {hasHeaderPills && (
                  <div
                    data-anti-header-pills
                    className="ml-2 inline-flex min-w-0 flex-wrap items-center gap-2 border-l border-line/65 pl-3.5"
                  >
                    {subagentPill && <AntiSubagentStrip {...subagentPill} />}
                    {showProcessPill && (
                      <button
                        type="button"
                        data-anti-process-toggle
                        aria-expanded={processOpen}
                        aria-label={processOpen ? '收起执行记录' : '展开执行记录'}
                        title={processOpen ? '收起执行记录' : '查看执行记录'}
                        onClick={() => {
                          if (!processOpen) onBeforeExpand?.()
                          setProcessOpen(prev => !prev)
                        }}
                        className={clsx(
                          'inline-flex h-[22px] shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] font-medium leading-none transition-colors',
                          processOpen
                            ? 'border-accent/45 bg-accent-soft/55 text-accent hover:bg-accent-soft/75'
                            : 'border-line/75 bg-bg-soft/85 text-ink-muted hover:border-accent/45 hover:bg-bg-card hover:text-ink',
                        )}
                      >
                        <ListTree size={11} className="shrink-0" aria-hidden="true" />
                        <span className="whitespace-nowrap">执行记录</span>
                        {processMeta.stepCount > 0 && (
                          <span className={clsx('tabular-nums text-[10px]', processOpen ? 'text-accent/85' : 'text-ink-faint')}>
                            {processMeta.stepCount}
                          </span>
                        )}
                        <ChevronDown
                          size={11}
                          aria-hidden="true"
                          className={clsx('shrink-0 opacity-75 transition-transform duration-150', processOpen && 'rotate-180')}
                        />
                      </button>
                    )}
                    {showChecklistPill && (
                      <button
                        type="button"
                        data-anti-checklist-toggle={checklistSummary.statusTag}
                        aria-expanded={checklistExpanded}
                        aria-label={checklistExpanded ? '收起任务进度清单' : '展开任务进度清单'}
                        title={checklistExpanded ? '收起任务进度清单' : checklistSummary.headline}
                        onClick={() => {
                          userToggledChecklistRef.current = true
                          if (!checklistExpanded) onBeforeExpand?.()
                          setChecklistExpanded(prev => !prev)
                        }}
                        className={clsx(
                          'inline-flex h-[22px] shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] font-medium leading-none transition-colors',
                          checklistSummary.failedStep
                            ? clsx(
                                'border-status-danger-line bg-status-danger-soft text-status-danger hover:border-status-danger',
                                checklistExpanded && 'ring-1 ring-status-danger/35',
                              )
                            : checklistSummary.allCompleted && !isRunActive
                              ? clsx(
                                  'border-status-success-line bg-status-success-soft text-status-success hover:border-status-success',
                                  checklistExpanded && 'ring-1 ring-status-success/35',
                                )
                              : checklistExpanded
                                ? 'border-accent/45 bg-accent-soft/55 text-accent hover:bg-accent-soft/75'
                                : 'border-line/75 bg-bg-soft/85 text-ink-muted hover:border-accent/45 hover:bg-bg-card hover:text-ink',
                        )}
                      >
                        {checklistSummary.failedStep ? (
                          <AlertCircle size={11} className="shrink-0 text-status-danger" aria-hidden="true" />
                        ) : checklistSummary.allCompleted && !isRunActive ? (
                          <Flag size={11} className="shrink-0 text-status-success" aria-hidden="true" />
                        ) : (
                          <ListChecks size={11} className="shrink-0" aria-hidden="true" />
                        )}
                        <span className="whitespace-nowrap">
                          {checklistSummary.failedStep
                            ? '任务异常'
                            : checklistSummary.allCompleted && !isRunActive
                              ? '任务已完成'
                              : '任务进度'}
                        </span>
                        <span
                          data-anti-checklist-counter
                          className={clsx(
                            'tabular-nums text-[10px]',
                            checklistSummary.failedStep
                              ? 'text-status-danger/85'
                              : checklistSummary.allCompleted && !isRunActive
                                ? 'text-status-success/85'
                                : checklistExpanded
                                  ? 'text-accent/85'
                                  : 'text-ink-faint',
                          )}
                        >
                          {checklistSummary.doneCount}/{checklistSummary.total}
                        </span>
                        <ChevronDown
                          size={11}
                          aria-hidden="true"
                          className={clsx('shrink-0 opacity-75 transition-transform duration-150', checklistExpanded && 'rotate-180')}
                        />
                      </button>
                    )}
                    {showProgressPill && (
                      <button
                        type="button"
                        data-anti-progress-toggle
                        aria-expanded={progressExpanded}
                        aria-label={progressExpanded ? '收起过程输出' : '展开过程输出'}
                        title={progressExpanded ? '收起过程输出' : `查看过程输出（${headerProgressCount} 条）`}
                        onClick={() => {
                          userToggledProgressRef.current = true
                          if (!progressExpanded) onBeforeExpand?.()
                          setProgressExpanded(prev => !prev)
                        }}
                        className={clsx(
                          'inline-flex h-[22px] shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] font-medium leading-none transition-colors',
                          progressExpanded
                            ? 'border-accent/45 bg-accent-soft/55 text-accent hover:bg-accent-soft/75'
                            : 'border-line/75 bg-bg-soft/85 text-ink-muted hover:border-accent/45 hover:bg-bg-card hover:text-ink',
                        )}
                      >
                        <MessageSquareText size={11} className="shrink-0" aria-hidden="true" />
                        <span className="whitespace-nowrap">过程输出</span>
                        <span className={clsx('tabular-nums text-[10px]', progressExpanded ? 'text-accent/85' : 'text-ink-faint')}>
                          {headerProgressCount}
                        </span>
                        <ChevronDown
                          size={11}
                          aria-hidden="true"
                          className={clsx('shrink-0 opacity-75 transition-transform duration-150', progressExpanded && 'rotate-180')}
                        />
                      </button>
                    )}
                  </div>
                )}
                {!isRunActive && !isPreCompactOnly && (displayRun.answer?.trim() || (displayRun.status !== 'success' && displayRun.status !== 'rate_limited' && canRetryTurn)) && (
                  <div className="ml-auto pointer-events-none flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover/msg:pointer-events-auto group-hover/msg:opacity-100 group-focus-within/msg:pointer-events-auto group-focus-within/msg:opacity-100 [@media(hover:none)]:pointer-events-auto [@media(hover:none)]:opacity-100">
                    {displayRun.status !== 'success' && displayRun.status !== 'rate_limited' && canRetryTurn && !isSubagentWakeup && (displayRun.prompt?.trim() || (displayRun.attachments?.length ?? 0) > 0 || (displayRun.references?.length ?? 0) > 0) && (
                      <button
                        type="button"
                        data-anti-retry-turn
                        className="ga-btn-link inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-ink-muted hover:text-accent"
                        title="使用相同输入重新发送本轮"
                        onClick={() => onRetryTurn(displayRun)}
                      >
                        <RefreshCw size={11} aria-hidden="true" />
                        <span>重试</span>
                      </button>
                    )}
                    {displayRun.answer?.trim() && (
                      <ReplyActions text={displayRun.answer} engine="anti" project={project} canSave={displayRun.status === 'success'} />
                    )}
                  </div>
                )}
              </div>
              {isPreCompactOnly && (() => {
                const isThresholdPre = isThresholdPreAutoCompactRun(displayRun)
                return (
                  <div
                    data-anti-precompact-stepper
                    className={clsx(
                      'mb-2.5 flex flex-wrap items-center gap-2 rounded-lg border px-2.5 py-1.5 text-[11px]',
                      isCancelledStatus(displayRun.status)
                        ? 'border-status-warning-line/70 bg-status-warning-soft/55 text-status-warning'
                        : isRunActive
                          ? 'border-accent/30 bg-accent-soft/35 text-ink'
                          : 'border-line/65 bg-bg-soft/65 text-ink-muted',
                    )}
                  >
                    <span className="inline-flex items-center gap-1.5 font-medium">
                      {isThresholdPre
                        ? <Minimize2 size={12} className={clsx('shrink-0', isRunActive ? 'animate-pulse text-accent' : '')} aria-hidden="true" />
                        : <Snowflake size={12} className={clsx('shrink-0', isRunActive ? 'animate-spin text-accent' : '')} aria-hidden="true" />}
                      <span>
                        ① {isThresholdPre ? '超阈值自动压缩' : '冷启动预压缩'}{preCompactModelLabel ? ` (${preCompactModelLabel})` : ''}
                      </span>
                      <span className="rounded bg-bg-panel/80 px-1.5 py-0.5 text-[10px] leading-none text-ink-muted">
                        {isRunActive
                          ? '进行中'
                          : isCancelledStatus(displayRun.status)
                            ? '已取消'
                            : '未成功'}
                      </span>
                    </span>
                    <ArrowRight size={12} className="shrink-0 text-ink-faint" aria-hidden="true" />
                    <span className="text-ink-faint">
                      ② {hostedQueuedPrompt ? '回答原提问' : '原提问'}
                    </span>
                  </div>
                )
              })()}
              {isPostCompactOnly && (
                <div
                  data-anti-postcompact-status
                  className={clsx(
                    'mb-2.5 flex flex-wrap items-center gap-2 rounded-lg border px-2.5 py-1.5 text-[11px]',
                    isCancelledStatus(displayRun.status) || (!isRunActive && displayRun.status !== 'success')
                      ? 'border-status-warning-line/70 bg-status-warning-soft/55 text-status-warning'
                      : isRunActive
                        ? 'border-accent/30 bg-accent-soft/35 text-ink'
                        : 'border-line/65 bg-bg-soft/65 text-ink-muted',
                  )}
                >
                  <Minimize2 size={12} className={clsx('shrink-0', isRunActive ? 'animate-pulse text-accent' : '')} aria-hidden="true" />
                  <span className="font-medium">
                    超阈值自动压缩{postCompactModelLabel ? ` (${postCompactModelLabel})` : ''}
                  </span>
                  <span className="rounded bg-bg-panel/80 px-1.5 py-0.5 text-[10px] leading-none text-ink-muted">
                    {isRunActive
                      ? '进行中'
                      : displayRun.status === 'success'
                        ? '已完成'
                        : isCancelledStatus(displayRun.status)
                          ? '已取消'
                          : '未成功'}
                  </span>
                </div>
              )}
              {(!isRunActive || Boolean(displayRun.error || displayRun.error_detail)) && displayRun.status !== 'success' && !isCancelledStatus(displayRun.status) && !(isPreCompactOnly && hostedQueuedPrompt) && (
                <p role="status" className="mb-2 text-xs text-ink-muted">
                  {formatRunStatusLabel(displayRun.status)}{displayRun.error ? ` · ${displayRun.error}` : ''}
                  {displayRun.error_detail && <span className="mt-1 block text-sm text-ink">{displayRun.error_detail}</span>}
                </p>
              )}
              {displayRun.fallback_notice && (
                <p data-anti-fallback-notice role="status" className="mb-2 rounded-md border border-status-warning-line/60 bg-status-warning-soft/60 px-2.5 py-1.5 text-[11px] text-status-warning">
                  {displayRun.fallback_notice}
                </p>
              )}
              <div style={messageFontStyle}>
                <FileTransferConclusion.Provider value={!isRunActive && !isPreCompactOnly && displayRun.status === 'success' ? antiTransferContext : null}>
                  <AntiTaskProgress
                    active={isRunActive}
                    loadEvents={loadEvents}
                    streamUrl={isRunActive ? resolveApiUrl(`/api/anti/sessions/${sid}/runs/${run.id}/events/stream`) : undefined}
                    runKey={`${sid}/${run.id}`}
                    fallbackChecklist={fallbackChecklist}
                    processOpen={processOpen}
                    onProcessOpenChange={setProcessOpen}
                    hideProcessSummary={!isRunActive}
                    checklistExpanded={checklistExpanded}
                    onChecklistExpandedChange={(open) => {
                      userToggledChecklistRef.current = true
                      setChecklistExpanded(open)
                    }}
                    onBeforeExpand={onBeforeExpand}
                    onProcessMetaChange={setProcessMeta}
                    onChecklistChange={setChecklistState}
                    onEventsChanged={onEventsChanged}
                    onApprovalRequested={handleApprovalRequested}
                    onWaitStateChange={isRunActive ? onWaitStateChange : undefined}
                    onContextChange={isRunActive ? onContextChange : undefined}
                    onStreamEnded={handleStreamEnded}
                    inlineLiveThought
                    renderBeforeProcess={(partial, liveProgressMessages, liveWait, awaitingFirstActivity, hasVisibleSteps) => {
                      const persistedProgress = displayRun.progress_messages ?? []
                      const liveTrailing = isRunActive && partial.trim() ? partial : ''
                      const progressCount = isRunActive
                        ? liveProgressMessages.length + (liveTrailing ? 1 : 0)
                        : (persistedProgress.length > 0 ? persistedProgress.length : liveProgressMessages.length)
                      const { wait, placement } = resolveBannerPlacement({
                        isRunActive,
                        hasApproval: Boolean(approval),
                        runStatus: displayRun.status,
                        liveWait,
                        awaitingFirstActivity,
                        hasVisibleSteps,
                        hasProgress: progressCount > 0,
                        hasPartial: Boolean(partial.trim()),
                      })
                      return placement === 'before-process'
                        ? <AntiLiveWaitBanner wait={wait} startedMs={startedMs} className="mb-2.5" />
                        : null
                    }}
                  >
                    {(partial, liveProgressMessages, liveWait, awaitingFirstActivity, hasVisibleSteps, hasVisibleChecklist, liveThoughtTicker) => {
                      const persistedProgress = displayRun.progress_messages ?? []
                      const liveTrailing = isRunActive && partial.trim() ? partial : ''
                      const progressMessages = isRunActive
                        ? (liveTrailing ? [...liveProgressMessages, liveTrailing] : liveProgressMessages)
                        : (persistedProgress.length > 0 ? persistedProgress : liveProgressMessages)
                      const finalAnswer = isRunActive ? '' : (displayRun.answer ?? partial)
                      const hasProgress = progressMessages.length > 0
                      const isSuccess = displayRun.status === 'success'
                      const showFinal = !isRunActive && Boolean(finalAnswer.trim())
                      const liveOutputActive = isRunActive && Boolean(liveTrailing) && !approval
                      const canCollapseProgress = hasPersistedFinalAnswer
                      const showProgressSection = hasProgress && (!canCollapseProgress || progressExpanded)
                      const hasVisibleProcessContent = showProgressSection || (!isRunActive && processOpen) || hasVisibleChecklist
                      const { wait: bannerWait, placement } = resolveBannerPlacement({
                        isRunActive,
                        hasApproval: Boolean(approval),
                        runStatus: displayRun.status,
                        liveWait,
                        awaitingFirstActivity,
                        hasVisibleSteps,
                        hasProgress,
                        hasPartial: Boolean(partial.trim()),
                      })
                      return <>
                        {showProgressSection && (
                          <section
                            data-anti-progress-outputs
                            aria-label="过程阶段输出"
                            className={clsx(
                              showFinal ? 'mb-3' : 'mb-1',
                              'rounded-lg border border-line/65 bg-bg-soft/65 px-3 py-2.5 shadow-[inset_0_1px_0_rgba(255,250,232,0.45)]',
                            )}
                          >
                            <div className="mb-1.5 flex items-center justify-between gap-2 text-[11px] font-medium text-ink-faint">
                              <span className="inline-flex items-center gap-1.5">
                                <span>过程输出</span>
                                {liveOutputActive && (
                                  <span className="inline-flex items-center gap-1 rounded-full bg-accent-soft/75 px-1.5 py-0.5 text-[10px] font-medium leading-none text-accent">
                                    <span aria-hidden="true" className="h-1.5 w-1.5 animate-pulse rounded-full bg-accent" />
                                    实时输出
                                  </span>
                                )}
                                {canCollapseProgress && (
                                  <span className="tabular-nums">· {progressMessages.length} 条</span>
                                )}
                              </span>
                              {canCollapseProgress ? (
                                <button
                                  type="button"
                                  onClick={collapseProgress}
                                  className="ga-btn-link text-[11px] text-ink-faint hover:text-ink"
                                >
                                  收起
                                </button>
                              ) : (
                                <span className="tabular-nums">{progressMessages.length} 条</span>
                              )}
                            </div>
                            <ul className="list-disc space-y-1.5 pl-4 text-ink-muted marker:text-accent/65">
                              {progressMessages.map((msg, idx) => {
                                const isLiveItem = isRunActive && Boolean(liveTrailing) && idx === progressMessages.length - 1
                                return (
                                  <li
                                    key={idx}
                                    data-anti-progress-live={isLiveItem ? 'true' : undefined}
                                    className={clsx(
                                      'anti-progress-item min-w-0',
                                      isLiveItem && 'anti-progress-item-live',
                                      isLiveItem && !approval && 'cursor-blink',
                                    )}
                                  >
                                    <MessageContent format="markdown" content={msg} cache={!isLiveItem} />
                                  </li>
                                )
                              })}
                            </ul>
                          </section>
                        )}
                        {showFinal && (
                          <div data-anti-final-answer className={clsx(hasVisibleProcessContent && 'pt-0.5')}>
                            {isSuccess && hasVisibleProcessContent && <FinalConclusionDivider />}
                            <MessageContent format="markdown" content={finalAnswer} cache />
                          </div>
                        )}
                        {liveThoughtTicker}
                        {placement === 'after-progress' && (
                          <AntiLiveWaitBanner wait={bannerWait} startedMs={startedMs} className="mt-2" />
                        )}
                      </>
                    }}
                  </AntiTaskProgress>
                </FileTransferConclusion.Provider>
              </div>
              <AntiArtifactBar sessionId={sid} artifacts={artifacts} />
              {isPreCompactOnly && !isRunActive && hostedQueuedPrompt && (
                <div
                  data-anti-precompact-paused-actions
                  className="mt-2.5 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-status-warning-line/70 bg-status-warning-soft/55 px-3 py-2 text-xs text-ink"
                >
                  <span className="text-[11px] text-ink-muted">
                    {isCancelledStatus(displayRun.status)
                      ? '预压缩已取消，原提问尚未发送。'
                      : '预压缩未完成，可直接发送原提问。'}
                  </span>
                  <div className="flex shrink-0 items-center gap-2">
                    {onRemoveHostedQueueItem && (
                      <button
                        type="button"
                        data-anti-precompact-discard
                        disabled={continuePending}
                        onClick={() => onRemoveHostedQueueItem(hostedQueuedPrompt.id)}
                        className="ga-btn-link text-[11px] text-ink-faint hover:text-ink disabled:opacity-50"
                      >
                        取消发送
                      </button>
                    )}
                    {onContinueAfterPreCompact && (
                      <button
                        type="button"
                        data-anti-precompact-continue
                        disabled={continuePending}
                        onClick={() => onContinueAfterPreCompact(hostedQueuedPrompt)}
                        className="ga-btn ga-btn-primary inline-flex items-center gap-1 rounded px-2.5 py-1 text-[11px] font-medium disabled:opacity-50"
                      >
                        <Play size={10} className="fill-current" aria-hidden="true" />
                        <span>继续发送</span>
                      </button>
                    )}
                  </div>
                </div>
              )}
              {isRunActive && approval && (
                <div
                  data-anti-approval-inline-hint
                  className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-accent/35 bg-bg-soft/75 px-3 py-2 text-xs text-ink-muted"
                >
                  <span className="inline-flex min-w-0 items-center gap-1.5">
                    <ShieldAlert size={14} className="shrink-0 text-accent" aria-hidden="true" />
                    <span className="truncate">
                      {approval.prompt_type === 'question' ? '等待你的选择：' : '等待审批确认：'}
                      <span className="font-medium text-ink">{approval.title}</span>
                    </span>
                  </span>
                  <button
                    type="button"
                    className="ga-btn-link shrink-0 text-[11px] font-medium text-accent"
                    onClick={() => onJumpToApproval(approval.id)}
                  >
                    查看下方操作栏
                  </button>
                </div>
              )}
              {isCancelledStatus(displayRun.status) && !(isPreCompactOnly && hostedQueuedPrompt) && (
                <p className="mt-2 flex items-center gap-1.5 text-xs italic leading-5 text-status-warning-muted">
                  <Square size={10} className="shrink-0 fill-current" aria-hidden="true" />
                  <span>任务中止</span>
                </p>
              )}
            </div>
          </FileLinkContext.Provider>
          {isPostCompactActive && effectivePostCompact && (
            <AntiPostCompactLiveStrip
              sid={sid}
              postCompactRun={effectivePostCompact}
              modelLabel={postCompactModelLabel}
              contextUsed={contextUsedHint}
              cancelPending={cancelPending}
              onEventsChanged={onEventsChanged}
              onTurnApprovalRequested={onTurnApprovalRequested}
              onTurnStreamEnded={onTurnStreamEnded}
              onContextChange={onContextChange}
              onCancelCompact={onCancelCompactRun}
            />
          )}
          {(metaParts.length > 0 || usageInfo || completedCompactItems.length > 0) && (
            <div className="flex select-none flex-wrap items-center gap-x-1.5 gap-y-0.5 px-0.5 text-[10px] leading-4 tabular-nums text-ink-faint">
              {metaParts.length > 0 && (
                <span>
                  {metaParts.map((part, idx) => (
                    <Fragment key={idx}>{idx > 0 ? ' · ' : null}{part}</Fragment>
                  ))}
                </span>
              )}
              {metaParts.length > 0 && usageInfo && <span aria-hidden="true">·</span>}
              {usageInfo && (
                <span data-anti-run-usage title={usageInfo.title} className="cursor-help">
                  {usageInfo.text}
                </span>
              )}
              {completedCompactItems.length > 0 && (
                <>
                  {(metaParts.length > 0 || usageInfo) && <span aria-hidden="true">·</span>}
                  <span data-anti-compact-inline className="inline-flex flex-wrap items-center gap-x-1 gap-y-0.5">
                    <button
                      type="button"
                      data-anti-compact-toggle
                      data-anti-compact-status={anyCompactFailed ? 'warning' : 'success'}
                      aria-expanded={compactInlineExpanded}
                      aria-label={compactToggleTitle}
                      title={compactToggleTitle}
                      onClick={() => setCompactInlineExpanded(prev => !prev)}
                      className={clsx(
                        'inline-flex items-center gap-0.5 rounded px-1 py-0.5 align-middle transition-colors',
                        anyCompactFailed
                          ? 'text-status-warning hover:bg-status-warning-soft/60'
                          : compactInlineExpanded
                            ? 'bg-accent-soft/50 text-accent'
                            : 'text-ink-faint hover:bg-bg-soft hover:text-ink',
                      )}
                    >
                      <Minimize2 size={11} aria-hidden="true" />
                    </button>
                    {compactInlineExpanded && (
                      <span
                        data-anti-compact-inline-details
                        className={clsx(
                          'inline-flex flex-wrap items-center gap-x-1.5 gap-y-0.5',
                          anyCompactFailed ? 'text-status-warning' : 'text-ink-muted',
                        )}
                      >
                        {completedCompactItems.map((item, idx) => (
                          <Fragment key={item.run.id}>
                            {idx > 0 && <span aria-hidden="true">;</span>}
                            <span title={item.usageTitle}>{item.inlineText}</span>
                          </Fragment>
                        ))}
                      </span>
                    )}
                  </span>
                </>
              )}
            </div>
          )}
        </div>
      </div>
    </article>
  )
})

const AntiComposerBanners = memo(function AntiComposerBanners({
  current,
  activeApprovalId,
  healthyWaitState,
  hasWorkingSubagents = false,
  lastActivityAtRef,
  activityNotifyRef,
  canForceStop,
  recoveryDismissed,
  showUncertainSendNotice,
  isRateLimited,
  rateLimitDismissed,
  queryErrorMessage,
  dismissedQueryError,
  cancelSubagentConfirmOpen,
  subagentCount,
  sendPending,
  cancelPending,
  cancelForce,
  resetAcpPending,
  switchAndRetryPending,
  fallbackProfile,
  rateLimitResetHint,
  onConfirmStopSubagents,
  onCancelStopSubagents,
  onRetryUncertain,
  onAbandonUncertain,
  onForceCancel,
  onForceResetAcp,
  onDismissRecovery,
  onSwitchAndRetry,
  onOpenProfiles,
  onDismissRateLimit,
  onRetryQueries,
  onDismissQueryError,
}: {
  current: Run | undefined
  activeApprovalId: string | null
  healthyWaitState: AntiLiveWaitState | null
  hasWorkingSubagents?: boolean
  lastActivityAtRef: MutableRefObject<number>
  activityNotifyRef: MutableRefObject<(() => void) | null>
  canForceStop: boolean
  recoveryDismissed: boolean
  showUncertainSendNotice: boolean
  isRateLimited: boolean
  rateLimitDismissed: boolean
  queryErrorMessage: string | null
  dismissedQueryError: string | null
  cancelSubagentConfirmOpen: boolean
  subagentCount: number
  sendPending: boolean
  cancelPending: boolean
  cancelForce: boolean
  resetAcpPending: boolean
  switchAndRetryPending: boolean
  fallbackProfile: ReturnType<typeof pickBestFallbackProfile>
  rateLimitResetHint: string | null
  onConfirmStopSubagents: () => void
  onCancelStopSubagents: () => void
  onRetryUncertain: () => void
  onAbandonUncertain: () => void
  onForceCancel: () => void
  onForceResetAcp: () => void
  onDismissRecovery: () => void
  onSwitchAndRetry: (profileId: string) => void
  onOpenProfiles: () => void
  onDismissRateLimit: () => void
  onRetryQueries: () => void
  onDismissQueryError: (msg: string) => void
}) {
  const [silentNow, setSilentNow] = useState(Date.now)
  useEffect(() => {
    if (!current || activeApprovalId) return
    let timer: number | null = null
    const start = () => {
      if (timer !== null) return
      setSilentNow(Date.now())
      timer = window.setInterval(() => setSilentNow(Date.now()), 5000)
    }
    const stop = () => {
      if (timer !== null) {
        window.clearInterval(timer)
        timer = null
      }
    }
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') stop()
      else start()
    }
    if (typeof document === 'undefined' || document.visibilityState !== 'hidden') start()
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility)
    return () => {
      stop()
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [current, activeApprovalId])
  const isCompactCurrent = isAnyCompactRun(current)
  const silentSeconds = current && !activeApprovalId ? Math.max(0, Math.floor((silentNow - lastActivityAtRef.current) / 1000)) : 0
  const silentStuckThreshold = isCompactCurrent
    ? COMPACT_SILENT_STUCK_SECONDS
    : healthyWaitState || hasWorkingSubagents || current?.status === 'queued' || current?.status === 'submitting'
      ? 240
      : SILENT_STUCK_SECONDS
  const isSilentStuck = silentSeconds >= silentStuckThreshold
  const isSilentStuckRef = useRef(isSilentStuck)
  isSilentStuckRef.current = isSilentStuck
  useEffect(() => {
    activityNotifyRef.current = () => {
      if (isSilentStuckRef.current) setSilentNow(Date.now())
    }
    return () => {
      activityNotifyRef.current = null
    }
  }, [activityNotifyRef])
  const showRecoveryBar = Boolean(current && (canForceStop || isSilentStuck))
  const showRecoveryNotice = !showUncertainSendNotice && Boolean(showRecoveryBar && current && !recoveryDismissed)
  const showRateLimitNotice = !showUncertainSendNotice && !showRecoveryNotice && Boolean(isRateLimited && !rateLimitDismissed)
  const showQueryErrorNotice = !showUncertainSendNotice && !showRecoveryNotice && !showRateLimitNotice
    && Boolean(queryErrorMessage && dismissedQueryError !== queryErrorMessage)

  return (
    <>
      {cancelSubagentConfirmOpen && current ? (
        <div
          data-anti-cancel-subagent-confirm
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-t-xl border-b border-status-warning-line/70 bg-status-warning-soft/75 px-3 py-1.5 text-xs text-ink"
        >
          <span className="inline-flex min-w-0 flex-1 items-center gap-1.5 text-status-warning">
            <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0">
              当前有 {subagentCount || 1} 个子代理仍在运行，停止本轮将同时中止这些子代理，确认停止？
            </span>
          </span>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              className="ga-btn-sm-danger"
              onClick={onConfirmStopSubagents}
            >
              确认停止
            </button>
            <button
              type="button"
              className="ga-btn-sm"
              onClick={onCancelStopSubagents}
            >
              继续等待
            </button>
          </div>
        </div>
      ) : null}
      {!(cancelSubagentConfirmOpen && current) && showUncertainSendNotice && (
        <div
          data-anti-uncertain-send-bar
          role="status"
          className="flex flex-wrap items-center justify-between gap-2 rounded-t-xl border-b border-status-warning-line/55 bg-status-warning-soft/50 px-3 py-1.5 text-xs text-ink"
        >
          <span className="inline-flex min-w-0 flex-1 items-center gap-1.5 text-status-warning">
            <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0">无法确认请求是否已送达，重试将沿用同一请求</span>
          </span>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              className="ga-btn-sm-primary"
              disabled={sendPending}
              onClick={onRetryUncertain}
            >
              重试
            </button>
            <button
              type="button"
              className="ga-btn-link px-1.5 py-0.5 text-[11px] text-ink-muted hover:text-ink"
              onClick={onAbandonUncertain}
            >
              继续编辑
            </button>
          </div>
        </div>
      )}
      {!(cancelSubagentConfirmOpen && current) && showRecoveryNotice && current && (
        <div
          data-anti-force-stop-bar
          role="status"
          className="flex flex-wrap items-center justify-between gap-2 rounded-t-xl border-b border-status-warning-line/55 bg-status-warning-soft/50 px-3 py-1.5 text-xs text-ink"
        >
          <span className="inline-flex min-w-0 flex-1 items-center gap-1.5 text-status-warning">
            <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0">
              {isCompactCurrent
                ? (canForceStop
                    ? '上下文压缩暂未响应停止，可强制终止（保留原上下文）'
                    : `上下文压缩已持续 ${silentSeconds}s 尚未返回，上下文较大可能仍在整理或已卡住`)
                : (canForceStop
                    ? '任务暂未响应停止，可强制终止（保留上下文）'
                    : `已 ${silentSeconds}s 无新输出，可能已卡住（保留上下文）`)}
            </span>
          </span>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              className="ga-btn-sm-danger"
              disabled={cancelPending && cancelForce}
              onClick={onForceCancel}
            >
              {cancelPending && cancelForce ? '强制终止中…' : '强制终止'}
            </button>
            <button
              type="button"
              className="ga-btn-link-muted px-1.5 py-0.5 text-[11px]"
              disabled={resetAcpPending}
              onClick={onForceResetAcp}
            >
              {resetAcpPending ? '重连中…' : '强制重连 ACP'}
            </button>
            <CloseIconButton
              label="关闭提示"
              title="暂时隐藏提示"
              variant="compact"
              iconSize={13}
              className="rounded-md"
              onClick={onDismissRecovery}
            />
          </div>
        </div>
      )}
      {!(cancelSubagentConfirmOpen && current) && showRateLimitNotice && (
        <div
          data-anti-rate-limit-switch
          role="status"
          className="flex flex-wrap items-center justify-between gap-2 rounded-t-xl border-b border-status-warning-line/55 bg-status-warning-soft/50 px-3 py-1.5 text-xs text-ink"
        >
          <span className="inline-flex min-w-0 flex-1 items-center gap-1.5 text-status-warning">
            <AlertTriangle size={14} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0">
              当前账号额度受限{rateLimitResetHint ? `（${rateLimitResetHint}）` : ''}，可切换账号继续当前上下文
            </span>
          </span>
          <div className="flex shrink-0 flex-wrap items-center gap-1.5">
            {fallbackProfile && (
              <button
                type="button"
                className="ga-btn-sm-primary shrink-0"
                disabled={switchAndRetryPending || Boolean(current)}
                onClick={() => onSwitchAndRetry(fallbackProfile.profile.id)}
              >
                {switchAndRetryPending
                  ? '切换重试中…'
                  : `一键切换到「${fallbackProfile.profile.name}」${typeof fallbackProfile.pct === 'number' ? `（剩余 ${fallbackProfile.pct}%）` : ''}并重试`}
              </button>
            )}
            <button type="button" className="ga-btn-warning-sm shrink-0" onClick={onOpenProfiles}>
              切换可用账号
            </button>
            <CloseIconButton
              label="关闭提示"
              title="关闭提示"
              variant="compact"
              iconSize={13}
              className="rounded-md"
              onClick={onDismissRateLimit}
            />
          </div>
        </div>
      )}
      {!(cancelSubagentConfirmOpen && current) && showQueryErrorNotice && queryErrorMessage && (
        <div
          data-anti-query-error-bar
          role="alert"
          className="flex items-center justify-between gap-2 rounded-t-xl border-b border-status-danger-line/55 bg-status-danger-soft/50 px-3 py-1.5 text-xs text-status-danger"
        >
          <span className="inline-flex min-w-0 flex-1 items-center gap-1.5">
            <AlertCircle size={14} className="shrink-0" aria-hidden="true" />
            <span className="min-w-0 truncate" title={queryErrorMessage}>{queryErrorMessage}</span>
          </span>
          <div className="flex shrink-0 items-center gap-1.5">
            <button
              type="button"
              className="ga-btn-sm"
              onClick={onRetryQueries}
            >
              重试
            </button>
            <CloseIconButton
              label="关闭提示"
              title="关闭提示"
              variant="compact"
              iconSize={13}
              className="rounded-md"
              onClick={() => onDismissQueryError(queryErrorMessage)}
            />
          </div>
        </div>
      )}
    </>
  )
})

const AntiComposerInput = memo(function AntiComposerInput({
  draftKey,
  effectiveProfileId,
  hasConversation,
  composerWrapRef,
  hasCurrent,
  hasPending,
  isCompacting = false,
  isActiveQuestion,
  activeApprovalId,
  canNativeSteer,
  historyIsSuccess,
  sendIsPending,
  sendIsError,
  replyingQuestion,
  approveIsPending,
  steerIsPending,
  enqueueIsPending,
  hasLiveSubagents,
  canForceStop,
  composerStopActive,
  composerStopState,
  isStoppingPending,
  pendingCancelling,
  cancelIsPending,
  cancelForce,
  submitAccessory,
  onSubmit,
  onReplyToQuestion,
  onQueueCurrentInput,
  onSteerCurrentInput,
  onStop,
}: {
  draftKey: string
  effectiveProfileId: string
  hasConversation: boolean
  composerWrapRef: RefObject<HTMLDivElement>
  hasCurrent: boolean
  hasPending: boolean
  isCompacting?: boolean
  isActiveQuestion: boolean
  activeApprovalId: string | null
  canNativeSteer: boolean
  historyIsSuccess: boolean
  sendIsPending: boolean
  sendIsError: boolean
  replyingQuestion: boolean
  approveIsPending: boolean
  steerIsPending: boolean
  enqueueIsPending: boolean
  hasLiveSubagents: boolean
  canForceStop: boolean
  composerStopActive: boolean
  composerStopState: 'idle' | 'stopping' | 'force'
  isStoppingPending: boolean
  pendingCancelling: boolean
  cancelIsPending: boolean
  cancelForce: boolean
  submitAccessory: ReactNode
  onSubmit: () => void
  onReplyToQuestion: () => void
  onQueueCurrentInput: () => void
  onSteerCurrentInput: () => void
  onStop: () => void
}) {
  const prompt = useDraftStore(state => state.texts[draftKey] ?? '')
  const attachments = useDraftStore(state => state.attachments[draftKey] ?? EMPTY_ATTACHMENTS)
  const setPrompt = useCallback((value: string) => useDraftStore.getState().setText(draftKey, value), [draftKey])
  const setAttachments = useCallback((value: PasteAttachment[]) => useDraftStore.getState().setAttachments(draftKey, value), [draftKey])
  const [slashActiveIndex, setSlashActiveIndex] = useState(0)
  const [dismissedSlashText, setDismissedSlashText] = useState<string | null>(null)

  const slashMatch = /^\/(\S*)$/.exec(prompt.trimStart())
  const slashQuery = slashMatch ? slashMatch[1].toLowerCase() : ''
  const showSlashMenu = !hasPending && Boolean(slashMatch) && dismissedSlashText !== prompt
  const commands = useQuery({
    queryKey: ['anti-commands', effectiveProfileId],
    enabled: Boolean(effectiveProfileId && (showSlashMenu || hasConversation)),
    queryFn: ({ signal }) => antiApi.commands(signal),
    staleTime: 60_000,
    retry: false,
  })
  const { refetch: refetchCommands } = commands
  const prevShowSlashRef = useRef(false)
  useEffect(() => {
    const openedNow = showSlashMenu && !prevShowSlashRef.current
    prevShowSlashRef.current = showSlashMenu
    if (openedNow && effectiveProfileId && commands.dataUpdatedAt > 0) {
      void refetchCommands()
    }
  }, [showSlashMenu, effectiveProfileId, commands.dataUpdatedAt, refetchCommands])
  const rawCommands = commands.data?.items ?? DEFAULT_ANTI_COMMANDS
  const {
    items: filteredCommands,
    hiddenCount: hiddenCommandCount,
    totalAvailable: availableCommandCount,
  } = useMemo(
    () => filterAntiSlashCommands(rawCommands, slashQuery),
    [rawCommands, slashQuery],
  )
  const safeSlashActiveIndex = filteredCommands.length > 0
    ? Math.max(0, Math.min(slashActiveIndex, filteredCommands.length - 1))
    : 0

  useEffect(() => {
    if (showSlashMenu) {
      setSlashActiveIndex(prev => (prev === 0 ? prev : 0))
    }
  }, [prompt, showSlashMenu])

  const applySlashCommand = (cmdName: string) => {
    setPrompt(`/${cmdName} `)
    setDismissedSlashText(null)
    requestAnimationFrame(() => composerWrapRef.current?.querySelector('textarea')?.focus())
  }

  const handleTextChange = useCallback((value: string) => {
    setDismissedSlashText(prev => (prev === null ? prev : null))
    setPrompt(value)
  }, [setPrompt])

  return (
    <ImagePasteInput
      key={draftKey}
      text={prompt}
      onText={handleTextChange}
      attachments={attachments}
      onAttachments={setAttachments}
      inputLabel="发给 Agy"
      placeholder={isActiveQuestion
        ? (hasCurrent
          ? '可点击上方选项，或直接在此输入自定义回答（Enter 跳过选项并发送给 Agy）…'
          : '可点击上方选项，或直接在此输入自定义回答发送给 Agy…')
        : (hasCurrent
          ? (isCompacting
            ? '上下文压缩中：可提前输入下一条消息按 Enter 排队，压缩完成后自动发送…'
            : activeApprovalId
              ? '当前任务正在等待上方审批确认；可提前输入下一条消息加入排队…'
              : canNativeSteer
                ? '任务运行中：Enter 加入排队，Ctrl+Enter 插话纠偏…'
                : '任务运行中，输入内容后按 Enter 加入排队，本轮结束后自动发送…')
          : '发给 Agy，输入 / 查看原生命令，可粘贴/拖放图片或文件…')}
      maxLength={24000}
      onSubmit={onSubmit}
      submitDisabled={hasCurrent || hasPending || isCompacting || sendIsPending || replyingQuestion || !historyIsSuccess}
      activeSubmit={hasCurrent && !hasPending ? (
        isActiveQuestion
          ? {
            label: '自定义回复',
            title: '跳过上方选项，将当前输入作为自定义回答发送给 Agy',
            icon: 'send',
            disabled: replyingQuestion || approveIsPending || steerIsPending || enqueueIsPending || sendIsPending || !historyIsSuccess,
            onSubmit: onReplyToQuestion,
          }
          : {
            label: '加入排队',
            title: isCompacting
              ? '加入排队，压缩完成后自动发送'
              : canNativeSteer
                ? '加入待发队列（Enter 加入排队 · Ctrl+Enter 插话纠偏）'
                : '加入排队，本轮结束后自动发送',
            icon: 'queue',
            hideButton: true,
            disabled: enqueueIsPending || sendIsPending || !historyIsSuccess,
            onSubmit: onQueueCurrentInput,
            ...(canNativeSteer ? {
              secondary: {
                disabled: steerIsPending || sendIsPending || !historyIsSuccess,
                onSubmit: onSteerCurrentInput,
              },
            } : {}),
          }
      ) : undefined}
      slashAutocomplete={showSlashMenu ? {
        open: true,
        ariaLabel: 'Agy 原生命令',
        items: filteredCommands.map(cmd => ({
          name: cmd.name,
          displayName: `/${cmd.name}`,
          hint: cmd.hint,
          description: cmd.description,
        })),
        emptyMessage: availableCommandCount === 0
          ? '当前没有可用的原生命令，按 Esc 关闭'
          : `未找到匹配 /${slashQuery} 的原生命令，按 Esc 关闭或继续输入`,
        footerHint: hiddenCommandCount > 0
          ? `已折叠 ${hiddenCommandCount} 个低频命令，继续输入关键词可搜索`
          : undefined,
        itemCount: filteredCommands.length,
        activeIndex: safeSlashActiveIndex,
        onActiveIndexChange: setSlashActiveIndex,
        onSelectIndex: (idx) => {
          const clamped = filteredCommands.length > 0 ? Math.max(0, Math.min(idx, filteredCommands.length - 1)) : -1
          const picked = clamped >= 0 ? filteredCommands[clamped] : undefined
          if (picked) applySlashCommand(picked.name)
        },
        onClose: () => {
          setDismissedSlashText(prompt)
        },
      } : undefined}
      submitAccessory={submitAccessory}
      submitLabel={hasPending && sendIsError ? '查询或重试同一请求' : '发送'}
      stopActive={composerStopActive}
      stopState={composerStopState}
      stopDisabled={isStoppingPending
        ? pendingCancelling
        : (cancelIsPending && (!canForceStop || cancelForce))}
      stopTitle={canForceStop
        ? (isCompacting ? '强制终止压缩并重置 ACP 进程' : '强制终止当前任务并重置 ACP 进程')
        : (composerStopState === 'stopping'
          ? (isCompacting ? '正在停止上下文压缩…' : '正在停止当前任务…')
          : (isStoppingPending
            ? '取消本次发送'
            : (isCompacting
              ? '停止上下文压缩'
              : (hasLiveSubagents
                ? '停止当前任务（将同时中止运行中的子代理）'
                : '停止当前会话任务'))))}
      onStop={onStop}
    />
  )
})

const Conversation = memo(function Conversation({ session, headerActions, profileId, profilesData, supportsSteering, onOpenProfiles, onOpenOrchestratorSettings, onPreferencesChange }: {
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
          && session.has_conversation !== false
          && contextWindow.used >= coldWindowThresholdTokens
          && sessionLastActivityMs !== null
          && idleMinutes >= compactColdMinutes
          && !lastRunIsCompact
          && !hasActiveOrPending
          && !hasLiveSubagents
          && pendingApprovalsCount === 0
          && queueItems.length === 0,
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
                        saveCompactSettings.mutate({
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
                          disabled={saveCompactSettings.isPending}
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
                            disabled={saveCompactSettings.isPending}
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
                            disabled={saveCompactSettings.isPending}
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
                            disabled={saveCompactSettings.isPending}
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
                          disabled={saveCompactSettings.isPending}
                          onClick={() => setCompactSettingsOpen(false)}
                          className="ga-btn h-7 px-2 text-[11px]"
                        >
                          取消
                        </button>
                        <button
                          type="submit"
                          disabled={saveCompactSettings.isPending}
                          className="ga-btn-primary h-7 px-2.5 text-[11px]"
                        >
                          {saveCompactSettings.isPending ? '保存中…' : '保存'}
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
                            disabled={toggleColdAutoCompact.isPending}
                            title={
                              willColdAutoCompact
                                ? '冷启动自动压缩：已开启（当前已满足条件，下次提问将自动预压缩）'
                                : `冷启动自动压缩：${compactIdleAuto ? '已开启' : '已关闭'}`
                            }
                            onClick={() => toggleColdAutoCompact.mutate(!compactIdleAuto)}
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
                        disabled={hasCurrentRun || compactContext.isPending}
                        onClick={() => {
                          setContextOpen(false)
                          compactContext.mutate()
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
                        {compactContext.isPending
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
                    disabled={clearGrants.isPending}
                    onClick={() => clearGrants.mutate(undefined)}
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
                        disabled={clearGrants.isPending}
                        aria-label={`收回 ${grantLabels[kind] ?? kind} 授权`}
                        title="收回此项授权"
                        onClick={() => clearGrants.mutate(kind)}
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
                    disabled={removeAllowRule.isPending}
                    onClick={() => removeAllowRule.mutate(undefined)}
                    className="ga-btn-link px-1 py-0 text-[11px] text-status-danger disabled:opacity-45"
                  >
                    清空
                  </button>
                )}
              </div>
              {allowlistQuery.isLoading ? (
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
                        disabled={removeAllowRule.isPending}
                        aria-label={`移除白名单规则 ${rule}`}
                        title="移除此条永久白名单规则"
                        onClick={() => removeAllowRule.mutate(rule)}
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
      <AntiTurnCard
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
        <AntiComposerBanners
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
        <AntiComposerInput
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
