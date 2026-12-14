import { describe, expect, it } from 'vitest'
import {
  currentHourStartMs,
  describeQuotaReset,
  fiveHourGeminiReading,
  fiveHourRemainingPct,
  formatCompactStepUsageSummary,
  formatCompactTokens,
  formatEstimatedUsd,
  formatQuotaDuration,
  formatQuotaModelName,
  formatQuotaPct,
  formatRunUsage,
  formatTtftMs,
  geminiPreferredRemainingPct,
  geminiQuotaSummary,
  hasExpiredQuotaReset,
  isUsageStaleForHour,
  mergeAntiRunUsage,
  minVisibleRemainingPct,
  modelRoleLabel,
  nextTopOfHourMs,
  parseQuotaResetMs,
  quotaLimitDisplayLabel,
  resolveAccountTier,
  sortQuotaRows,
  weeklyGeminiReading,
} from './antiUsage'

describe('formatCompactTokens', () => {
  it('formats integers, k, M, and B boundaries cleanly', () => {
    expect(formatCompactTokens(-5)).toBe('0')
    expect(formatCompactTokens(Number.NaN)).toBe('0')
    expect(formatCompactTokens(0)).toBe('0')
    expect(formatCompactTokens(120)).toBe('120')
    expect(formatCompactTokens(999)).toBe('999')
    expect(formatCompactTokens(1_000)).toBe('1k')
    expect(formatCompactTokens(1_500)).toBe('1.5k')
    expect(formatCompactTokens(29_726)).toBe('29.7k')
    expect(formatCompactTokens(90_537)).toBe('90.5k')
    expect(formatCompactTokens(778_033)).toBe('778k')
    expect(formatCompactTokens(999_499)).toBe('999k')
    expect(formatCompactTokens(999_500)).toBe('1M')
    expect(formatCompactTokens(5_461_792)).toBe('5.46M')
    expect(formatCompactTokens(10_500_000)).toBe('10.5M')
    expect(formatCompactTokens(100_000_000)).toBe('100M')
    expect(formatCompactTokens(1_250_000_000)).toBe('1.25B')
  })
})

describe('formatRunUsage', () => {
  it('keeps small inclusive counts concise while supporting legacy exclusive repair', () => {
    const small = formatRunUsage({
      input_tokens: 120,
      output_tokens: 30,
      cache_read_tokens: 60,
      cache_write_tokens: 0,
      thinking_tokens: 0,
    })
    expect(small?.text).toBe('120 in · 30 out · 缓存 50%')
    expect(small?.title).toContain('总输入 120（新输入 60 + 缓存命中 60）')

    // Reproduces the 778,033 exclusive input + 4,683,759 cached read case -> 5.46M total input, 86% cache hit (omits think)
    const highCache = formatRunUsage({
      input_tokens: 778_033,
      output_tokens: 90_537,
      cache_read_tokens: 4_683_759,
      cache_write_tokens: 0,
      thinking_tokens: 29_726,
    })
    expect(highCache?.text).toBe('5.46M in · 90.5k out · 缓存 86%')
    expect(highCache?.title).toBe(
      '总输入 5,461,792（新输入 778,033 + 缓存命中 4,683,759） · 输出 90,537 · 缓存命中率 85.8%',
    )

    // Includes cache_write_tokens when reported
    const withWrite = formatRunUsage({
      input_tokens: 100_000,
      output_tokens: 2_500,
      cache_read_tokens: 60_000,
      cache_write_tokens: 10_000,
      thinking_tokens: 0,
    })
    expect(withWrite?.text).toBe('100k in · 2.5k out · 缓存 60%')
    expect(withWrite?.title).toContain('新输入 30,000 + 缓存命中 60,000 + 缓存写入 10,000')

    // Displays model_calls, avg_ttft_ms, and tok/s when generation_ms >= 150ms without think
    const withSpeed = formatRunUsage({
      input_tokens: 1_000,
      output_tokens: 400,
      cache_read_tokens: 500,
      cache_write_tokens: 0,
      thinking_tokens: 150,
      model_calls: 4,
      generation_ms: 5_000,
      avg_ttft_ms: 1_250,
      ttft_samples: 4,
    })
    expect(withSpeed?.text).toBe('1k in · 400 out · 缓存 50% · 4 次调用 · 首字均值 1.3s · 80.0 tok/s')
    expect(withSpeed?.title).toContain('模型调用 4 次 · 首字平均时间 1.3s（4 次调用平均） · 生成速度 80.0 tok/s（有效输出耗时 5.0s）')

    expect(formatTtftMs(0)).toBe('0ms')
    expect(formatTtftMs(420)).toBe('420ms')
    expect(formatTtftMs(1_250)).toBe('1.3s')
    expect(formatTtftMs(120_400)).toBe('120s')

    // Interrupted run with 0 tokens still displays model_calls / avg_ttft_ms cleanly
    const callOnly = formatRunUsage({
      input_tokens: 0,
      output_tokens: 0,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      thinking_tokens: 0,
      model_calls: 1,
      avg_ttft_ms: 1_100,
      ttft_samples: 1,
    })
    expect(callOnly?.text).toBe('1 次调用 · 首字均值 1.1s')
    expect(callOnly?.title).toBe('模型调用 1 次 · 首字平均时间 1.1s')
    expect(callOnly?.text).not.toContain('0 in')

    expect(formatRunUsage({
      input_tokens: 0,
      output_tokens: 0,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      thinking_tokens: 0,
    })).toBeNull()

    const precomputedSpeed = formatRunUsage({
      input_tokens: 1_250_000,
      output_tokens: 4_500,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      thinking_tokens: 0,
      tokens_per_sec: 88.5,
    })
    expect(precomputedSpeed?.text).toBe('1.25M in · 4.5k out · 88.5 tok/s')
  })
})

