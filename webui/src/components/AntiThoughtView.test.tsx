import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { AntiThoughtModeControls, AntiThoughtView } from './AntiThoughtView'
import { storageKeys } from '@/config/storageKeys'
import { useThoughtTranslationStore } from '@/stores/thoughtTranslationStore'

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

  it('defaults to summary mode, allows toggling raw English original, and switches to bilingual mode', async () => {
    mockTranslateStream.mockImplementation(
      async (
        body: { text: string; mode: 'summary' | 'bilingual' },
        options: { onEvent: (event: Record<string, unknown>) => void },
      ) => {
        if (body.mode === 'summary') {
          options.onEvent({ type: 'delta', delta: '总结：检查 ' })
          options.onEvent({ type: 'done', mode: 'summary', translation: '总结：检查 AntiChat 与 AntiTaskProgress。' })
        } else {
          options.onEvent({ type: 'paragraph_done', index: 0, translation: '先看第一段。' })
          options.onEvent({ type: 'paragraph_done', index: 1, translation: '再看第二段。' })
          options.onEvent({ type: 'done', mode: 'bilingual', paragraphs: ['先看第一段。', '再看第二段。'] })
        }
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
    expect(host.querySelector('[data-thought-original-panel]')).toBeNull()

    // Expand raw English original
    const rawToggle = host.querySelector<HTMLButtonElement>('[data-thought-original-toggle]')!
    act(() => {
      rawToggle.click()
    })
    expect(host.querySelector('[data-thought-original-panel]')?.textContent).toContain('First let me inspect AntiChat.tsx')

    // Switch to bilingual mode and verify paragraph pairing + persisted choice
    const bilingualBtn = host.querySelector<HTMLButtonElement>('[data-thought-mode="bilingual"]')!
    await act(async () => {
      bilingualBtn.click()
    })
    await vi.waitFor(() => {
      expect(host.querySelector('[data-thought-bilingual-zh="0"]')?.textContent).toBe('先看第一段。')
      expect(host.querySelector('[data-thought-bilingual-zh="1"]')?.textContent).toBe('再看第二段。')
    })
    expect(window.localStorage.getItem(storageKeys.agyThoughtTranslationMode)).toBe('bilingual')

    // Switch to original mode (no additional network call beyond existing two)
    const originalBtn = host.querySelector<HTMLButtonElement>('[data-thought-mode="original"]')!
    act(() => {
      originalBtn.click()
    })
    expect(host.querySelector('[data-step-description]')?.textContent).toContain('First let me inspect AntiChat.tsx')
    expect(mockTranslateStream).toHaveBeenCalledTimes(2)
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
  })
})
