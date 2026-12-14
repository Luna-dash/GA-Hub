// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AntiSubagentStrip } from './AntiSubagentStrip'
import type { AntiSubagentItem } from '@/api/client'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const itemsFixture: AntiSubagentItem[] = [
  {
    conversation_id: 'parent-1',
    role: 'Researcher',
    type_name: 'research',
    state: 'blocked',
    depth: 1,
    blocked_reason: '等待命令审批',
  },
  {
    conversation_id: 'grand-2',
    role: 'LeafRunner',
    type_name: 'self',
    state: 'working',
    depth: 2,
    parent_conversation_id: 'parent-1',
    latest_activity: '执行测试',
  },
]

describe('AntiSubagentStrip bubble-header capsule dropdown', () => {
  let host: HTMLDivElement | null = null
  let root: Root | null = null

  afterEach(() => {
    if (root) {
      act(() => root!.unmount())
      root = null
    }
    host?.remove()
    host = null
  })

  it('starts collapsed as a compact pill, opens a fixed-width dropdown on click, and closes on Escape or outside click', () => {
    const onGuide = vi.fn()
    host = document.createElement('div')
    document.body.append(host)
    root = createRoot(host)

    act(() => {
      root!.render(
        <AntiSubagentStrip
          backgroundWatching={false}
          hasActiveRun
          subagentState="blocked"
          subagentCount={2}
          items={itemsFixture}
          onGuideBlocked={onGuide}
        />,
      )
    })

    // Collapsed by default even when blocked so the floating dropdown does not cover reply text
    const pill = host.querySelector<HTMLButtonElement>('[data-anti-subagent-pill]')!
    expect(pill).not.toBeNull()
    expect(pill.getAttribute('aria-expanded')).toBe('false')
    expect(pill.textContent).toContain('子代理 2')
    expect(pill.textContent).toContain('阻塞')
    expect(pill.querySelector('[data-anti-grandchild-summary]')?.textContent).toContain('含 1 个孙代理')
    expect(host.querySelector('[data-anti-subagent-popover]')).toBeNull()

    // Clicking pill opens bounded dropdown popover with hierarchical items
    act(() => { pill.click() })
    expect(pill.getAttribute('aria-expanded')).toBe('true')
    const popover = host.querySelector('[data-anti-subagent-popover]')!
    expect(popover).not.toBeNull()
    expect(popover.className).toContain('w-[360px]')
    expect(popover.textContent).toContain('Researcher')
    expect(popover.textContent).toContain('等待命令审批')
    expect(popover.querySelector('[data-anti-grandchild-badge]')?.textContent).toContain('孙代理')
    expect(popover.querySelector('[data-subagent-depth="2"] [data-anti-subagent-activity]')?.textContent).toContain('执行测试')

    // Pressing Escape closes dropdown
    act(() => {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    })
    expect(host.querySelector('[data-anti-subagent-popover]')).toBeNull()

    // Reopen and click outside closes dropdown
    act(() => { pill.click() })
    expect(host.querySelector('[data-anti-subagent-popover]')).not.toBeNull()
    act(() => {
      document.body.dispatchEvent(new MouseEvent('pointerdown', { bubbles: true }))
    })
    expect(host.querySelector('[data-anti-subagent-popover]')).toBeNull()

    // Reopen and click guide button invokes callback and closes dropdown
    act(() => { pill.click() })
    const guideBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-subagent-details] button')]
      .find(b => b.textContent?.includes('引导处理'))!
    act(() => { guideBtn.click() })
    expect(onGuide).toHaveBeenCalledTimes(1)
    expect(onGuide).toHaveBeenCalledWith(itemsFixture[0])
    expect(host.querySelector('[data-anti-subagent-popover]')).toBeNull()
  })

  it('exposes a two-step background stop confirmation inside the dropdown when idle in BACKGROUND_WATCH', () => {
    const onStopBg = vi.fn()
    host = document.createElement('div')
    document.body.append(host)
    root = createRoot(host)

    act(() => {
      root!.render(
        <AntiSubagentStrip
          backgroundWatching
          hasActiveRun={false}
          subagentState="working"
          subagentCount={1}
          items={[itemsFixture[1]]}
          onStopBackground={onStopBg}
        />,
      )
    })

    const pill = host.querySelector<HTMLButtonElement>('[data-anti-subagent-pill]')!
    act(() => { pill.click() })

    const stopBtn = host.querySelector<HTMLButtonElement>('[data-anti-stop-bg-subagents]')!
    expect(stopBtn).not.toBeNull()
    act(() => { stopBtn.click() })
    expect(onStopBg).not.toHaveBeenCalled()
    expect(host.querySelector('[data-anti-stop-bg-confirm]')).not.toBeNull()

    const confirmBtn = host.querySelector<HTMLButtonElement>('[data-anti-stop-bg-confirm-btn]')!
    act(() => { confirmBtn.click() })
    expect(onStopBg).toHaveBeenCalledTimes(1)
    expect(host.querySelector('[data-anti-subagent-popover]')).toBeNull()
  })

  it('surfaces live subagent_blocked heartbeat directly on the compact capsule and inside its dropdown even before session poll populates items', () => {
    host = document.createElement('div')
    document.body.append(host)
    root = createRoot(host)

    const detail = '子智能体（DeepTester）疑似等待审批或输入（已静默 1分20秒），请检查或中止重试'
    act(() => {
      root!.render(
        <AntiSubagentStrip
          backgroundWatching={false}
          hasActiveRun
          subagentState="none"
          subagentCount={0}
          items={[]}
          liveWait={{ kind: 'subagent_blocked', title: '子智能体疑似阻塞', detail }}
        />,
      )
    })

    const strip = host.querySelector('[data-anti-subagent-strip="blocked"]')
    expect(strip).not.toBeNull()
    const pill = host.querySelector<HTMLButtonElement>('[data-anti-subagent-pill]')!
    expect(pill.textContent).toContain('阻塞')
    expect(pill.querySelector('[data-anti-subagent-silent-badge]')?.textContent).toContain('已静默 1分20秒')
    expect(pill.title).toContain(detail)

    act(() => { pill.click() })
    const notice = host.querySelector('[data-anti-subagent-live-notice="subagent_blocked"]')
    expect(notice).not.toBeNull()
    expect(notice?.textContent).toContain(detail)
  })

  it('never displays 已静默 on working capsule, prefers positive activity status, hides duplicate live notice, and shows per-item recency', () => {
    host = document.createElement('div')
    document.body.append(host)
    root = createRoot(host)
    const nowSec = Math.floor(Date.now() / 1000)

    act(() => {
      root!.render(
        <AntiSubagentStrip
          backgroundWatching={false}
          hasActiveRun
          subagentState="working"
          subagentCount={2}
          items={[
            {
              conversation_id: 'sub-a',
              role: 'Code Auditor',
              type_name: 'research',
              state: 'working',
              depth: 1,
              latest_activity: '执行命令',
              last_activity_at: nowSec - 8,
            },
            {
              conversation_id: 'sub-b',
              role: 'Index Helper',
              type_name: 'research',
              state: 'standby',
              depth: 1,
              latest_activity: '已汇报待命',
              last_activity_at: nowSec - 120,
            },
          ]}
          liveWait={{
            kind: 'subagent',
            title: '子智能体运行中',
            detail: '子智能体运行中（1 个：Code Auditor，已静默 31s）',
          }}
        />,
      )
    })

    const strip = host.querySelector('[data-anti-subagent-strip="working"]')
    expect(strip).not.toBeNull()
    const pill = host.querySelector<HTMLButtonElement>('[data-anti-subagent-pill]')!
    expect(pill.textContent).not.toContain('已静默')
    expect(pill.querySelector('[data-anti-subagent-silent-badge]')).toBeNull()
    expect(pill.querySelector('[data-anti-subagent-status-badge="active"]')?.textContent).toContain('执行命令')

    act(() => { pill.click() })
    // Popover hides contradictory liveWait notice when concrete items are populated and shows per-item recency instead.
    expect(host.querySelector('[data-anti-subagent-live-notice]')).toBeNull()
    const recencies = [...host.querySelectorAll('[data-anti-subagent-recency]')].map(n => n.textContent)
    expect(recencies).toEqual(['刚刚活跃'])
  })

  it('surfaces calm 无新进展 status on working capsule only after all working items stay quiet past 180s', () => {
    host = document.createElement('div')
    document.body.append(host)
    root = createRoot(host)
    const nowSec = Math.floor(Date.now() / 1000)

    act(() => {
      root!.render(
        <AntiSubagentStrip
          backgroundWatching={false}
          hasActiveRun
          subagentState="working"
          subagentCount={1}
          items={[
            {
              conversation_id: 'sub-quiet',
              role: 'DeepChallenger',
              type_name: 'self',
              state: 'working',
              depth: 1,
              latest_activity: '思考与整理中',
              last_activity_at: nowSec - 245,
            },
          ]}
          liveWait={{
            kind: 'subagent',
            title: '子智能体运行中',
            detail: '子智能体运行中（1 个：DeepChallenger，已 4 分钟无新进展）',
          }}
        />,
      )
    })

    const strip = host.querySelector('[data-anti-subagent-strip="working"]')
    expect(strip).not.toBeNull()
    const pill = host.querySelector<HTMLButtonElement>('[data-anti-subagent-pill]')!
    expect(pill.textContent).not.toContain('已静默')
    expect(pill.querySelector('[data-anti-subagent-status-badge="quiet"]')?.textContent).toContain('无新进展 4m')

    act(() => { pill.click() })
    expect(host.querySelector('[data-anti-subagent-recency]')?.textContent).toContain('4 分钟无新写入')
  })
})
