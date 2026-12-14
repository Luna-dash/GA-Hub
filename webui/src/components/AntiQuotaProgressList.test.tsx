import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AntiQuotaProgressList, formatQuotaTime, quotaBarTone, quotaTone } from './AntiQuotaProgressList'

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('AntiQuotaProgressList', () => {
  it('uses balanced blue and clear warning/danger tones across remaining percentage thresholds', () => {
    expect(quotaTone(80)).toContain('text-quota-blue-text')
    expect(quotaTone(30)).toContain('text-status-warning-hot')
    expect(quotaTone(10)).toContain('text-status-danger')

    expect(quotaBarTone(80)).toContain('from-quota-blue/')
    expect(quotaBarTone(30)).toContain('from-status-warning-hot/')
    expect(quotaBarTone(10)).toContain('from-status-danger/')
  })

  it('renders slender borderless progress tracks and soft capsule badges', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
    const host = document.createElement('div')
    document.body.append(host)
    const root = createRoot(host)
    try {
      await act(async () => {
        root.render(
          <AntiQuotaProgressList
            ariaPrefix="主账号"
            rows={[
              { model: 'gemini-3-pro (shared)', limit: '5h', remaining_pct: 120, resets_at: null },
              { model: 'claude-4-sonnet', limit: '7d', remaining_pct: 32.5, resets_at: '2026-11-28T10:30:00Z' },
              { model: 'gpt-5', limit: '5h', remaining_pct: -4, resets_at: null },
            ]}
          />,
        )
      })

      const bars = [...host.querySelectorAll<HTMLElement>('[role="progressbar"]')]
      expect(bars).toHaveLength(3)
      expect(bars[0].getAttribute('aria-valuenow')).toBe('100')
      expect(bars[0].className).toContain('h-1')
      expect(bars[0].className).not.toContain('ring-1')
      expect(bars[1].getAttribute('aria-valuenow')).toBe('32.5')
      expect(bars[2].getAttribute('aria-valuenow')).toBe('0')

      const items = [...host.querySelectorAll('[data-anti-quota-bars] > li')]
      expect(items[0].querySelector('span')?.textContent).toBe('gemini-3-pro')
      expect(items[0].textContent).toContain('满额未消耗')
      expect(items[1].querySelector('time')).not.toBeNull()
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('omits Claude 5h quota rows while preserving Claude weekly and other 5h rows', async () => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
    const host = document.createElement('div')
    document.body.append(host)
    const root = createRoot(host)
    try {
      await act(async () => {
        root.render(
          <AntiQuotaProgressList
            rows={[
              { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 82, resets_at: null },
              { model: 'Claude & GPT (shared)', limit: 'Five Hour Limit Remaining', remaining_pct: 40, resets_at: null },
              { model: 'Claude', limit: '5h', remaining_pct: 25, resets_at: null },
              { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 95, resets_at: '2026-12-01T00:00:00Z' },
            ]}
          />,
        )
      })

      const bars = [...host.querySelectorAll<HTMLElement>('[role="progressbar"]')]
      expect(bars).toHaveLength(2)
      expect(host.textContent).toContain('Gemini')
      expect(host.textContent).toContain('Claude & GPT')
      expect(host.textContent).toContain('95%')
      expect(host.textContent).not.toContain('40%')
      expect(host.textContent).not.toContain('25%')
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('treats epoch-zero reset timestamps as untouched full buckets', async () => {
    expect(formatQuotaTime('1970-01-01T00:00:00Z')).toBeNull()
    expect(formatQuotaTime('0001-01-01T00:00:00Z')).toBeNull()
    expect(formatQuotaTime('2026-12-07T14:30:00Z')).not.toBeNull()

    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
    const host = document.createElement('div')
    document.body.append(host)
    const root = createRoot(host)
    try {
      await act(async () => {
        root.render(
          <AntiQuotaProgressList
            rows={[
              {
                model: 'Claude & GPT (shared)',
                limit: 'Weekly Limit Remaining',
                remaining_pct: 100,
                resets_at: '1970-01-01T00:00:00Z',
              },
            ]}
          />,
        )
      })

      const item = host.querySelector('[data-anti-quota-bars] > li')
      expect(item).not.toBeNull()
      expect(item?.querySelector('time')).toBeNull()
      expect(item?.textContent).toContain('满额未消耗')
      expect(item?.textContent).not.toContain('1月1日')
    } finally {
      await act(async () => root.unmount())
    }
  })

  it('displays relative countdown for future resets and stale warning once reset time passes', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-14T10:00:00Z'))
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
    const host = document.createElement('div')
    document.body.append(host)
    const root = createRoot(host)
    try {
      await act(async () => {
        root.render(
          <AntiQuotaProgressList
            rows={[
              {
                model: 'Gemini',
                limit: 'Five Hour Limit Remaining',
                remaining_pct: 72,
                resets_at: '2026-12-14T12:15:00Z',
              },
              {
                model: 'Gemini',
                limit: 'Weekly Limit Remaining',
                remaining_pct: 40,
                resets_at: '2026-12-14T09:00:00Z',
              },
            ]}
          />,
        )
      })

      const items = [...host.querySelectorAll('[data-anti-quota-bars] > li')]
      expect(items).toHaveLength(2)
      expect(items[0].querySelector('time')?.textContent).toContain('2h15m后重置')
      expect(items[1].querySelector('time')?.textContent).toBe('已过重置 · 待刷新')
      expect(items[1].querySelector('time')?.className).toContain('text-status-warning')

      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000)
      })
      expect(items[0].querySelector('time')?.textContent).toContain('2h14m后重置')
    } finally {
      await act(async () => root.unmount())
    }
  })
})
