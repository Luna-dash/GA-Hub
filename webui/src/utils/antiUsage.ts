import type { AntiRunActualModelUsage, AntiRunModelUsage, AntiRunUsage } from '@/api/client'

export interface FormattedRunUsage {
  text: string
  title: string
}

const MODEL_ROLE_LABELS: Record<string, string> = {
  planner: '规划',
  executor: '执行',
  subagent: '子代理',
  compaction: '压缩',
  model: '主模型',
}

export function modelRoleLabel(role?: string | null): string {
  const key = (role || '').trim().toLowerCase()
  return MODEL_ROLE_LABELS[key] || (key || '主模型')
}

export function formatEstimatedUsd(usd?: number | null): string {
  if (usd == null || !Number.isFinite(usd) || usd <= 0) return '$0.00'
  if (usd < 0.0001) return '<$0.0001'
  if (usd < 0.01) return `$${usd.toFixed(4).replace(/0+$/, '')}`
  return `$${usd.toFixed(2)}`
}

function trimDecimal(value: number, digits: number): string {
  return value.toFixed(digits).replace(/\.?0+$/, '')
}

export function formatCompactTokens(rawValue: number): string {
  if (!Number.isFinite(rawValue) || rawValue <= 0) return '0'
  const value = Math.round(rawValue)
  if (value < 1_000) return String(value)
  if (value < 999_500) {
    if (value >= 100_000) return `${Math.round(value / 1_000)}k`
    return `${trimDecimal(value / 1_000, 1)}k`
  }
  if (value < 999_500_000) {
    if (value >= 100_000_000) return `${Math.round(value / 1_000_000)}M`
    if (value >= 10_000_000) return `${trimDecimal(value / 1_000_000, 1)}M`
    return `${trimDecimal(value / 1_000_000, 2)}M`
  }
  return `${trimDecimal(value / 1_000_000_000, value >= 10_000_000_000 ? 1 : 2)}B`
}

export function quotaWindowShortLabel(limit?: string | null): string | null {
  if (!limit) return null
  if (limit === 'Five Hour Limit Remaining' || /five\s*hour|\b5h\b/i.test(limit)) return '5h'
  if (limit === 'Weekly Limit Remaining' || /weekly/i.test(limit)) return '周'
  return null
}

/** Claude/Claude & GPT 5h quota row is uninformative in Agy; omit from progress bar lists. */
export function isHiddenClaudeFiveHourQuota(row: { model?: string | null; limit?: string | null }): boolean {
  return /claude/i.test(row.model ?? '') && quotaWindowShortLabel(row.limit) === '5h'
}

export function filterDisplayQuotaRows<T extends { model?: string | null; limit?: string | null }>(rows: ReadonlyArray<T>): T[] {
  return rows.filter(row => !isHiddenClaudeFiveHourQuota(row))
}

export function quotaLimitDisplayLabel(limit: string): string {
  if (limit === 'Five Hour Limit Remaining') return '5 小时额度'
  if (limit === 'Weekly Limit Remaining' || limit.endsWith(' Weekly Limit')) return '每周额度'
  if (limit === 'Reported Quota') return '当前额度'
  return limit
}

export function formatQuotaModelName(model: string): string {
  return model.replace(/\s*\(shared\)\s*$/i, '').trim() || model
}

const QUOTA_MODEL_RANK: Record<string, number> = {
  gemini: 0,
  'gemini argon': 1,
  'gemini carbon': 2,
  'claude & gpt (shared)': 3,
  claude: 4,
  gpt: 5,
}

export function sortQuotaRows<
  T extends { model: string; limit: string; remaining_pct: number; resets_at?: string | null },
>(rows: ReadonlyArray<T>): T[] {
  const deduped = new Map<string, T>()
  for (const row of rows) {
    const key = `${row.model}\0${row.limit}`
    if (!deduped.has(key)) deduped.set(key, row)
  }
  return [...deduped.values()].sort((a, b) => {
    const aModel = a.model.trim().toLowerCase()
    const bModel = b.model.trim().toLowerCase()
    const aRank = QUOTA_MODEL_RANK[aModel] ?? 6
    const bRank = QUOTA_MODEL_RANK[bModel] ?? 6
    if (aRank !== bRank) return aRank - bRank

    const aLimit = a.limit.trim().toLowerCase()
    const bLimit = b.limit.trim().toLowerCase()
    const winRank = (low: string) => (low.includes('5h') || low.includes('five hour') ? 0 : low.includes('weekly') ? 2 : 1)
    const aWin = winRank(aLimit)
    const bWin = winRank(bLimit)
    if (aWin !== bWin) return aWin - bWin

    const modelCmp = aModel.localeCompare(bModel)
    return modelCmp !== 0 ? modelCmp : aLimit.localeCompare(bLimit)
  })
}

