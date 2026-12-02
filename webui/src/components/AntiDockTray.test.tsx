// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AntiDockTray } from './AntiDockTray'
import type { AntiApprovalPrompt, AntiQueuedPromptItem, AntiSubagentItem, AntiTaskStep } from '@/api/client'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const approvalFixture: AntiApprovalPrompt = {
  id: 'apr-1',
  prompt_type: 'approval',
  tool_kind: 'execute',
  title: 'Run shell command',
  details: 'npm test',
  command: 'npm test -- --run',
  allow_always: true,
}

const queueFixture: AntiQueuedPromptItem[] = [
  {
    id: 'q-1',
    session_id: 's-tray',
    position: 0,
    prompt: '排队后续任务',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    created_at: '2026-12-01T10:00:00Z',
  },
]

const checklistFixture: AntiTaskStep[] = [
  { title: '分析架构', status: 'done' },
  { title: '实现可最小化小组件', status: 'in_progress' },
  { title: '回归验证', status: 'pending' },
]

const subagentFixture: AntiSubagentItem[] = [
  {
    conversation_id: 'sub-1',
    role: 'Researcher',
    type_name: 'research',
    state: 'working',
    depth: 1,
    latest_activity: '检索代码',
  },
]

describe('AntiDockTray collapsible widget architecture', () => {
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

  it('keeps at most one widget expanded at a time and collapses all others into a single compact chip bar', () => {
    host = document.createElement('div')
    document.body.append(host)
    root = createRoot(host)

    const noop = vi.fn()
    act(() => {
      root!.render(
        <AntiDockTray
          sessionId="s-tray"
          hasActiveRun
          approval={approvalFixture}
          approvalQueueCount={1}
          approvalQueueIndex={0}
          onSelectApprovalIndex={noop}
          approvalPending={false}
          approvalCollapsed={false}
          onToggleApprovalCollapsed={noop}
          onDecideApproval={noop}
          queueItems={queueFixture}
          queuePaused={false}
          queuePauseReason={null}
          canNativeSteer
          queueSubagentWaiting={{ state: 'working', count: 1 }}
          queueBusy={false}
          steerPending={false}
          dispatchPending={false}
          pendingEditItem={null}
          onClearQueue={noop}
          onMoveQueueItem={noop}
          onSteerQueueItem={noop}
          onDispatchQueueItem={noop}
          onEditQueueItem={noop}
          onRemoveQueueItem={noop}
          onConfirmEditStashDraft={noop}
          onConfirmEditOverwriteDraft={noop}
          onCancelPendingEdit={noop}
          checklistSteps={checklistFixture}
          checklistFocus="重构托盘"
          backgroundWatching={false}
          subagentState="working"
          subagentCount={1}
          subagentItems={subagentFixture}
        />,
      )
    })

    // Highest priority (approval) is expanded; command is rendered inside approval body.
    expect(host.querySelector('[data-anti-approval-dock]')).not.toBeNull()
    expect(host.querySelector('[data-anti-approval-command]')?.textContent).toContain('npm test -- --run')
    // All other 3 widgets are minimized into the compact chip strip instead of stacking vertically; artifacts live per reply bubble now.
    expect(host.querySelector('[data-anti-queued-dock]')).toBeNull()
    expect(host.querySelector('[data-anti-checklist-body]')).toBeNull()
    expect(host.querySelector('[data-anti-subagent-details]')).toBeNull()
    const chipBar = host.querySelector('[data-anti-dock-tray-chips]')!
    expect(chipBar).not.toBeNull()
    expect(chipBar.querySelector('[data-anti-dock-chip="queue"]')?.textContent).toContain('队列 1')
    expect(chipBar.querySelector('[data-anti-dock-chip="checklist"]')?.textContent).toContain('1/3')
    expect(chipBar.querySelector('[data-anti-dock-chip="subagents"]')?.textContent).toContain('子代理 1')
    expect(chipBar.querySelector('[data-anti-dock-chip="artifacts"]')).toBeNull()
    expect(host.querySelector('[data-anti-artifact-bar]')).toBeNull()

    // Minimizing approval collapses everything down to the single compact chip row.
    const minApprovalBtn = host.querySelector<HTMLButtonElement>('[data-anti-dock-minimize="approval"]')!
    act(() => { minApprovalBtn.click() })
    expect(host.querySelector('[data-anti-approval-dock]')).toBeNull()
    const approvalChip = host.querySelector<HTMLButtonElement>('[data-anti-dock-chip="approval"]')!
    expect(approvalChip).not.toBeNull()
    expect(approvalChip.textContent).toContain('待审批')

    // Clicking checklist chip expands checklist while keeping approval minimized as a pulsing chip.
    const checklistChip = host.querySelector<HTMLButtonElement>('[data-anti-dock-chip="checklist"]')!
    act(() => { checklistChip.click() })
    expect(host.querySelector('[data-anti-checklist-body]')).not.toBeNull()
    expect(host.querySelector('[data-anti-dock-chip="approval"]')).not.toBeNull()

    // Clicking approval chip brings approval back and automatically minimizes checklist.
    act(() => { host!.querySelector<HTMLButtonElement>('[data-anti-dock-chip="approval"]')!.click() })
    expect(host.querySelector('[data-anti-approval-dock]')).not.toBeNull()
    expect(host.querySelector('[data-anti-checklist-body]')).toBeNull()
  })

  it('exposes a two-step background subagent stop control when idle in BACKGROUND_WATCH', () => {
    const onStopBg = vi.fn()
    host = document.createElement('div')
    document.body.appendChild(host)
    root = createRoot(host)

    act(() => {
      root!.render(
        <AntiDockTray
          sessionId="s2"
          hasActiveRun={false}
          approval={approvalFixture}
          approvalQueueCount={1}
          approvalQueueIndex={0}
          onSelectApprovalIndex={vi.fn()}
          approvalPending={false}
          approvalCollapsed={false}
          onToggleApprovalCollapsed={vi.fn()}
          onDecideApproval={vi.fn()}
          queueItems={[]}
          queuePaused={false}
          queuePauseReason={null}
          canNativeSteer={false}
          queueSubagentWaiting={null}
          queueBusy={false}
          steerPending={false}
          dispatchPending={false}
          pendingEditItem={null}
          onClearQueue={vi.fn()}
          onMoveQueueItem={vi.fn()}
          onSteerQueueItem={vi.fn()}
          onDispatchQueueItem={vi.fn()}
          onEditQueueItem={vi.fn()}
          onRemoveQueueItem={vi.fn()}
          onConfirmEditStashDraft={vi.fn()}
          onConfirmEditOverwriteDraft={vi.fn()}
          onCancelPendingEdit={vi.fn()}
          checklistSteps={[]}
          checklistFocus={null}
          backgroundWatching
          subagentState="blocked"
          subagentCount={1}
          subagentItems={subagentFixture}
          onStopBackgroundSubagents={onStopBg}
        />,
      )
    })

    // While approval is expanded, minimized subagents chip shows a quick-stop button
    const chipStop = host.querySelector<HTMLButtonElement>('[data-anti-dock-chip-stop-subagents]')!
    expect(chipStop).not.toBeNull()

    // Clicking quick-stop expands the subagent strip with inline confirmation ready (not immediate nuke)
    act(() => { chipStop.click() })
    expect(onStopBg).not.toHaveBeenCalled()
    expect(host.querySelector('[data-anti-stop-bg-confirm]')).not.toBeNull()

    // Confirming invokes onStopBackgroundSubagents
    const confirmBtn = host.querySelector<HTMLButtonElement>('[data-anti-stop-bg-confirm-btn]')!
    act(() => { confirmBtn.click() })
    expect(onStopBg).toHaveBeenCalledTimes(1)
  })
})