describe('geminiQuotaSummary and hourly slot helpers', () => {
  it('picks lowest Gemini 5h and weekly windows and ignores shared 3p rows when Gemini rows exist', () => {
    const summary = geminiQuotaSummary({
      rows: [
        { model: 'Gemini Argon', limit: 'Five Hour Limit Remaining', remaining_pct: 95, resets_at: '2026-11-26T05:00:00Z' },
        { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 72.5, resets_at: '2026-11-26T04:00:00Z' },
        { model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 20.9, resets_at: '2026-12-01T04:00:00Z' },
        { model: 'Claude & GPT (shared)', limit: 'Five Hour Limit Remaining', remaining_pct: 10 },
        { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 5 },
      ],
    })
    expect(summary.fiveHour?.remaining_pct).toBe(72.5)
    expect(summary.weekly?.remaining_pct).toBe(20.9)
    expect(formatQuotaPct(72.5)).toBe('72.5%')
    expect(formatQuotaPct(100)).toBe('100%')

    // Falls back to non-weekly Reported Quota when no explicit 5h row exists
    const singleRow = geminiQuotaSummary({
      rows: [
        { model: 'Gemini', limit: 'Reported Quota', remaining_pct: 42 },
        { model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 60 },
      ],
    })
    expect(singleRow.fiveHour?.remaining_pct).toBe(42)
    expect(singleRow.weekly?.remaining_pct).toBe(60)
    expect(geminiQuotaSummary(null)).toEqual({ fiveHour: null, weekly: null })
  })

  it('picks primary Gemini 5h quota directly for fiveHourRemainingPct instead of cross-model minimum', () => {
    const usage = {
      min_remaining_pct: 6.4,
      rows: [
        { model: 'Gemini Argon', limit: 'Five Hour Limit Remaining', remaining_pct: 40, resets_at: '2026-12-09T05:56:49Z' },
        { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 99, resets_at: '2026-12-09T05:56:49Z' },
        { model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 49, resets_at: '2026-12-12T21:56:49Z' },
        { model: 'GPT', limit: 'Five Hour Limit Remaining', remaining_pct: 12, resets_at: '2026-12-09T03:25:31Z' },
        { model: 'Claude & GPT (shared)', limit: 'Five Hour Limit Remaining', remaining_pct: 6.4, resets_at: '2026-12-09T03:25:31Z' },
        { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 23.8, resets_at: '2026-12-15T15:26:21Z' },
      ],
    }
    // Always shows primary Gemini 5h (99%), not Gemini Argon (40%), GPT (12%), or Claude 5h (6.4%)
    expect(fiveHourRemainingPct(usage)).toBe(99)
    expect(minVisibleRemainingPct(usage)).toBe(12)

    // Non-Gemini 5h rows alone do not populate the Gemini 5h pill
    expect(fiveHourRemainingPct({
      rows: [
        { model: 'GPT', limit: 'Five Hour Limit Remaining', remaining_pct: 25 },
        { model: 'Claude & GPT (shared)', limit: 'Five Hour Limit Remaining', remaining_pct: 6.4 },
      ],
    })).toBeNull()

    // Gemini weekly-only rows do not populate the 5h pill
    expect(fiveHourRemainingPct({
      rows: [{ model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 49 }],
    })).toBeNull()

    // Falls back to Gemini Reported Quota when no explicit 5h row exists
    expect(fiveHourRemainingPct({
      rows: [
        { model: 'Claude', limit: 'Reported Quota', remaining_pct: 15 },
        { model: 'Gemini', limit: 'Reported Quota', remaining_pct: 76 },
      ],
    })).toBe(76)

    // When only Claude rows exist, hidden Claude 5h must not leak into 5h or fallback summary
    const claudeOnly = {
      rows: [
        { model: 'Claude & GPT (shared)', limit: 'Five Hour Limit Remaining', remaining_pct: 6.4 },
        { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 23.8 },
      ],
    }
    expect(fiveHourRemainingPct(claudeOnly)).toBeNull()
    expect(minVisibleRemainingPct(claudeOnly)).toBe(23.8)
    expect(geminiQuotaSummary(claudeOnly)).toEqual({
      fiveHour: null,
      weekly: {
        remaining_pct: 23.8,
        resets_at: null,
        model: 'Claude & GPT (shared)',
        limit: 'Weekly Limit Remaining',
      },
    })

    // Falls back to min_remaining_pct when rows are absent
    expect(minVisibleRemainingPct({ min_remaining_pct: 42 })).toBe(42)
    expect(minVisibleRemainingPct(null)).toBeNull()
  })

  it('detects hour boundaries and usage staleness', () => {
    const now = new Date(2026, 10, 26, 10, 23, 45, 500).getTime()
    const hourStart = currentHourStartMs(now)
    expect(hourStart).toBe(new Date(2026, 10, 26, 10, 0, 0, 0).getTime())
    expect(nextTopOfHourMs(now)).toBe(new Date(2026, 10, 26, 11, 0, 0, 0).getTime())

    expect(isUsageStaleForHour(null, now)).toBe(true)
    expect(isUsageStaleForHour('not-a-date', now)).toBe(true)
    expect(isUsageStaleForHour(new Date(hourStart - 1_000).toISOString(), now)).toBe(true)
    expect(isUsageStaleForHour(new Date(hourStart + 60_000).toISOString(), now)).toBe(false)
  })
})