function pickGeminiQuotaRow<
  T extends { model?: string | null; limit?: string | null; remaining_pct: number },
>(rows: ReadonlyArray<T>): T | null {
  if (!rows.length) return null
  const primary = rows.find(row => (row.model ?? '').trim().toLowerCase() === 'gemini')
  if (primary) return primary
  return [...rows].sort((a, b) => {
    const aModel = (a.model ?? '').trim().toLowerCase()
    const bModel = (b.model ?? '').trim().toLowerCase()
    const aRank = QUOTA_MODEL_RANK[aModel] ?? 6
    const bRank = QUOTA_MODEL_RANK[bModel] ?? 6
    if (aRank !== bRank) return aRank - bRank
    return aModel.localeCompare(bModel)
  })[0]
}

type UsageRowLike = {
  model?: string | null
  limit?: string | null
  remaining_pct?: number | null
  resets_at?: string | null
}

type ValidUsageRow = {
  model?: string | null
  limit?: string | null
  remaining_pct: number
  resets_at?: string | null
}

type UsageSnapshotRows = {
  min_remaining_pct?: number | null
  rows?: ReadonlyArray<UsageRowLike>
} | null

function validGeminiQuotaRows(usage?: UsageSnapshotRows): ValidUsageRow[] {
  const rows = usage?.rows
  if (!rows?.length) return []
  return rows.filter(
    (row): row is ValidUsageRow =>
      /gemini/i.test(row.model ?? '')
      && typeof row.remaining_pct === 'number'
      && Number.isFinite(row.remaining_pct),
  )
}

function pickFiveHourGeminiRow(usage?: UsageSnapshotRows): ValidUsageRow | null {
  const geminiValid = validGeminiQuotaRows(usage)
  if (!geminiValid.length) return null
  const fiveHour = geminiValid.filter(row => quotaWindowShortLabel(row.limit) === '5h')
  return pickGeminiQuotaRow(fiveHour)
    ?? pickGeminiQuotaRow(geminiValid.filter(row => quotaWindowShortLabel(row.limit) !== '周'))
}

/**
 * Pick the Gemini 5-hour remaining percentage from a profile usage snapshot.
 * Uses the primary `Gemini` 5h bucket directly instead of taking a cross-model minimum;
 * falls back to another Gemini 5h row or Gemini non-weekly row (e.g. `Reported Quota`),
 * and returns `null` when only non-Gemini or weekly rows exist.
 */
export function fiveHourRemainingPct(usage?: UsageSnapshotRows): number | null {
  return pickFiveHourGeminiRow(usage)?.remaining_pct ?? null
}

/**
 * Pick the minimum remaining percentage across visible quota rows (excluding hidden Claude 5h rows),
 * falling back to `usage.min_remaining_pct` when row details are unavailable.
 */
export function minVisibleRemainingPct(usage?: UsageSnapshotRows): number | null {
  const rows = usage?.rows
  if (rows?.length) {
    const visible = filterDisplayQuotaRows(rows)
    const source = visible.length ? visible : rows
    const pcts = source
      .map(row => row.remaining_pct)
      .filter((pct): pct is number => typeof pct === 'number' && Number.isFinite(pct))
    if (pcts.length) return Math.min(...pcts)
  }
  return typeof usage?.min_remaining_pct === 'number' && Number.isFinite(usage.min_remaining_pct)
    ? usage.min_remaining_pct
    : null
}

/**
 * Pick the minimum remaining percentage within Gemini quota rows (ignoring small Claude pools),
 * falling back to `minVisibleRemainingPct` when no Gemini rows exist.
 */
export function geminiPreferredRemainingPct(usage?: UsageSnapshotRows): number | null {
  const geminiValid = validGeminiQuotaRows(usage)
  if (geminiValid.length) {
    return Math.min(...geminiValid.map(row => row.remaining_pct))
  }
  return minVisibleRemainingPct(usage)
}

export interface QuotaWindowReading {
  remaining_pct: number
  resets_at?: string | null
  model: string
  limit: string
}

export interface GeminiQuotaSummary {
  fiveHour: QuotaWindowReading | null
  weekly: QuotaWindowReading | null
}

