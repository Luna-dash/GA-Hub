import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { AntiLiveThoughtTicker, AntiThoughtModeControls, AntiThoughtView } from './AntiThoughtView'
import { storageKeys } from '@/config/storageKeys'
import { extractSealedThoughtSegments, useThoughtTranslationStore } from '@/stores/thoughtTranslationStore'

const mockTranslateStream = vi.fn()

vi.mock('@/api/client', () => ({
  api: {
    uiPreferences: vi.fn(() => Promise.resolve({ configured: false, settings: {} })),
    saveUiPreferences: vi.fn(() => Promise.resolve({ configured: true, settings: {} })),
  },
  antiApi: {
    translateThoughtStream: (...args: unknown[]) => mockTranslateStream(...args),
  },
}))

describe('AntiThoughtView', () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    window.localStorage.clear()
    useThoughtTranslationStore.getState().resetCacheForTests()
    mockTranslateStream.mockReset()
    host = document.createElement('div')
    document.body.appendChild(host)
    root = createRoot(host)
  })

  afterEach(() => {
    act(() => {
      root.unmount()
    })
    host.remove()
  })

  it('defaults to summary mode via SSE, omits bilingual mode, toggles raw original, and falls back legacy bilingual preference', async () => {
    mockTranslateStream.mockImplementation(
      async (
        _body: { text: string; mode: 'summary' | 'ticker' },
        options: { onEvent: (event: Record<string, unknown>) => void },
      ) => {
        options.onEvent({ type: 'delta', delta: '总结：检查 ' })
        options.onEvent({ type: 'done', mode: 'summary', translation: '总结：检查 AntiChat 与 AntiTaskProgress。' })
      },
    )

    const english = 'First let me inspect AntiChat.tsx carefully.\n\nThen check AntiTaskProgress.tsx steps.'
    await act(async () => {
      root.render(
        <div>
          <AntiThoughtModeControls text={english} />
          <AntiThoughtView description={english} active={false} />
        </div>,
      )
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-thought-view="summary"]')?.textContent).toContain('总结：检查 AntiChat 与 AntiTaskProgress。')
    })
    expect(host.querySelector('[data-thought-mode="bilingual"]')).toBeNull()
    expect(host.querySelector('[data-thought-original-panel]')).toBeNull()

    // Expand raw English original
    const rawToggle = host.querySelector<HTMLButtonElement>('[data-thought-original-toggle]')!
    act(() => {
      rawToggle.click()
    })
    expect(host.querySelector('[data-thought-original-panel]')?.textContent).toContain('First let me inspect AntiChat.tsx')

    // Switch to original mode (no additional network call)
    const originalBtn = host.querySelector<HTMLButtonElement>('[data-thought-mode="original"]')!
    act(() => {
      originalBtn.click()
    })
    expect(host.querySelector('[data-step-description]')?.textContent).toContain('First let me inspect AntiChat.tsx')
    expect(window.localStorage.getItem(storageKeys.agyThoughtTranslationMode)).toBe('original')
    expect(mockTranslateStream).toHaveBeenCalledTimes(1)

    // Legacy 'bilingual' value in storage safely falls back to 'summary'
    window.localStorage.setItem(storageKeys.agyThoughtTranslationMode, 'bilingual')
    act(() => {
      useThoughtTranslationStore.getState().syncModeFromStorage()
    })
    expect(useThoughtTranslationStore.getState().mode).toBe('summary')
  })

  it('defers translation while thought step is still ACTIVE', async () => {
    const english = 'Streaming English thought step that is still running right now.'
    await act(async () => {
      root.render(<AntiThoughtView description={english} active />)
    })

    expect(mockTranslateStream).not.toHaveBeenCalled()
    expect(host.querySelector('[data-thought-translating-pending]')?.textContent).toContain('思考生成中')
  })

  it('falls back gracefully to English original with retry on translation error', async () => {
    mockTranslateStream.mockRejectedValueOnce(new Error('network down'))

    const english = 'Let me check why the sidebar icon is glowing red.'
    await act(async () => {
      root.render(<AntiThoughtView description={english} active={false} />)
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-thought-error]')?.textContent).toContain('network down')
    })
    expect(host.querySelector('[data-step-description]')?.textContent).toContain(english)

    mockTranslateStream.mockImplementationOnce(
      async (
        _body: { text: string; mode: string },
        options: { onEvent: (event: Record<string, unknown>) => void },
      ) => {
        options.onEvent({ type: 'done', mode: 'summary', translation: '重译成功：排查侧边栏图标状态。' })
      },
    )
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-thought-retry]')!.click()
    })
    await vi.waitFor(() => {
      expect(host.querySelector('[data-thought-view="summary"]')?.textContent).toContain('重译成功：排查侧边栏图标状态。')
    })
  })

  it('splits sealed segments during active streaming and renders scrolling bottom ticker until done', async () => {
    mockTranslateStream.mockImplementation(
      async (
        body: { text: string; mode: string },
        options: { onEvent: (event: Record<string, unknown>) => void },
      ) => {
        expect(body.mode).toBe('ticker')
        const zh = body.text.includes('first paragraph')
          ? '正在检查第一个文件。'
          : '准备验证第二个模块。'
        options.onEvent({ type: 'delta', delta: zh })
        options.onEvent({ type: 'done', mode: 'ticker', translation: zh })
      },
    )

    // Still streaming paragraph without blank-line break -> do not split mid-paragraph
    const longSingleParagraph =
      'Let me inspect the entire data flow first to understand how session runtimes synchronize across components. '
      + 'Next I need to check the cache invalidation paths in both SessionRail and useSessionUnreadEffects. '
      + 'Finally I should confirm whether any edge cases exist.'
    const segsBeforeSeal = extractSealedThoughtSegments([
      { index: 1, kind: 'thought', state: 'ACTIVE', description: longSingleParagraph },
    ])
    expect(segsBeforeSeal).toHaveLength(0)

    const segsAfterParagraphClose = extractSealedThoughtSegments([
      { index: 1, kind: 'thought', state: 'ACTIVE', description: `${longSingleParagraph}\n\n` },
    ])
    expect(segsAfterParagraphClose).toHaveLength(1)
    expect(segsAfterParagraphClose[0].text).toBe(longSingleParagraph)

    const activeSteps = [
      {
        index: 1,
        kind: 'thought',
        state: 'ACTIVE',
        description: 'Inspect the first paragraph in detail right now.\n\nStill typing second part without',
      },
      {
        index: 2,
        kind: 'thought',
        state: 'DONE',
        description: 'Verify the second module implementation cleanly.',
      },
    ]

    await act(async () => {
      root.render(<AntiLiveThoughtTicker steps={activeSteps} active />)
    })

    await vi.waitFor(() => {
      const scrollBox = host.querySelector('[data-anti-live-thought-scroll]')
      expect(scrollBox).not.toBeNull()
      expect(scrollBox?.className).toContain('max-h-32')
      expect(scrollBox?.className).toContain('overflow-y-auto')
      expect(scrollBox?.textContent).toContain('正在检查第一个文件。')
      expect(scrollBox?.textContent).toContain('准备验证第二个模块。')
    })
    // Unsealed tail "Still typing second part without" must NOT have triggered a third call
    expect(mockTranslateStream).toHaveBeenCalledTimes(2)

    // Collapse & expand live ticker
    act(() => {
      host.querySelector<HTMLButtonElement>('[data-anti-live-thought-collapse]')!.click()
    })
    expect(host.querySelector('[data-anti-live-thought-ticker]')).toBeNull()
    expect(host.querySelector('[data-anti-live-thought-expand]')?.textContent).toContain('2 条')

    act(() => {
      host.querySelector<HTMLButtonElement>('[data-anti-live-thought-expand]')!.click()
    })
    expect(host.querySelector('[data-anti-live-thought-ticker]')).not.toBeNull()

    // Disappears once run finishes
    await act(async () => {
      root.render(<AntiLiveThoughtTicker steps={activeSteps} active={false} />)
    })
    expect(host.querySelector('[data-anti-live-thought-ticker]')).toBeNull()
  })

  it('reuses backend-pushed step.thought_ticker without firing redundant client translation requests', async () => {
    await act(async () => {
      root.render(
        <AntiLiveThoughtTicker
          steps={[
            {
              index: 1,
              kind: 'thought',
              state: 'ACTIVE',
              description: 'First paragraph checking backend routes.\n\nStill typing tail',
              thought_ticker: ['后端直推：检查路由配置。'],
            },
          ]}
          active
        />,
      )
    })

    const scrollBox = host.querySelector('[data-anti-live-thought-scroll]')
    expect(scrollBox?.textContent).toContain('后端直推：检查路由配置。')
    expect(mockTranslateStream).not.toHaveBeenCalled()
  })

  it('renders native Chinese thought steps directly in the live ticker without translation API calls', async () => {
    const activeSteps = [
      {
        index: 1,
        kind: 'thought',
        state: 'DONE',
        description: '**排查思考状态显示异常**\n\n我正在核查界面偏好配置与后台服务日志。',
      },
      {
        index: 2,
        kind: 'thought',
        state: 'DONE',
        description: '先对比时间戳，再确认是否是上游已直出中文摘要。',
      },
      {
        index: 3,
        kind: 'thought',
        state: 'ACTIVE',
        description: '**等待正文闭合**\n\n正在输出中',
      },
    ]

    await act(async () => {
      root.render(<AntiLiveThoughtTicker steps={activeSteps} active />)
    })

    const scrollBox = host.querySelector('[data-anti-live-thought-scroll]')
    expect(scrollBox).not.toBeNull()
    expect(scrollBox?.textContent).toContain('排查思考状态显示异常：我正在核查界面偏好配置与后台服务日志。')
    expect(scrollBox?.textContent).not.toContain('**')
    expect(scrollBox?.textContent).toContain('先对比时间戳，再确认是否是上游已直出中文摘要。')
    // Unsealed Chinese heading+body waits until DONE so it does not flicker as duplicate lines
    expect(scrollBox?.textContent).not.toContain('等待正文闭合')
    expect(mockTranslateStream).not.toHaveBeenCalled()

    // While only an unsealed ACTIVE Chinese thought exists, keep the pulsing card visible
    await act(async () => {
      root.render(
        <AntiLiveThoughtTicker
          steps={[{ index: 4, kind: 'thought', state: 'ACTIVE', description: '**正在分析**\n\n检查中' }]}
          active
        />,
      )
    })
    expect(host.querySelector('[data-anti-live-thought-pending]')?.textContent).toContain('思考中')
    expect(mockTranslateStream).not.toHaveBeenCalled()

    // Mixed Chinese heading + English sentence preserves backend thought_ticker alignment
    await act(async () => {
      root.render(
        <AntiLiveThoughtTicker
          steps={[
            {
              index: 5,
              kind: 'thought',
              state: 'DONE',
              description: '**检查路由**\n\nInspect the backend routing table carefully.',
              thought_ticker: ['后端直推：检查路由表。'],
            },
            {
              index: 6,
              kind: 'thought',
              state: 'DONE',
              description: 'Checking files.',
            },
          ]}
          active
        />,
      )
    })
    const mixedItems = [...host.querySelectorAll('[data-anti-live-thought-item]')].map(el => el.textContent)
    expect(mixedItems).toEqual(['检查路由', '后端直推：检查路由表。'])
    expect(mockTranslateStream).not.toHaveBeenCalled()

    // Still hidden in explicit original mode
    act(() => {
      useThoughtTranslationStore.getState().setMode('original')
    })
    expect(host.querySelector('[data-anti-live-thought-ticker]')).toBeNull()
  })

  it('uses pre-synced summary prop without calling stream API and caches fetched summaries in memory only', async () => {
    const english = 'Inspect synced history summary cleanly.'
    await act(async () => {
      root.render(
        <AntiThoughtView
          description={english}
          active={false}
          summary="已持久化思考摘要：直接命中缓存展示。"
        />,
      )
    })
    expect(mockTranslateStream).not.toHaveBeenCalled()
    expect(host.querySelector('[data-thought-view="summary"]')?.textContent).toContain('已持久化思考摘要：直接命中缓存展示。')

    mockTranslateStream.mockImplementationOnce(
      async (
        _body: { text: string; mode: string },
        options: { onEvent: (event: Record<string, unknown>) => void },
      ) => {
        options.onEvent({ type: 'done', mode: 'summary', translation: '首轮翻译并缓存在内存。' })
      },
    )
    const english2 = 'Second English thought that should cache cleanly in memory only.'
    await act(async () => {
      root.render(<AntiThoughtView description={english2} active={false} />)
    })
    await vi.waitFor(() => {
      expect(host.querySelector('[data-thought-view="summary"]')?.textContent).toContain('首轮翻译并缓存在内存。')
    })
    expect(window.localStorage.length).toBe(0)

    // Re-mounting the same text reuses memory cache without another request.
    await act(async () => {
      root.render(<AntiThoughtView description={english} active={false} summary="已持久化思考摘要：直接命中缓存展示。" />)
    })
    await act(async () => {
      root.render(<AntiThoughtView description={english2} active={false} />)
    })
    expect(mockTranslateStream).toHaveBeenCalledTimes(1)
  })
})
