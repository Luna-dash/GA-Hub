import { guessTransferMime } from '@/components/FileTransferBox'
import {
  DEFAULT_EFFORT,
  DEFAULT_FAMILY,
  ORCH_PRESET_KEY_PREFIX,
  splitModelVariantId,
} from '@/components/AntiModelSelector'
import { formatQuotaTime } from '@/components/AntiQuotaProgressList'
import {
  WAIT_BANNER_SLOW_START_DELAY_MS,
  type AntiContextWindowState,
  type AntiLiveWaitState,
} from '@/pages/AntiTaskProgress'
import {
  describeQuotaReset,
  fiveHourGeminiReading,
  geminiPreferredRemainingPct,
  weeklyGeminiReading,
} from '@/utils/antiUsage'
import { queryKeys } from '@/queries/queryKeys'
import {
  api,
  type AgyProfiles,
  type AntiArtifactItem,
  type AntiAttachmentRef,
  type AntiMode,
  type AntiPermissionMode,
  type AntiQueuedPromptItem,
  type AntiRun,
  type AntiRunUsage,
  type AntiSession,
  type AntiSteerSubmission,
  type AntiSubagentItem,
  type AntiSubmission,
} from '@/api/client'
import type { PasteAttachment } from '@/api/types'

export type Session = AntiSession
export type Run = AntiRun & { __placeholder?: boolean }
export const active = (run: Run) => ['submitting', 'queued', 'running', 'unknown'].includes(run.status)
export const isCancelledStatus = (status?: string | null) => status === 'cancelled' || status === 'canceled'
export const sessionsKey = queryKeys.antiSessions
export type Submission = AntiSubmission

export interface PendingSubmission {
  body: Submission
  rawPrompt: string
  rawAttachments: PasteAttachment[]
  fromDraft: boolean
}

export const EMPTY_QUEUED_ITEMS: AntiQueuedPromptItem[] = []
export const EMPTY_ARTIFACTS: AntiArtifactItem[] = []
export const EMPTY_SUBAGENTS: AntiSubagentItem[] = []
export const EMPTY_RUNS: Run[] = []

export interface AntiDisplayTurnEntry {
  run: Run
  sourceIndex: number
  preCompact?: Run
  postCompact?: Run
  hostedQueuedPrompt?: AntiQueuedPromptItem
}

export interface AutoCompactDraftHint {
  runId: string
  prompt: string
  attachments?: AntiAttachmentRef[]
  references?: { id: number; path: string }[]
}

export const isPostAutoCompactRun = (run: Run) =>
  !run.__placeholder && Boolean(run.operation?.startsWith('auto_compact_post_'))

export const isThresholdPreAutoCompactRun = (run: Run) =>
  !run.__placeholder && Boolean(run.operation?.startsWith('auto_compact_threshold_'))

export const isPreAutoCompactRun = (run: Run) =>
  !run.__placeholder && Boolean(run.operation?.startsWith('auto_compact_')) && !isPostAutoCompactRun(run)

export const isAutoCompactRun = (run: Run) =>
  !run.__placeholder && Boolean(run.operation?.startsWith('auto_compact_'))

export const isManualCompactPrompt = (raw?: string | null) => {
  const trimmed = (raw ?? '').trim().toLowerCase()
  return trimmed === '/compact' || /^\/compact(?:\s|$)/.test(trimmed)
}

export const isManualCompactRun = (run: Run) => {
  if (run.__placeholder || isAutoCompactRun(run)) return false
  const op = run.operation ?? ''
  return op === 'compact' || op.startsWith('compact_') || isManualCompactPrompt(run.prompt)
}

export const isAnyCompactRun = (run?: Run | null) =>
  Boolean(run && (isAutoCompactRun(run) || isManualCompactRun(run)))

export function extractCompactFocusInstruction(rawPrompt?: string | null): string | null {
  const raw = (rawPrompt ?? '').trim()
  const match = /^\/compact(?:\s+([\s\S]+))?$/i.exec(raw)
  const focus = match?.[1]?.trim() ?? ''
  return focus || null
}