export function formatQuotaPct(pct: number): string {
  const clamped = Math.max(0, Math.min(100, pct))
  return `${Number.isInteger(clamped) ? String(clamped) : clamped.toFixed(1).replace(/\.0$/, '')}%`
}

function toQuotaReading(row: ValidUsageRow): QuotaWindowReading {
  return {
    remaining_pct: Math.max(0, Math.min(100, row.remaining_pct)),
    resets_at: row.resets_at ?? null,
    model: row.model ?? '',
    limit: row.limit ?? '',
  }
}

/** Pick the primary Gemini 5h quota reading (with `resets_at`) for header pills and banners. */
export function fiveHourGeminiReading(usage?: UsageSnapshotRows): QuotaWindowReading | null {
  const picked = pickFiveHourGeminiRow(usage)
  return picked ? toQuotaReading(picked) : null
}

/** Pick the primary Gemini weekly quota reading (with `resets_at`) for tooltips and banners. */
export function weeklyGeminiReading(usage?: UsageSnapshotRows): QuotaWindowReading | null {
  const weekly = validGeminiQuotaRows(usage).filter(row => quotaWindowShortLabel(row.limit) === '周')
  const picked = pickGeminiQuotaRow(weekly)
  return picked ? toQuotaReading(picked) : null
}

function pickLowestQuotaRow<
  T extends ValidUsageRow,
>(rows: ReadonlyArray<T>): QuotaWindowReading | null {
  if (!rows.length) return null
  const best = rows.reduce((min, row) => (row.remaining_pct < min.remaining_pct ? row : min), rows[0])
  return toQuotaReading(best)
}

export function geminiQuotaSummary(
  usage?: {
    rows?: ReadonlyArray<{ model?: string | null; limit?: string | null; remaining_pct?: number | null; resets_at?: string | null }>
  } | null,
): GeminiQuotaSummary {
  const rows = usage?.rows
  if (!rows?.length) return { fiveHour: null, weekly: null }
  const valid = filterDisplayQuotaRows(rows).filter(
    (row): row is ValidUsageRow =>
      typeof row.remaining_pct === 'number' && Number.isFinite(row.remaining_pct),
  )
  if (!valid.length) return { fiveHour: null, weekly: null }
  const geminiRows = valid.filter(row => /gemini/i.test(row.model ?? ''))
  const pool = geminiRows.length ? geminiRows : valid
  const fiveHourRows = pool.filter(row => quotaWindowShortLabel(row.limit) === '5h')
  const nonWeeklyRows = pool.filter(row => quotaWindowShortLabel(row.limit) !== '周')
  const weeklyRows = pool.filter(row => quotaWindowShortLabel(row.limit) === '周')
  return {
    fiveHour: pickLowestQuotaRow(fiveHourRows.length ? fiveHourRows : nonWeeklyRows),
    weekly: pickLowestQuotaRow(weeklyRows),
  }
}

const MIN_VALID_QUOTA_RESET_MS = Date.UTC(1971, 0, 1)

export interface QuotaResetDescription {
  ms: number
  expired: boolean
  countdownText: string | null
}

/** Parse a quota reset timestamp, filtering out missing or epoch-zero (`1970`/`0001`) sentinels. */
export function parseQuotaResetMs(raw?: string | null): number | null {
  if (!raw) return null
  const ms = Date.parse(raw)
  if (!Number.isFinite(ms) || ms < MIN_VALID_QUOTA_RESET_MS) return null
  return ms
}

/** Format a positive duration in milliseconds into a compact countdown (`<1m`, `25m`, `2h15m`, `3d4h`). */
export function formatQuotaDuration(diffMs: number): string {
  if (!Number.isFinite(diffMs) || diffMs <= 0) return '0m'
  if (diffMs < 60_000) return '<1m'
  const totalMinutes = Math.max(1, Math.round(diffMs / 60_000))
  if (totalMinutes < 60) return `${totalMinutes}m`
  if (totalMinutes < 24 * 60) {
    const hours = Math.floor(totalMinutes / 60)
    const mins = totalMinutes % 60
    return mins > 0 ? `${hours}h${mins}m` : `${hours}h`
  }
  const days = Math.floor(totalMinutes / (24 * 60))
  const remHours = Math.round((totalMinutes % (24 * 60)) / 60)
  return remHours >= 24 ? `${days + 1}d` : remHours > 0 ? `${days}d${remHours}h` : `${days}d`
}