describe('resolveAccountTier', () => {
  it('maps ultra, pro, plus, enterprise, and free tiers to warm-luxury presentations and rejects unknown values', () => {
    const ultra = resolveAccountTier('ultra', 'Google AI Ultra')
    expect(ultra).toMatchObject({ tier: 'ultra', shortLabel: 'Ultra', fullLabel: 'Google AI Ultra', pillClass: 'ga-account-pill--ultra', cardBadgeClass: 'ga-tier-badge--ultra', cardFrameAccentClass: 'ga-tier-frame--ultra' })

    expect(resolveAccountTier('pro')).toMatchObject({ tier: 'pro', shortLabel: 'Pro', fullLabel: 'Google AI Pro', pillClass: 'ga-account-pill--pro' })
    expect(resolveAccountTier('plus')).toMatchObject({ tier: 'plus', shortLabel: 'Plus', fullLabel: 'Google AI Plus', pillClass: 'ga-account-pill--plus' })
    expect(resolveAccountTier('enterprise')).toMatchObject({ tier: 'enterprise', shortLabel: 'Enterprise', fullLabel: 'Enterprise', pillClass: 'ga-account-pill--enterprise' })
    expect(resolveAccountTier('free')).toMatchObject({ tier: 'free', shortLabel: 'Free', fullLabel: 'Free', pillClass: '' })
    expect(resolveAccountTier(null)).toBeNull()
    expect(resolveAccountTier('unknown')).toBeNull()
  })
})

