// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { AntiTaskChecklistDock } from './AntiTaskChecklistDock'
import { storageKeys } from '@/config/storageKeys'
import { useThoughtTranslationStore } from '@/stores/thoughtTranslationStore'

;(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const mockTranslateProgress = vi.fn()

vi.mock('@/api/client', () => ({
  api: {
    uiPreferences: vi.fn(() => Promise.resolve({ configured: false, settings: {} })),
    saveUiPreferences: vi.fn(() => Promise.resolve({ configured: true, settings: {} })),
  },
  antiApi: {
    translateProgress: (...args: unknown[]) => mockTranslateProgress(...args),
  },
}))

describe('AntiTaskChecklistDock auto-translation', () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(() => {
    window.localStorage.clear()
    useThoughtTranslationStore.getState().resetCacheForTests()
    mockTranslateProgress.mockReset()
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

  it('auto-translates English steps and focus, supports toggling original, and caches across status updates', async () => {
    let resolveFirst!: (val: { translations: Record<string, string> }) => void
    mockTranslateProgress.mockImplementationOnce(
      () => new Promise((resolve) => { resolveFirst = resolve }),
    )

    const initialSteps = [
      { title: 'Inspect codebase', status: 'in_progress' as const },
      { title: 'Run pytest', status: 'pending' as const },
    ]

    await act(async () => {
      root.render(
        <AntiTaskChecklistDock
          steps={initialSteps}
          focus="Building progress dock"
          running
          sessionKey="s-en-1"
        />,
      )
    })

    // Immediately shows original English before translation resolves (fallback原文)
    expect(host.textContent).toContain('Inspect codebase')
    expect(host.textContent).toContain('Run pytest')
    expect(host.querySelector('[data-anti-checklist-focus]')?.textContent).toContain('Building progress dock')
    expect(host.querySelector('[data-anti-checklist-lang-toggle]')).toBeNull()
    expect(mockTranslateProgress).toHaveBeenCalledTimes(1)
    expect(mockTranslateProgress).toHaveBeenCalledWith([
      'Building progress dock',
      'Inspect codebase',
      'Run pytest',
    ])

    await act(async () => {
      resolveFirst({
        translations: {
          'Building progress dock': '构建进度清单栏',
          'Inspect codebase': '检查代码库',
          'Run pytest': '运行 pytest',
        },
      })
    })

    await vi.waitFor(() => {
      expect(host.textContent).toContain('检查代码库')
      expect(host.textContent).toContain('运行 pytest')
      expect(host.querySelector('[data-anti-checklist-focus]')?.textContent).toContain('当前焦点：构建进度清单栏')
    })

    // Hover tooltip retains English original
    const firstItemText = host.querySelector('[data-anti-checklist-item="in_progress"] span[title]')
    expect(firstItemText?.getAttribute('title')).toBe('原文：Inspect codebase')
    expect(window.localStorage.getItem(storageKeys.agyProgressTranslations)).toContain('检查代码库')

    // User can toggle back to English original and back to Chinese translation
    const langToggle = host.querySelector<HTMLButtonElement>('[data-anti-checklist-lang-toggle]')!
    expect(langToggle.textContent).toBe('原文')
    act(() => {
      langToggle.click()
    })
    expect(host.textContent).toContain('Inspect codebase')
    expect(langToggle.textContent).toBe('译文')
    act(() => {
      langToggle.click()
    })
    expect(host.textContent).toContain('检查代码库')

    // Subsequent status update with one newly added step only translates the new step
    mockTranslateProgress.mockResolvedValueOnce({
      translations: { 'Verify vitest suite': '验证 vitest 套件' },
    })
    await act(async () => {
      root.render(
        <AntiTaskChecklistDock
          steps={[
            { title: 'Inspect codebase', status: 'done' },
            { title: 'Run pytest', status: 'in_progress' },
            { title: 'Verify vitest suite', status: 'pending' },
          ]}
          focus="Building progress dock"
          running
          sessionKey="s-en-1"
        />,
      )
    })

    await vi.waitFor(() => {
      expect(host.textContent).toContain('验证 vitest 套件')
    })
    expect(mockTranslateProgress).toHaveBeenCalledTimes(2)
    expect(mockTranslateProgress).toHaveBeenLastCalledWith(['Verify vitest suite'])
  })

  it('falls back cleanly to original English on translation failure without retry storms', async () => {
    mockTranslateProgress.mockRejectedValueOnce(new Error('502 Bad Gateway'))

    const steps = [{ title: 'Investigate network failure', status: 'in_progress' as const }]
    await act(async () => {
      root.render(
        <AntiTaskChecklistDock
          steps={steps}
          focus="Debugging connection"
          running
          sessionKey="s-err"
        />,
      )
    })

    await vi.waitFor(() => {
      expect(mockTranslateProgress).toHaveBeenCalledTimes(1)
    })

    expect(host.textContent).toContain('Investigate network failure')
    expect(host.querySelector('[data-anti-checklist-focus]')?.textContent).toContain('Debugging connection')
    expect(host.querySelector('[data-anti-checklist-lang-toggle]')).toBeNull()

    // Re-rendering with same failing step during cooldown does not hammer the backend
    await act(async () => {
      root.render(
        <AntiTaskChecklistDock
          steps={[{ title: 'Investigate network failure', status: 'done' }]}
          focus="Debugging connection"
          running
          sessionKey="s-err"
        />,
      )
    })
    expect(mockTranslateProgress).toHaveBeenCalledTimes(1)
    expect(host.textContent).toContain('Investigate network failure')
  })

  it('skips translation calls for Chinese or mixed CJK checklists and keeps embedded card compact & left-aligned', async () => {
    await act(async () => {
      root.render(
        <AntiTaskChecklistDock
          steps={[
            { title: '分析协议格式', status: 'done' },
            { title: '修复 bug', status: 'in_progress' },
            { title: '检查 AntiChat.tsx', status: 'pending' },
          ]}
          focus="构建底部任务进度条"
          running
          embedded
          sessionKey="s-zh"
        />,
      )
    })

    const dock = host.querySelector('[data-anti-task-checklist]')
    expect(dock?.classList.contains('w-fit')).toBe(true)
    expect(dock?.classList.contains('max-w-full')).toBe(true)
    expect(dock?.classList.contains('w-full')).toBe(false)
    expect(dock?.classList.contains('mx-auto')).toBe(false)
    expect(mockTranslateProgress).not.toHaveBeenCalled()
    expect(host.querySelector('[data-anti-checklist-lang-toggle]')).toBeNull()
  })
})