export function formatCompactContextDelta(usage?: AntiRunUsage | null): { text: string; savedPct: number | null } | null {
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

export const isAutoCompactQueuedPrompt = (item: AntiQueuedPromptItem) =>
  item.id.startsWith('q_ac_')

export const canPairFollowingRunAfterPreCompact = (preCompact: Run, next?: Run) => {
  if (!next || next.__placeholder) return false
  if (next.operation?.startsWith('compact_') || next.operation?.startsWith('auto_compact_')) return false
  if (next.operation?.startsWith('q_q_ac_')) return true
  return !isCancelledStatus(preCompact.status)
}

export function antiRunKey(run: Run): string {
  return run.__placeholder ? `${run.id}:placeholder` : run.id
}

export function antiDisplayEntryKey(entry: AntiDisplayTurnEntry): string {
  return antiRunKey(entry.run)
}

export function estimateAntiTurnSize(run: Run): number {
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

export function estimateAntiDisplayEntrySize(entry: AntiDisplayTurnEntry): number {
  if (isManualCompactRun(entry.run) || (entry.postCompact && entry.postCompact.id === entry.run.id)) {
    return 84
  }
  return estimateAntiTurnSize(entry.run)
}

export type AntiEffort = NonNullable<AntiSession['effort']>

export type SessionPreferencePatch = {
  model?: string
  effort?: AntiEffort
  mode?: AntiMode
  permission_mode?: AntiPermissionMode
}

export interface SessionPreferenceSnapshot {
  model: string
  effort: AntiEffort
  mode: AntiMode
  permission_mode: AntiPermissionMode
}

export const VALID_EFFORTS = new Set<AntiEffort>(['low', 'medium', 'high', 'xhigh', 'max'])
export const VALID_PERMISSION_MODES = new Set<AntiPermissionMode>([
  'approval-required',
  'auto-accept-edits',
  'full-access',
])

export function toAntiEffort(value?: string | null): AntiEffort {
  const clean = (value || '').trim().toLowerCase() as AntiEffort
  return VALID_EFFORTS.has(clean) ? clean : 'high'
}

export function isOrchestratorModelKey(value?: string | null): boolean {
  const clean = (value || '').trim()
  return clean.startsWith(ORCH_PRESET_KEY_PREFIX) || /orchestrator/i.test(clean)
}

export function deriveInitialSessionPreferences(session: Session): {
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

export const permissionLabels: Record<AntiPermissionMode, string> = {
  'approval-required': '逐次审批',
  'auto-accept-edits': 'Auto',
  'full-access': 'Turbo',
}

export interface ExecutionPolicyOption {
  id: string
  mode: AntiMode
  permissionMode: AntiPermissionMode
  label: string
  shortLabel: string
  description: string
}

export const PLAN_POLICY_OPTION: ExecutionPolicyOption = {
  id: 'plan',
  mode: 'plan',
  permissionMode: 'approval-required',
  label: 'Plan · 规划模式',
  shortLabel: 'Plan',
  description: '当前由 /plan 进入只读规划模式，选择 Turbo 或 Auto 可切回执行',
}

export const EXECUTION_POLICIES: readonly ExecutionPolicyOption[] = [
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

export const AGY_BUILTIN_CONTEXT_SIZE = 512_000
export const DEFAULT_COMPACT_IDLE_MINUTES = 30
export const DEFAULT_COMPACT_COLD_MINUTES = 45
export const DEFAULT_COMPACT_WINDOW_K = 256
export const DEFAULT_COMPACT_IDLE_MIN_TOKENS = '256K'

export function parsePositiveTokensOrNull(raw?: string | null): number | null {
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

export function parseAutoCompactThresholdTokens(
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

export function normalizeAntiContextWindow(
  ctx: AntiContextWindowState,
  autoCompactOverride?: string | null,
): AntiContextWindowState {
  const threshold = parseAutoCompactThresholdTokens(autoCompactOverride, ctx.size)
  return {
    used: ctx.used,
    size: Math.min(ctx.size, threshold),
  }
}

export function formatKTokens(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) return '0K'
  if (tokens < 1000) return `${(tokens / 1000).toFixed(1)}K`
  return `${Math.round(tokens / 1000)}K`
}

export function parsePositiveIntInput(raw: string): number | null {
  const t = raw.trim()
  if (!/^[1-9]\d*$/.test(t)) return null
  const n = Number.parseInt(t, 10)
  return Number.isSafeInteger(n) && n >= 1 ? n : null
}

export const EMPTY_ATTACHMENTS: PasteAttachment[] = []
export const TRANSFER_PREFIX = 'transfer:'
export const SOFT_STOP_ESCALATION_MS = 3500
export const SILENT_STUCK_SECONDS = 90
export const COMPACT_SILENT_STUCK_SECONDS = 300
export const COMPACT_LONG_HINT_SECONDS = 120
export const INITIAL_VISIBLE_TURNS = 24
export const TURN_WINDOW_STEP = 24

export function parseIsoMs(raw?: string | null): number | null {
  if (!raw) return null
  const ms = Date.parse(raw)
  return Number.isFinite(ms) ? ms : null
}

export function formatRunTime(ms: number | null): string | null {
  if (ms === null) return null
  const date = new Date(ms)
  const now = new Date()
  const time = date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  if (date.toDateString() === now.toDateString()) return time
  const day = date.toLocaleDateString([], { year: 'numeric', month: '2-digit', day: '2-digit' })
  return `${day} ${time}`
}

export function formatDuration(milliseconds: number): string {
  const seconds = Math.floor(milliseconds / 1000)
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  const rest = seconds % 60
  return hours > 0
    ? `${hours}:${String(minutes).padStart(2, '0')}:${String(rest).padStart(2, '0')}`
    : `${minutes}:${String(rest).padStart(2, '0')}`
}

export function resolveBannerPlacement({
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

export function formatRunStatusLabel(status: string): string {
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

export const grantLabels: Record<string, string> = {
  execute: '执行命令',
  edit: '修改文件',
  delete: '删除文件',
  move: '移动文件',
  other: '其他操作',
  '*': '全部权限',
}

export function formatRateLimitResetHint(profile?: AgyProfiles['profiles'][number]): string | null {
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

export function pickBestFallbackProfile(profilesData: AgyProfiles | undefined, currentProfileId: string) {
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

export function toUserAttachments(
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

export function queuedItemToAttachments(item: AntiQueuedPromptItem): PasteAttachment[] {
  const attList: PasteAttachment[] = (item.attachments ?? []).map((att, index) => {
    const name = att.name || att.path.split(/[/\\]/).pop() || 'attachment'
    const ext = name.split('.').pop()?.toLowerCase() ?? ''
    const isImg = ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'].includes(ext)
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

export function buildRunInputs(rawPrompt: string, itemAttachments: PasteAttachment[]): AntiSteerSubmission {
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