/** Describe a quota `resets_at` timestamp relative to `nowMs`, returning `null` for untouched buckets. */
export function describeQuotaReset(
  raw?: string | null,
  nowMs = Date.now(),
): QuotaResetDescription | null {
  const ms = parseQuotaResetMs(raw)
  if (ms === null) return null
  const diffMs = ms - nowMs
  if (diffMs <= 0) {
    return { ms, expired: true, countdownText: null }
  }
  return {
    ms,
    expired: false,
    countdownText: formatQuotaDuration(diffMs),
  }
}

/** Whether any visible quota row carries a valid `resets_at` timestamp already in the past. */
export function hasExpiredQuotaReset(
  rows?: ReadonlyArray<{ model?: string | null; limit?: string | null; resets_at?: string | null }> | null,
  nowMs = Date.now(),
): boolean {
  if (!rows?.length) return false
  return filterDisplayQuotaRows(rows).some(row => describeQuotaReset(row.resets_at, nowMs)?.expired === true)
}

export function currentHourStartMs(nowMs = Date.now()): number {
  const d = new Date(nowMs)
  d.setMinutes(0, 0, 0)
  return d.getTime()
}

export function nextTopOfHourMs(nowMs = Date.now()): number {
  return currentHourStartMs(nowMs) + 3_600_000
}

export function isUsageStaleForHour(checkedAt?: string | null, nowMs = Date.now()): boolean {
  if (!checkedAt) return true
  const parsed = Date.parse(checkedAt)
  if (!Number.isFinite(parsed)) return true
  return parsed < currentHourStartMs(nowMs)
}

export function formatTtftMs(rawMs: number): string {
  if (!Number.isFinite(rawMs) || rawMs <= 0) return '0ms'
  const ms = Math.round(rawMs)
  if (ms < 1_000) return `${ms}ms`
  if (ms < 100_000) return `${(ms / 1_000).toFixed(1)}s`
  return `${Math.round(ms / 1_000)}s`
}

