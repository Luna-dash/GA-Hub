// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { beforeEach, expect, it, vi } from 'vitest'
import { resetPageState } from '@/utils/pageState'
import { useToastStore } from '@/stores/toastStore'
import { useDraftStore } from '@/stores/draftStore'
import { SOFT_STOP_ESCALATION_MS, type Run, type Session } from '@/utils/agyChatModel'

const turnProfilerCommits = new Map<string, number>()

vi.mock('@/components/agy/AgyTurnCard', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/agy/AgyTurnCard')>()
  const React = await import('react')
  const ActualCard = actual.AgyTurnCard
  const ProfiledAgyTurnCard = React.memo(function ProfiledAgyTurnCard(
    props: React.ComponentProps<typeof ActualCard>,
  ) {
    return React.createElement(
      React.Profiler,
      {
        id: props.run.id,
        onRender: (id: string) => {
          turnProfilerCommits.set(id, (turnProfilerCommits.get(id) ?? 0) + 1)
        },
      },
      React.createElement(ActualCard, props),
    )
  })
  return {
    ...actual,
    AgyTurnCard: ProfiledAgyTurnCard,
  }
})

vi.mock('@/runtime/runtimeConfig', () => ({
  resolveApiUrl: (path: string) => path,
  getRuntimeConfig: () => ({ apiOrigin: '' }),
}))

import { AgyConversation } from './AgyConversation'

beforeEach(() => {
  localStorage.clear()
  resetPageState()
  useToastStore.setState({ items: [] })
  useDraftStore.setState({ texts: {}, attachments: {} })
  turnProfilerCommits.clear()
})