describe('quotaLimitDisplayLabel and sortQuotaRows', () => {
  it('translates Reported Quota and standard window labels consistently', () => {
    expect(quotaLimitDisplayLabel('Five Hour Limit Remaining')).toBe('5 小时额度')
    expect(quotaLimitDisplayLabel('Weekly Limit Remaining')).toBe('每周额度')
    expect(quotaLimitDisplayLabel('Pro Weekly Limit')).toBe('每周额度')
    expect(quotaLimitDisplayLabel('Reported Quota')).toBe('当前额度')
    expect(quotaLimitDisplayLabel('Custom Limit')).toBe('Custom Limit')
    expect(formatQuotaModelName('Claude & GPT (shared)')).toBe('Claude & GPT')
    expect(formatQuotaModelName('Claude & GPT (SHARED) ')).toBe('Claude & GPT')
    expect(formatQuotaModelName('Gemini')).toBe('Gemini')
  })

  it('deduplicates display rows and orders families & windows deterministically', () => {
    const sorted = sortQuotaRows([
      { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 70, resets_at: '2026-12-01T00:00:00Z' },
      { model: 'Gemini Argon', limit: 'Weekly Limit Remaining', remaining_pct: 90, resets_at: null },
      { model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 60, resets_at: '2026-12-01T00:00:00Z' },
      { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 80, resets_at: '2026-11-26T12:00:00Z' },
      { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 10, resets_at: null },
      { model: 'Claude & GPT (shared)', limit: 'Five Hour Limit Remaining', remaining_pct: 40, resets_at: '2026-11-26T12:00:00Z' },
    ])
    expect(sorted.map(r => `${r.model}|${r.limit}|${r.remaining_pct}`)).toEqual([
      'Gemini|Five Hour Limit Remaining|80',
      'Gemini|Weekly Limit Remaining|60',
      'Gemini Argon|Weekly Limit Remaining|90',
      'Claude & GPT (shared)|Five Hour Limit Remaining|40',
      'Claude & GPT (shared)|Weekly Limit Remaining|70',
    ])
  })
})


describe('estimated USD formatting & per-model breakdown', () => {
  it('formats sub-penny and standard USD amounts accurately', () => {
    expect(formatEstimatedUsd(0)).toBe('$0.00')
    expect(formatEstimatedUsd(0.00004)).toBe('<$0.0001')
    expect(formatEstimatedUsd(0.0024)).toBe('$0.0024')
    expect(formatEstimatedUsd(0.12)).toBe('$0.12')
    expect(formatEstimatedUsd(1.5)).toBe('$1.50')
  })

  it('includes cost estimate and per-model breakdown in formatRunUsage tooltip', () => {
    const res = formatRunUsage({
      input_tokens: 150_000,
      output_tokens: 5_000,
      cache_read_tokens: 100_000,
      cache_write_tokens: 0,
      thinking_tokens: 0,
      model_calls: 3,
      estimated_cost_usd: 0.0042,
      model_breakdown: [
        {
          model: 'gemini-4-neon',
          display_name: 'Gemini 4 Neon',
          role: 'planner',
          calls: 1,
          input_tokens: 50_000,
          output_tokens: 2_000,
          cache_read_tokens: 0,
          cache_write_tokens: 0,
          thinking_tokens: 0,
          estimated_cost_usd: 0.003,
          pricing_source: 'catalog',
        },
        {
          model: 'gemini-4-hydrogen',
          display_name: 'Gemini 4 Hydrogen',
          role: 'executor',
          calls: 2,
          input_tokens: 100_000,
          output_tokens: 3_000,
          cache_read_tokens: 100_000,
          cache_write_tokens: 0,
          thinking_tokens: 0,
          estimated_cost_usd: 0.0012,
          pricing_source: 'catalog',
        },
      ],
    })
    expect(res?.text).toContain('~$0.0042')
    expect(res?.title).toContain('按官方公开 API 价估算 ~$0.0042')
    expect(res?.title).toContain('Gemini 4 Neon(规划) ×1 ~$0.003')
    expect(res?.title).toContain('Gemini 4 Hydrogen(执行) ×2 ~$0.0012')
  })

  it('formats subagent role breakdown with 子代理 label', () => {
    expect(modelRoleLabel('subagent')).toBe('子代理')
    const res = formatRunUsage({
      input_tokens: 200_000,
      output_tokens: 10_000,
      cache_read_tokens: 100_000,
      cache_write_tokens: 0,
      thinking_tokens: 0,
      model_calls: 6,
      estimated_cost_usd: 0.015,
      model_breakdown: [
        {
          model: 'gemini-3.8-flash',
          display_name: 'Gemini 3.8 Flash',
          role: 'subagent',
          calls: 5,
          input_tokens: 150_000,
          output_tokens: 8_000,
          cache_read_tokens: 100_000,
          cache_write_tokens: 0,
          thinking_tokens: 0,
          estimated_cost_usd: 0.012,
          pricing_source: 'catalog',
        },
      ],
    })
    expect(res?.title).toContain('Gemini 3.8 Flash(子代理) ×5 ~$0.01')
  })
})