export function formatRunUsage(usage?: AntiRunUsage | null): FormattedRunUsage | null {
  if (!usage) return null
  const rawIn = Math.max(0, Math.round(usage.input_tokens ?? 0))
  const totalOut = Math.max(0, Math.round(usage.output_tokens ?? 0))
  const cached = Math.max(0, Math.round(usage.cache_read_tokens ?? 0))
  const cacheWrite = Math.max(0, Math.round(usage.cache_write_tokens ?? 0))
  const thinking = Math.max(0, Math.round(usage.thinking_tokens ?? 0))
  const modelCalls = Math.max(0, Math.round(usage.model_calls ?? 0))
  const generationMs = Math.max(0, Math.round(usage.generation_ms ?? 0))
  const avgTtftMs = Math.max(0, Math.round(usage.avg_ttft_ms ?? 0))
  const ttftSamples = Math.max(0, Math.round(usage.ttft_samples ?? 0))
  const hasTokens = Boolean(rawIn || totalOut || thinking || cached || cacheWrite)
  if (!hasTokens && !modelCalls && !avgTtftMs) return null

  const totalIn = (cached + cacheWrite) > rawIn ? rawIn + cached + cacheWrite : rawIn
  const freshIn = Math.max(0, totalIn - cached - cacheWrite)
  const hitPct = totalIn > 0 && cached > 0 ? Math.min(100, Math.round((cached / totalIn) * 100)) : 0
  const effectiveOut = Math.max(totalOut, thinking)
  const rawTokPerSec = usage.tokens_per_sec
  const tokPerSec = generationMs >= 150 && effectiveOut > 0
    ? effectiveOut / (generationMs / 1000)
    : (typeof rawTokPerSec === 'number' && Number.isFinite(rawTokPerSec) && rawTokPerSec > 0
      ? rawTokPerSec
      : null)

  const estimatedCost = typeof usage.estimated_cost_usd === 'number' && usage.estimated_cost_usd > 0
    ? usage.estimated_cost_usd
    : null
  const breakdown = Array.isArray(usage.model_breakdown) ? usage.model_breakdown : []

  const parts: string[] = []
  if (hasTokens) {
    parts.push(`${formatCompactTokens(totalIn)} in`, `${formatCompactTokens(totalOut)} out`)
    if (totalIn > 0 && cached > 0) parts.push(`缓存 ${hitPct}%`)
  }
  if (modelCalls > 0) parts.push(`${modelCalls} 次调用`)
  if (avgTtftMs > 0) parts.push(`首字均值 ${formatTtftMs(avgTtftMs)}`)
  if (tokPerSec !== null) parts.push(`${tokPerSec >= 100 ? Math.round(tokPerSec) : tokPerSec.toFixed(1)} tok/s`)
  if (estimatedCost !== null) parts.push(`~${formatEstimatedUsd(estimatedCost)}`)

  const inBreakdown = [
    `新输入 ${freshIn.toLocaleString('en-US')}`,
    cached > 0 ? `缓存命中 ${cached.toLocaleString('en-US')}` : null,
    cacheWrite > 0 ? `缓存写入 ${cacheWrite.toLocaleString('en-US')}` : null,
  ].filter(Boolean).join(' + ')

  const splitSummary = (() => {
    if (breakdown.length === 0) return null
    if (breakdown.length === 1 && (breakdown[0].role === 'model' || !breakdown[0].role)) {
      return `计价模型 ${breakdown[0].display_name || breakdown[0].model}`
    }
    const items = breakdown.map((entry) => {
      const name = entry.display_name || entry.model
      const roleTag = entry.role && entry.role !== 'model' ? `(${modelRoleLabel(entry.role)})` : ''
      const callsTag = (entry.calls ?? 0) > 0 ? ` ×${entry.calls}` : ''
      const usdTag = (entry.estimated_cost_usd ?? 0) > 0 ? ` ~${formatEstimatedUsd(entry.estimated_cost_usd)}` : ''
      return `${name}${roleTag}${callsTag}${usdTag}`
    })
    return `分模型 ${items.join(' / ')}`
  })()

  const actualModels = Array.isArray(usage.actual_models) ? usage.actual_models : []
  const formatActualModelEntry = (entry: AntiRunActualModelUsage) => {
    const enumTag = entry.model_enum ? ` [${entry.model_enum}]` : ''
    const roleTag = entry.role && entry.role !== 'model' ? `(${modelRoleLabel(entry.role)})` : ''
    const callsTag = (entry.calls ?? 0) > 0 ? ` ×${entry.calls}` : ''
    return `${entry.model}${enumTag}${roleTag}${callsTag}`
  }

  const actualSummary = (() => {
    if (actualModels.length > 0) {
      if (actualModels.length === 1 && (!actualModels[0].role || actualModels[0].role === 'model')) {
        const only = actualModels[0]
        const enumTag = only.model_enum ? ` [${only.model_enum}]` : ''
        return `实调模型 ${only.model}${enumTag}`
      }
      return `实调模型 ${actualModels.map(formatActualModelEntry).join(' / ')}`
    }
    if (usage.actual_model) {
      const enumTag = usage.actual_model_enum ? ` [${usage.actual_model_enum}]` : ''
      return `实调模型 ${usage.actual_model}${enumTag}`
    }
    return null
  })()

  const mismatchedEntries = actualModels.filter(entry => entry.matches_requested === false)
  const mismatchSummary = (() => {
    if (mismatchedEntries.length === 0) return null
    const mismatchCalls = mismatchedEntries.reduce((sum, entry) => sum + Math.max(0, Math.round(entry.calls ?? 0)), 0)
    const countLabel = mismatchCalls > 0 ? `${mismatchCalls} 次` : `${mismatchedEntries.length} 项`
    return `不一致调用 ${countLabel}（${mismatchedEntries.map(formatActualModelEntry).join(' / ')}）`
  })()

  const titleParts = [
    hasTokens ? `总输入 ${totalIn.toLocaleString('en-US')}${cached > 0 || cacheWrite > 0 ? `（${inBreakdown}）` : ''}` : null,
    hasTokens ? `输出 ${totalOut.toLocaleString('en-US')}` : null,
    hasTokens && totalIn > 0 && cached > 0 ? `缓存命中率 ${((cached / totalIn) * 100).toFixed(1)}%` : null,
    modelCalls > 0 ? `模型调用 ${modelCalls} 次` : null,
    avgTtftMs > 0
      ? `首字平均时间 ${formatTtftMs(avgTtftMs)}${ttftSamples > 1 ? `（${ttftSamples} 次调用平均）` : ''}`
      : null,
    tokPerSec !== null ? `生成速度 ${tokPerSec.toFixed(1)} tok/s（有效输出耗时 ${(generationMs / 1000).toFixed(1)}s）` : null,
    estimatedCost !== null ? `按官方公开 API 价估算 ~${formatEstimatedUsd(estimatedCost)}（仅作估算参考）` : null,
    splitSummary,
    actualSummary,
    mismatchSummary,
  ].filter(Boolean)

  return {
    text: parts.join(' · '),
    title: titleParts.join(' · '),
  }
}