it('keeps completed historical AgyTurnCard render count at 0 during typing, 30s idle ticks, popover edits, streaming, and stop escalation', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-12-17T10:00:00.000Z'))

  const session: Session = {
    id: 's-render-guard',
    engine: 'anti',
    title: 'Render Isolation Session',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    updated_at: '2026-12-17T09:55:00.000Z',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    context_used: 120_000,
    context_size: 512_000,
    grants: [],
  }

  const completedRuns: Run[] = [
    {
      id: 'run-hist-1',
      operation: 'op-hist-1',
      prompt: '历史轮次 1',
      status: 'success',
      answer: '历史回答 1',
      model: 'gemini-4-hydrogen-high',
      effective_model: 'gemini-4-hydrogen-high',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      started_at: '2026-12-17T09:50:00.000Z',
      finished_at: '2026-12-17T09:50:10.000Z',
    },
    {
      id: 'run-hist-2',
      operation: 'op-hist-2',
      prompt: '历史轮次 2',
      status: 'success',
      answer: '历史回答 2',
      model: 'gemini-4-hydrogen-high',
      effective_model: 'gemini-4-hydrogen-high',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      started_at: '2026-12-17T09:52:00.000Z',
      finished_at: '2026-12-17T09:52:12.000Z',
    },
  ]

  for (let i = 3; i <= 32; i++) {
    completedRuns.push({ ...completedRuns[1], id: `run-hist-${i}`, operation: `op-hist-${i}`, prompt: `历史轮次 ${i}` })
  }
  const stream = new EventTarget()
  vi.stubGlobal('EventSource', class {
    addEventListener = stream.addEventListener.bind(stream)
    close = vi.fn()
  })

  const activeRun: Run = {
    id: 'run-active-3',
    operation: 'op-active-3',
    prompt: '当前流式任务',
    status: 'running',
    answer: '',
    model: 'gemini-4-hydrogen-high',
    effective_model: 'gemini-4-hydrogen-high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    started_at: '2026-12-17T09:59:50.000Z',
  }

  const allRuns = [...completedRuns, activeRun]
  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })

  vi.stubGlobal('fetch', vi.fn(async (input: string, init?: RequestInit) => {
    const path = new URL(input, 'http://localhost').pathname
    const method = init?.method ?? 'GET'
    if (path === '/api/anti/models') {
      return reply({
        items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', is_default: true }],
      })
    }
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/acp-config') {
      return reply({
        effective_auto_compact_override: null,
        compact_idle_minutes: 30,
        compact_cold_minutes: 60,
        compact_idle_model: '',
        compact_idle_auto: false,
        compact_idle_min_tokens: '100K',
      })
    }
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === `/api/anti/sessions/${session.id}/runs/window`) {
      return reply({
        total: allRuns.length,
        start: 0,
        end: allRuns.length,
        has_more_before: false,
        has_more_after: false,
        runs: allRuns,
        outline: [],
      })
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) return reply(allRuns)
    if (path === `/api/anti/sessions/${session.id}/runs/${activeRun.id}`) return reply(activeRun)
    if (path === `/api/anti/sessions/${session.id}/runs/${activeRun.id}/cancel` && method === 'POST') {
      return reply(activeRun)
    }
    if (path.endsWith('/events')) return reply([])
    if (path === `/api/anti/sessions/${session.id}/queue`) return reply({ items: [], paused: false, pause_reason: null })
    if (path === '/api/anti/permission-allowlist') return reply({ rules: [] })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await vi.advanceTimersByTimeAsync(25) })

  try {
    await act(async () => {
      root.render(
        <QueryClientProvider client={cache}>
          <AgyConversation
            session={session}
            headerActions={null}
            profileId="default"
            supportsSteering={true}
            onOpenProfiles={() => {}}
            onOpenOrchestratorSettings={() => {}}
          />
        </QueryClientProvider>,
      )
    })

    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelectorAll('[data-anti-turn]')).toHaveLength(6)
    })
    await flush()

    // Record baseline React Profiler commit counts for completed historical turns once hydration settles.
    const baseline = completedRuns.map(run => turnProfilerCommits.get(run.id))
    expect(baseline.filter(Boolean).length).toBeGreaterThanOrEqual(5)
    const expectStableHistory = () => {
      expect(completedRuns.map(run => turnProfilerCommits.get(run.id))).toEqual(baseline)
    }

    // 1. Typing in composer textarea must not re-render completed historical turns.
    const textarea = host.querySelector<HTMLTextAreaElement>('textarea')!
    expect(textarea).not.toBeNull()
    await act(async () => {
      useDraftStore.getState().setText(`antiChat:${session.id}`, '输入一段排队草稿内容')
    })
    await flush()
    expectStableHistory()

    // 2. Advancing 65s triggers two 30s idleNowMs interval ticks inside AgyComposerAccessory only.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(65_000)
    })
    expectStableHistory()

    // 3. Opening context popover and compact settings inside AgyComposerAccessory must not re-render historical turns.
    const ctxBtn = host.querySelector<HTMLButtonElement>('[data-anti-context-bar]')!
    expect(ctxBtn).not.toBeNull()
    await act(async () => { ctxBtn.click() })
    await flush()
    const settingsBtn = host.querySelector<HTMLButtonElement>('[data-anti-compact-settings-btn]')!
    expect(settingsBtn).not.toBeNull()
    await act(async () => { settingsBtn.click() })
    await flush()
    expectStableHistory()

    const activeBefore = turnProfilerCommits.get(activeRun.id) ?? 0
    for (const seq of [1, 2, 3]) {
      await act(async () => {
        stream.dispatchEvent(new MessageEvent('message.delta', { data: JSON.stringify({
          seq, type: 'message.delta', text: `流式增量${seq}`, step: { index: 0, kind: 'agent_response', state: 'ACTIVE' },
        }) }))
        await vi.advanceTimersByTimeAsync(150)
      })
      expectStableHistory()
    }
    expect(turnProfilerCommits.get(activeRun.id) ?? 0).toBeGreaterThan(activeBefore)
    expect(host.textContent).toContain('流式增量3')

    // 4. Clicking Stop + escalating through SOFT_STOP_ESCALATION_MS must not re-render completed historical turns.
    const stopBtn = host.querySelector<HTMLButtonElement>('button[aria-label*="停止"]')
    expect(stopBtn).not.toBeNull()
    await act(async () => { stopBtn!.click() })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SOFT_STOP_ESCALATION_MS + 500)
    })
    expect(host.textContent).toContain('强制终止')
    expectStableHistory()
  } finally {
    vi.useRealTimers()
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})