describe('mergeAntiRunUsage & formatCompactStepUsageSummary', () => {
  it('merges pre-compact and main run usages with role-split breakdown and inclusive token normalization', () => {
    const merged = mergeAntiRunUsage([
      {
        model: 'gemini-2.5-flash',
        displayName: 'Gemini 2.5 Flash',
        role: 'compaction',
        usage: {
          input_tokens: 10_000,
          output_tokens: 1_500,
          cache_read_tokens: 20_000, // legacy exclusive (20k > 10k -> total 30k)
          cache_write_tokens: 0,
          thinking_tokens: 0,
          model_calls: 1,
          generation_ms: 1000,
          avg_ttft_ms: 400,
          ttft_samples: 1,
          estimated_cost_usd: 0.002,
          model_breakdown: [
            {
              model: 'gemini-2.5-flash',
              display_name: 'Gemini 2.5 Flash',
              role: 'model',
              calls: 1,
              input_tokens: 10_000,
              output_tokens: 1_500,
              cache_read_tokens: 20_000,
              cache_write_tokens: 0,
              thinking_tokens: 0,
              estimated_cost_usd: 0.002,
              pricing_source: 'catalog',
            },
          ],
        },
      },
      {
        model: 'claude-4-5-sonnet',
        displayName: 'Claude 4.5 Sonnet',
        role: 'model',
        usage: {
          input_tokens: 50_000,
          output_tokens: 2_500,
          cache_read_tokens: 30_000,
          cache_write_tokens: 0,
          thinking_tokens: 500,
          model_calls: 3,
          generation_ms: 4000,
          avg_ttft_ms: 800,
          ttft_samples: 3,
          estimated_cost_usd: 0.038,
          model_breakdown: null,
        },
      },
    ])
    expect(merged).not.toBeNull()
    expect(merged?.input_tokens).toBe(80_000)
    expect(merged?.output_tokens).toBe(4_000)
    expect(merged?.cache_read_tokens).toBe(50_000)
    expect(merged?.model_calls).toBe(4)
    expect(merged?.avg_ttft_ms).toBe(700)
    expect(merged?.ttft_samples).toBe(4)
    expect(merged?.estimated_cost_usd).toBe(0.04)
    expect(merged?.model_breakdown).toHaveLength(2)
    expect(merged?.model_breakdown?.[0]?.role).toBe('compaction')
    expect(merged?.model_breakdown?.[1]?.role).toBe('model')

    const formatted = formatRunUsage(merged)
    expect(formatted?.text).toContain('80k in · 4k out · 缓存 63%')
    expect(formatted?.text).toContain('~$0.04')
    expect(formatted?.title).toContain('分模型 Gemini 2.5 Flash(压缩) ×1 ~$0.002 / Claude 4.5 Sonnet ×3 ~$0.04')
  })

  it('formats compact step summary preferring usd and falling back to tokens', () => {
    expect(formatCompactStepUsageSummary({
      input_tokens: 28_000,
      output_tokens: 1_100,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      thinking_tokens: 0,
      estimated_cost_usd: 0.0025,
    })).toBe('~$0.0025')
    expect(formatCompactStepUsageSummary({
      input_tokens: 28_000,
      output_tokens: 1_100,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      thinking_tokens: 0,
      estimated_cost_usd: null,
    })).toBe('28k in / 1.1k out')
    expect(formatCompactStepUsageSummary(null)).toBeNull()
  })

  it('shows actual models and summarizes mismatched calls in usage tooltip', () => {
    const res = formatRunUsage({
      input_tokens: 120_000,
      output_tokens: 3_000,
      cache_read_tokens: 60_000,
      cache_write_tokens: 0,
      thinking_tokens: 0,
      model_calls: 3,
      estimated_cost_usd: 0.015,
      actual_model: 'gemini-4-hydrogen-tiered-high',
      actual_model_enum: 'MODEL_PLACEHOLDER_M530',
      actual_models: [
        {
          model: 'gemini-4-hydrogen-tiered-high',
          model_enum: 'MODEL_PLACEHOLDER_M530',
          role: 'model',
          calls: 2,
          input_tokens: 80_000,
          output_tokens: 2_000,
          cache_read_tokens: 40_000,
          cache_write_tokens: 0,
          thinking_tokens: 0,
          matches_requested: false,
        },
        {
          model: 'gemini-4-hydrogen-high',
          model_enum: 'MODEL_PLACEHOLDER_M525',
          role: 'model',
          calls: 1,
          input_tokens: 40_000,
          output_tokens: 1_000,
          cache_read_tokens: 20_000,
          cache_write_tokens: 0,
          thinking_tokens: 0,
          matches_requested: true,
        },
      ],
    })
    expect(res?.title).toContain(
      '实调模型 gemini-4-hydrogen-tiered-high [MODEL_PLACEHOLDER_M530] ×2 / gemini-4-hydrogen-high [MODEL_PLACEHOLDER_M525] ×1',
    )
    expect(res?.title).toContain('不一致调用 2 次（gemini-4-hydrogen-tiered-high [MODEL_PLACEHOLDER_M530] ×2）')

    const matched = formatRunUsage({
      input_tokens: 40_000,
      output_tokens: 1_000,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      thinking_tokens: 0,
      model_calls: 1,
      actual_models: [
        {
          model: 'gemini-4-hydrogen-high',
          model_enum: 'MODEL_PLACEHOLDER_M525',
          role: 'model',
          calls: 1,
          input_tokens: 40_000,
          output_tokens: 1_000,
          cache_read_tokens: 0,
          cache_write_tokens: 0,
          thinking_tokens: 0,
          matches_requested: true,
        },
      ],
    })
    expect(matched?.title).toContain('实调模型 gemini-4-hydrogen-high [MODEL_PLACEHOLDER_M525]')
    expect(matched?.title).not.toContain('不一致调用')
  })

  it('preserves and merges actual_models across merged compact and main turns', () => {
    const merged = mergeAntiRunUsage([
      {
        role: 'compaction',
        usage: {
          input_tokens: 10_000,
          output_tokens: 500,
          cache_read_tokens: 0,
          cache_write_tokens: 0,
          thinking_tokens: 0,
          model_calls: 1,
          actual_model: 'gemini-4-hydrogen-tiered-high',
          actual_models: [
            {
              model: 'gemini-4-hydrogen-tiered-high',
              model_enum: 'MODEL_PLACEHOLDER_M530',
              role: 'compaction',
              calls: 1,
              input_tokens: 10_000,
              output_tokens: 500,
              cache_read_tokens: 0,
              cache_write_tokens: 0,
              thinking_tokens: 0,
              matches_requested: false,
            },
          ],
        },
      },
      {
        role: 'model',
        usage: {
          input_tokens: 30_000,
          output_tokens: 1_000,
          cache_read_tokens: 0,
          cache_write_tokens: 0,
          thinking_tokens: 0,
          model_calls: 1,
          actual_model: 'gemini-4-neon-high',
          actual_model_enum: 'MODEL_PLACEHOLDER_M532',
          actual_models: [
            {
              model: 'gemini-4-neon-high',
              model_enum: 'MODEL_PLACEHOLDER_M532',
              role: 'model',
              calls: 1,
              input_tokens: 30_000,
              output_tokens: 1_000,
              cache_read_tokens: 0,
              cache_write_tokens: 0,
              thinking_tokens: 0,
              matches_requested: true,
            },
          ],
        },
      },
    ])
    expect(merged?.actual_model).toBe('gemini-4-neon-high')
    expect(merged?.actual_model_enum).toBe('MODEL_PLACEHOLDER_M532')
    expect(merged?.actual_models).toHaveLength(2)
    const formatted = formatRunUsage(merged)
    expect(formatted?.title).toContain('不一致调用 1 次（gemini-4-hydrogen-tiered-high [MODEL_PLACEHOLDER_M530](压缩) ×1）')
  })
})