export interface AntiRunUsageMergePart {
  usage?: AntiRunUsage | null
  model?: string | null
  displayName?: string | null
  role?: string
}

function toInclusiveInputTokens(rawIn: number, cached: number, cacheWrite: number): number {
  return (cached + cacheWrite) > rawIn ? rawIn + cached + cacheWrite : rawIn
}

/** Merge usage metrics from multiple sub-steps (e.g. pre-compact + main turn) while preserving per-role breakdowns. */
export function mergeAntiRunUsage(parts: ReadonlyArray<AntiRunUsageMergePart | null | undefined>): AntiRunUsage | null {
  let hasAnyUsage = false
  let inputTokens = 0
  let outputTokens = 0
  let cacheReadTokens = 0
  let cacheWriteTokens = 0
  let thinkingTokens = 0
  let modelCallsSum = 0
  let hasModelCalls = false
  let generationMsSum = 0
  let hasGenerationMs = false
  let weightedTtftSum = 0
  let ttftSamplesSum = 0
  let estimatedCostSum = 0
  let hasEstimatedCost = false
  const breakdownByKey = new Map<string, AntiRunModelUsage>()
  const actualByKey = new Map<string, AntiRunActualModelUsage>()
  let primaryActualModel: string | null = null
  let primaryActualModelEnum: string | null = null
  let primaryActualFromMain = false

  const upsertBreakdown = (entry: AntiRunModelUsage) => {
    const key = `${entry.model}::${entry.role}`
    const prev = breakdownByKey.get(key)
    if (!prev) {
      breakdownByKey.set(key, { ...entry })
      return
    }
    prev.calls += entry.calls
    prev.input_tokens += entry.input_tokens
    prev.output_tokens += entry.output_tokens
    prev.cache_read_tokens += entry.cache_read_tokens
    prev.cache_write_tokens += entry.cache_write_tokens
    prev.thinking_tokens += entry.thinking_tokens
    prev.estimated_cost_usd = Number((prev.estimated_cost_usd + entry.estimated_cost_usd).toFixed(8))
    if (!prev.display_name && entry.display_name) prev.display_name = entry.display_name
  }

  const upsertActual = (entry: AntiRunActualModelUsage) => {
    const key = `${entry.model}::${entry.model_enum ?? ''}::${entry.role}`
    const prev = actualByKey.get(key)
    if (!prev) {
      actualByKey.set(key, { ...entry })
      return
    }
    prev.calls += entry.calls
    prev.input_tokens += entry.input_tokens
    prev.output_tokens += entry.output_tokens
    prev.cache_read_tokens += entry.cache_read_tokens
    prev.cache_write_tokens += entry.cache_write_tokens
    prev.thinking_tokens += entry.thinking_tokens
    if (prev.matches_requested === false || entry.matches_requested === false) {
      prev.matches_requested = false
    } else if (prev.matches_requested === true || entry.matches_requested === true) {
      prev.matches_requested = true
    } else {
      prev.matches_requested = null
    }
  }

  for (const part of parts) {
    const u = part?.usage
    if (!u) continue
    hasAnyUsage = true
    const rawIn = Math.max(0, Math.round(u.input_tokens ?? 0))
    const out = Math.max(0, Math.round(u.output_tokens ?? 0))
    const cached = Math.max(0, Math.round(u.cache_read_tokens ?? 0))
    const cacheWrite = Math.max(0, Math.round(u.cache_write_tokens ?? 0))
    const thinking = Math.max(0, Math.round(u.thinking_tokens ?? 0))
    const inclusiveIn = toInclusiveInputTokens(rawIn, cached, cacheWrite)

    inputTokens += inclusiveIn
    outputTokens += out
    cacheReadTokens += cached
    cacheWriteTokens += cacheWrite
    thinkingTokens += thinking

    if (typeof u.model_calls === 'number' && Number.isFinite(u.model_calls)) {
      modelCallsSum += Math.max(0, Math.round(u.model_calls))
      hasModelCalls = true
    }
    if (typeof u.generation_ms === 'number' && Number.isFinite(u.generation_ms)) {
      generationMsSum += Math.max(0, Math.round(u.generation_ms))
      hasGenerationMs = true
    }
    const avgTtft = typeof u.avg_ttft_ms === 'number' && Number.isFinite(u.avg_ttft_ms) ? Math.max(0, u.avg_ttft_ms) : 0
    if (avgTtft > 0) {
      const samples = typeof u.ttft_samples === 'number' && Number.isFinite(u.ttft_samples) && u.ttft_samples > 0
        ? Math.round(u.ttft_samples)
        : 1
      weightedTtftSum += avgTtft * samples
      ttftSamplesSum += samples
    }
    if (typeof u.estimated_cost_usd === 'number' && Number.isFinite(u.estimated_cost_usd)) {
      estimatedCostSum += Math.max(0, u.estimated_cost_usd)
      hasEstimatedCost = true
    }

    const breakdown = Array.isArray(u.model_breakdown) ? u.model_breakdown : []
    if (breakdown.length > 0) {
      for (const entry of breakdown) {
        const entryRawIn = Math.max(0, Math.round(entry.input_tokens ?? 0))
        const entryCached = Math.max(0, Math.round(entry.cache_read_tokens ?? 0))
        const entryCacheWrite = Math.max(0, Math.round(entry.cache_write_tokens ?? 0))
        const resolvedRole = part.role && part.role !== 'model' && (!entry.role || entry.role === 'model')
          ? part.role
          : (entry.role || part.role || 'model')
        upsertBreakdown({
          ...entry,
          role: resolvedRole,
          calls: Math.max(0, Math.round(entry.calls ?? 0)),
          input_tokens: toInclusiveInputTokens(entryRawIn, entryCached, entryCacheWrite),
          output_tokens: Math.max(0, Math.round(entry.output_tokens ?? 0)),
          cache_read_tokens: entryCached,
          cache_write_tokens: entryCacheWrite,
          thinking_tokens: Math.max(0, Math.round(entry.thinking_tokens ?? 0)),
          estimated_cost_usd: Math.max(0, entry.estimated_cost_usd ?? 0),
          pricing_source: entry.pricing_source || 'catalog',
        })
      }
    } else if (part.model && (inclusiveIn > 0 || out > 0 || cached > 0 || cacheWrite > 0 || thinking > 0 || (u.model_calls ?? 0) > 0 || (u.estimated_cost_usd ?? 0) > 0)) {
      upsertBreakdown({
        model: part.model,
        display_name: part.displayName || part.model,
        role: part.role || 'model',
        calls: Math.max(0, Math.round(u.model_calls ?? 0)),
        input_tokens: inclusiveIn,
        output_tokens: out,
        cache_read_tokens: cached,
        cache_write_tokens: cacheWrite,
        thinking_tokens: thinking,
        estimated_cost_usd: typeof u.estimated_cost_usd === 'number' && Number.isFinite(u.estimated_cost_usd)
          ? Math.max(0, u.estimated_cost_usd)
          : 0,
        pricing_source: 'merged',
      })
    }

    const isMainPart = !part.role || part.role === 'model'
    if (u.actual_model && (!primaryActualModel || (isMainPart && !primaryActualFromMain))) {
      primaryActualModel = u.actual_model
      primaryActualModelEnum = u.actual_model_enum ?? null
      primaryActualFromMain = isMainPart
    }
    const actualList = Array.isArray(u.actual_models) ? u.actual_models : []
    for (const entry of actualList) {
      const entryRawIn = Math.max(0, Math.round(entry.input_tokens ?? 0))
      const entryCached = Math.max(0, Math.round(entry.cache_read_tokens ?? 0))
      const entryCacheWrite = Math.max(0, Math.round(entry.cache_write_tokens ?? 0))
      const resolvedRole = part.role && part.role !== 'model' && (!entry.role || entry.role === 'model')
        ? part.role
        : (entry.role || part.role || 'model')
      upsertActual({
        ...entry,
        role: resolvedRole,
        calls: Math.max(0, Math.round(entry.calls ?? 0)),
        input_tokens: toInclusiveInputTokens(entryRawIn, entryCached, entryCacheWrite),
        output_tokens: Math.max(0, Math.round(entry.output_tokens ?? 0)),
        cache_read_tokens: entryCached,
        cache_write_tokens: entryCacheWrite,
        thinking_tokens: Math.max(0, Math.round(entry.thinking_tokens ?? 0)),
        matches_requested: entry.matches_requested ?? null,
      })
    }
  }

  if (!hasAnyUsage) return null

  return {
    input_tokens: inputTokens,
    output_tokens: outputTokens,
    cache_read_tokens: cacheReadTokens,
    cache_write_tokens: cacheWriteTokens,
    thinking_tokens: thinkingTokens,
    model_calls: hasModelCalls ? modelCallsSum : null,
    generation_ms: hasGenerationMs ? generationMsSum : null,
    avg_ttft_ms: ttftSamplesSum > 0 ? Math.round(weightedTtftSum / ttftSamplesSum) : null,
    ttft_samples: ttftSamplesSum > 0 ? ttftSamplesSum : null,
    estimated_cost_usd: hasEstimatedCost ? Number(estimatedCostSum.toFixed(8)) : null,
    model_breakdown: breakdownByKey.size > 0 ? Array.from(breakdownByKey.values()) : null,
    actual_model: primaryActualModel,
    actual_model_enum: primaryActualModelEnum,
    actual_models: actualByKey.size > 0 ? Array.from(actualByKey.values()) : null,
  }
}