describe('Gemini primary readings, reset countdowns, and preferred failover scoring', () => {
  it('picks primary Gemini 5h and weekly readings including resets_at without Claude leakage', () => {
    const usage = {
      rows: [
        { model: 'Gemini Argon', limit: 'Five Hour Limit Remaining', remaining_pct: 40, resets_at: '2026-12-14T15:00:00Z' },
        { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 82, resets_at: '2026-12-14T14:30:00Z' },
        { model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 64.5, resets_at: '2026-12-18T00:00:00Z' },
        { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 5, resets_at: '2026-12-15T00:00:00Z' },
      ],
    }
    expect(fiveHourGeminiReading(usage)).toEqual({
      model: 'Gemini',
      limit: 'Five Hour Limit Remaining',
      remaining_pct: 82,
      resets_at: '2026-12-14T14:30:00Z',
    })
    expect(weeklyGeminiReading(usage)).toEqual({
      model: 'Gemini',
      limit: 'Weekly Limit Remaining',
      remaining_pct: 64.5,
      resets_at: '2026-12-18T00:00:00Z',
    })
    // Failover score uses Gemini pool (ignoring Claude Weekly 5%) when Gemini rows exist
    expect(geminiPreferredRemainingPct(usage)).toBe(40)
    expect(geminiPreferredRemainingPct({
      rows: [
        { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 90 },
        { model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 75 },
        { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 2 },
      ],
    })).toBe(75)
    // Falls back cleanly when no Gemini rows exist
    expect(geminiPreferredRemainingPct({
      rows: [{ model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 33 }],
    })).toBe(33)
  })

  it('describes future reset countdowns, expired reset timestamps, and filters epoch sentinels', () => {
    const now = Date.parse('2026-12-14T12:00:00Z')
    expect(parseQuotaResetMs(null)).toBeNull()
    expect(parseQuotaResetMs('1970-01-01T00:00:00Z')).toBeNull()
    expect(parseQuotaResetMs('0001-01-01T00:00:00Z')).toBeNull()

    expect(formatQuotaDuration(30_000)).toBe('<1m')
    expect(formatQuotaDuration(25 * 60_000)).toBe('25m')
    expect(formatQuotaDuration(2 * 3_600_000)).toBe('2h')
    expect(formatQuotaDuration((2 * 60 + 15) * 60_000)).toBe('2h15m')
    expect(formatQuotaDuration(3 * 86_400_000 + 4 * 3_600_000)).toBe('3d4h')

    expect(describeQuotaReset('1970-01-01T00:00:00Z', now)).toBeNull()
    expect(describeQuotaReset('2026-12-14T14:15:00Z', now)).toEqual({
      ms: Date.parse('2026-12-14T14:15:00Z'),
      expired: false,
      countdownText: '2h15m',
    })
    expect(describeQuotaReset('2026-12-14T11:55:00Z', now)).toEqual({
      ms: Date.parse('2026-12-14T11:55:00Z'),
      expired: true,
      countdownText: null,
    })

    // Ignores hidden Claude 5h rows when checking expired reset timestamps
    expect(hasExpiredQuotaReset([
      { model: 'Claude & GPT (shared)', limit: 'Five Hour Limit Remaining', resets_at: '2026-12-14T11:00:00Z' },
      { model: 'Gemini', limit: 'Five Hour Limit Remaining', resets_at: '2026-12-14T14:00:00Z' },
    ], now)).toBe(false)
    expect(hasExpiredQuotaReset([
      { model: 'Gemini', limit: 'Five Hour Limit Remaining', resets_at: '2026-12-14T11:00:00Z' },
    ], now)).toBe(true)
  })
})