export function formatCompactStepUsageSummary(usage?: AntiRunUsage | null): string | null {
  if (!usage) return null
  if (typeof usage.estimated_cost_usd === 'number' && Number.isFinite(usage.estimated_cost_usd) && usage.estimated_cost_usd > 0) {
    return `~${formatEstimatedUsd(usage.estimated_cost_usd)}`
  }
  const rawIn = Math.max(0, Math.round(usage.input_tokens ?? 0))
  const totalOut = Math.max(0, Math.round(usage.output_tokens ?? 0))
  const cached = Math.max(0, Math.round(usage.cache_read_tokens ?? 0))
  const cacheWrite = Math.max(0, Math.round(usage.cache_write_tokens ?? 0))
  const totalIn = toInclusiveInputTokens(rawIn, cached, cacheWrite)
  if (totalIn > 0 || totalOut > 0) {
    return `${formatCompactTokens(totalIn)} in / ${formatCompactTokens(totalOut)} out`
  }
  return null
}

export type AgyAccountTier = 'ultra' | 'pro' | 'plus' | 'enterprise' | 'free'

export interface AccountTierPresentation {
  tier: AgyAccountTier
  shortLabel: string
  fullLabel: string
  glyph: string
  cardBadgeClass: string
  cardFrameAccentClass: string
  pillClass: string
}

const TIER_PRESENTATIONS: Record<AgyAccountTier, Omit<AccountTierPresentation, 'tier' | 'fullLabel'> & { defaultFullLabel: string }> = {
  ultra: {
    shortLabel: 'Ultra',
    defaultFullLabel: 'Google AI Ultra',
    glyph: '✦',
    cardBadgeClass: 'ga-tier-badge--ultra',
    cardFrameAccentClass: 'ga-tier-frame--ultra',
    pillClass: 'ga-account-pill--ultra',
  },
  pro: {
    shortLabel: 'Pro',
    defaultFullLabel: 'Google AI Pro',
    glyph: '◆',
    cardBadgeClass: 'ga-tier-badge--pro',
    cardFrameAccentClass: 'ga-tier-frame--pro',
    pillClass: 'ga-account-pill--pro',
  },
  plus: {
    shortLabel: 'Plus',
    defaultFullLabel: 'Google AI Plus',
    glyph: '◈',
    cardBadgeClass: 'ga-tier-badge--plus',
    cardFrameAccentClass: '',
    pillClass: 'ga-account-pill--plus',
  },
  enterprise: {
    shortLabel: 'Enterprise',
    defaultFullLabel: 'Enterprise',
    glyph: '',
    cardBadgeClass: 'ga-tier-badge--enterprise',
    cardFrameAccentClass: '',
    pillClass: 'ga-account-pill--enterprise',
  },
  free: {
    shortLabel: 'Free',
    defaultFullLabel: 'Free',
    glyph: '',
    cardBadgeClass: 'ga-tier-badge--free',
    cardFrameAccentClass: '',
    pillClass: '',
  },
}

export function resolveAccountTier(
  tier?: string | null,
  tierName?: string | null,
): AccountTierPresentation | null {
  const key = (tier ?? '').trim().toLowerCase() as AgyAccountTier
  if (!key || !(key in TIER_PRESENTATIONS)) return null
  const spec = TIER_PRESENTATIONS[key]
  const cleanFull = (tierName ?? '').trim()
  return {
    tier: key,
    shortLabel: spec.shortLabel,
    fullLabel: cleanFull || spec.defaultFullLabel,
    glyph: spec.glyph,
    cardBadgeClass: spec.cardBadgeClass,
    cardFrameAccentClass: spec.cardFrameAccentClass,
    pillClass: spec.pillClass,
  }
}
