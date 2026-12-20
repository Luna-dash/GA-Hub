// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  handlers: new Map<string, (e: any) => void>(),
  stateHandlers: new Set<(s: string) => void>(),
  controlHandlers: new Set<(c: any) => void>(),
  chatSessions: vi.fn(),
  chatRuntimes: vi.fn(),
  antiSessions: vi.fn(),
}))

vi.mock('@/runtime/hubEventClient', () => ({
  hubEventClient: {
    subscribe: (topic: string, fn: (e: any) => void) => {
      mocks.handlers.set(topic, fn)
      return () => mocks.handlers.delete(topic)
    },
    subscribeState: (fn: (s: string) => void) => {
      mocks.stateHandlers.add(fn)
      return () => mocks.stateHandlers.delete(fn)
    },
    subscribeControl: (fn: (c: any) => void) => {
      mocks.controlHandlers.add(fn)
      return () => mocks.controlHandlers.delete(fn)
    },
  },
}))

vi.mock('@/api/client', () => ({
  api: {
    sessions: mocks.chatSessions,
    sessionRuntimes: mocks.chatRuntimes,
  },
  antiApi: {
    sessions: mocks.antiSessions,
  },
}))

import { useSessionUnreadEffects } from './useSessionUnreadEffects'
import { hasUnreadSessions, markSessionRead } from '@/stores/sessionUnreadStore'
import { queryKeys } from '@/queries/queryKeys'

;(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true

function Probe() {
  useSessionUnreadEffects()
  return null
}

describe('useSessionUnreadEffects', () => {
  let host: HTMLDivElement
  let root: Root
  let qc: QueryClient

  beforeEach(() => {
    localStorage.clear()
    mocks.handlers.clear()
    mocks.stateHandlers.clear()
    mocks.controlHandlers.clear()
    mocks.chatSessions.mockResolvedValue({ total: 1, items: [{ id: 'c1', title: 'Chat', updated_at: '2026-08-05T09:00:00Z' }] })
    mocks.chatRuntimes.mockResolvedValue({})
    mocks.antiSessions.mockResolvedValue([{ id: 'a1', project: 'p', title: 'Agy', workspace: 'D:/p', updated_at: '2026-08-05T09:00:00Z' }])
    qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    host = document.createElement('div')
    document.body.appendChild(host)
    root = createRoot(host)
  })

  afterEach(() => {
    act(() => root.unmount())
    qc.clear()
    host.remove()
  })

  it('tracks unread completions for Chat (excluding theme_task) and Agy, and prunes deleted sessions', async () => {
    await act(async () => {
      root.render(
        <QueryClientProvider client={qc}>
          <Probe />
        </QueryClientProvider>,
      )
    })

    // Theme task completion on session:runtime must NOT mark chat unread.
    mocks.chatSessions.mockResolvedValueOnce({
      total: 2,
      items: [
        { id: 'c1', title: 'Chat', updated_at: '2026-08-05T09:00:00Z' },
        { id: 't1', title: 'Theme', theme_task: { instruction: 'x' }, updated_at: '2026-08-05T09:00:00Z' },
      ],
    })
    qc.setQueryData(queryKeys.sessions, {
      total: 2,
      items: [
        { id: 'c1', title: 'Chat', updated_at: '2026-08-05T09:00:00Z' },
        { id: 't1', title: 'Theme', theme_task: { instruction: 'x' }, updated_at: '2026-08-05T09:00:00Z' },
      ],
    })

    await act(async () => {
      mocks.handlers.get('session:runtime')?.({
        topic: 'session:runtime',
        payload: { session_id: 't1', status: 'idle', run_id: null, stream_id: null, completed_run_id: 'rt1', outcome: 'completed' },
      })
    })
    expect(hasUnreadSessions('chat')).toBe(false)

    // Normal chat completion lights up chat unread and bumps updated_at.
    await act(async () => {
      mocks.handlers.get('session:runtime')?.({
        topic: 'session:runtime',
        payload: { session_id: 'c1', status: 'idle', run_id: null, stream_id: null, completed_run_id: 'rc1', outcome: 'completed' },
      })
    })
    expect(hasUnreadSessions('chat')).toBe(true)

    // Anti completion updates anti cache and lights up anti unread; cancelled clears it.
    await act(async () => {
      mocks.handlers.get('anti:runtime')?.({
        topic: 'anti:runtime',
        payload: {
          session_id: 'a1',
          title: 'Agy',
          status: 'idle',
          run_id: null,
          completed_run_id: 'ra1',
          outcome: 'failed',
          updated_at: '2026-08-05T10:00:00Z',
        },
      })
    })
    expect(hasUnreadSessions('anti')).toBe(true)
    const antiCached = qc.getQueryData<any[]>(queryKeys.antiSessions)
    expect(antiCached?.[0].completed_run_id).toBe('ra1')
    expect(antiCached?.[0].last_outcome).toBe('failed')

    // Background watch + async wakeup updates cache and invalidates anti-runs for auto-stream attach.
    const invalidateSpy = vi.spyOn(qc, 'invalidateQueries')
    await act(async () => {
      mocks.handlers.get('anti:runtime')?.({
        topic: 'anti:runtime',
        payload: {
          session_id: 'a1',
          status: 'idle',
          run_id: null,
          completed_run_id: 'ra1',
          outcome: 'completed',
          background_watching: true,
          subagent_state: 'working',
        },
      })
    })
    expect(qc.getQueryData<any[]>(queryKeys.antiSessions)?.[0].background_watching).toBe(true)
    expect(qc.getQueryData<any[]>(queryKeys.antiSessions)?.[0].subagent_state).toBe('working')

    await act(async () => {
      mocks.handlers.get('anti:runtime')?.({
        topic: 'anti:runtime',
        payload: {
          session_id: 'a1',
          status: 'running',
          run_id: 'ra-wakeup-2',
          background_watching: false,
        },
      })
    })
    expect(qc.getQueryData<any[]>(queryKeys.antiSessions)?.[0].active_run_id).toBe('ra-wakeup-2')
    expect(qc.getQueryData<any[]>(queryKeys.antiSessions)?.[0].background_watching).toBe(false)
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['anti-runs', 'a1'] })

    // Deleting a session in the cache prunes its unread badge.
    await act(async () => {
      qc.setQueryData(queryKeys.antiSessions, [])
    })
    expect(hasUnreadSessions('anti')).toBe(false)

    act(() => markSessionRead('chat', 'c1', 'rc1'))
    expect(hasUnreadSessions('chat')).toBe(false)
  })

  it('preserves active_run_id on waiting_input, skips invalidation storm on patch events, and refreshes on terminal idle', async () => {
    await act(async () => {
      root.render(
        <QueryClientProvider client={qc}>
          <Probe />
        </QueryClientProvider>,
      )
    })

    qc.setQueryData(queryKeys.antiSessions, [
      {
        id: 'a1',
        project: 'p',
        title: 'Agy',
        workspace: 'D:/p',
        updated_at: '2026-08-05T09:00:00Z',
        active_run_id: 'r-1',
        subagent_state: 'working',
        subagent_count: 2,
        active_subagents: [{ conversation_id: 'sub-1', state: 'working' }],
      },
    ])

    const invalidateSpy = vi.spyOn(qc, 'invalidateQueries')

    await act(async () => {
      mocks.handlers.get('anti:runtime')?.({
        topic: 'anti:runtime',
        payload: {
          session_id: 'a1',
          event_kind: 'patch',
          status: 'running',
          run_id: 'r-1',
          context_used: 120000,
          context_size: 1000000,
        },
      })
    })
    expect(invalidateSpy).not.toHaveBeenCalled()
    let cached = qc.getQueryData<any[]>(queryKeys.antiSessions)?.[0]
    expect(cached?.context_used).toBe(120000)
    expect(cached?.active_run_id).toBe('r-1')

    await act(async () => {
      mocks.handlers.get('anti:runtime')?.({
        topic: 'anti:runtime',
        payload: {
          session_id: 'a1',
          event_kind: 'transition',
          status: 'waiting_input',
          run_id: 'r-1',
          prompt_type: 'approval',
        },
      })
    })
    cached = qc.getQueryData<any[]>(queryKeys.antiSessions)?.[0]
    expect(cached?.active_run_id).toBe('r-1')

    await act(async () => {
      mocks.handlers.get('anti:runtime')?.({
        topic: 'anti:runtime',
        payload: {
          session_id: 'a1',
          event_kind: 'transition',
          status: 'idle',
          run_id: null,
          completed_run_id: 'r-1',
          outcome: 'completed',
          background_watching: false,
          subagent_state: 'none',
          subagent_count: 0,
          active_subagents: [],
        },
      })
    })
    cached = qc.getQueryData<any[]>(queryKeys.antiSessions)?.[0]
    expect(cached?.active_run_id).toBeNull()
    expect(cached?.subagent_state).toBe('none')
    expect(cached?.subagent_count).toBe(0)
    expect(cached?.active_subagents).toEqual([])
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['anti-runs', 'a1'] })
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['anti-queue', 'a1'] })
  })

  it('invalidates anti-runs on run_updated without overwriting session state or recording terminal unread', async () => {
    const invalidateSpy = vi.spyOn(qc, 'invalidateQueries')
    qc.setQueryData(queryKeys.antiSessions, [
      {
        id: 'a-bf',
        title: 'Backfill Test',
        project: 'demo',
        workspace: '/demo',
        active_run_id: 'r-new',
        completed_run_id: 'r-prev',
        last_outcome: 'cancelled',
      },
    ])

    await act(async () => {
      root.render(
        <QueryClientProvider client={qc}>
          <Probe />
        </QueryClientProvider>,
      )
    })
    invalidateSpy.mockClear()

    await act(async () => {
      mocks.handlers.get('anti:runtime')?.({
        topic: 'anti:runtime',
        payload: {
          session_id: 'a-bf',
          event_kind: 'run_updated',
          status: 'idle',
          run_id: null,
        },
      })
    })

    const cached = qc.getQueryData<any[]>(queryKeys.antiSessions)?.[0]
    expect(cached?.active_run_id).toBe('r-new')
    expect(cached?.completed_run_id).toBe('r-prev')
    expect(invalidateSpy).toHaveBeenCalledTimes(1)
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['anti-runs', 'a-bf'] })
  })

  it('ignores system-* internal channels and unknown or freshly created theme tasks on session:runtime', async () => {
    await act(async () => {
      root.render(
        <QueryClientProvider client={qc}>
          <Probe />
        </QueryClientProvider>,
      )
    })

    // Background system channel completion must never set chat unread.
    await act(async () => {
      mocks.handlers.get('session:runtime')?.({
        topic: 'session:runtime',
        payload: {
          session_id: 'system-scheduled_task',
          status: 'idle',
          run_id: null,
          stream_id: null,
          completed_run_id: 'r-sys-1',
          outcome: 'completed',
        },
      })
    })
    expect(hasUnreadSessions('chat')).toBe(false)

    // Unknown/deleted session ID must not light up chat unread even if fetch returns empty.
    await act(async () => {
      mocks.handlers.get('session:runtime')?.({
        topic: 'session:runtime',
        payload: {
          session_id: 'deleted-or-unknown',
          status: 'idle',
          run_id: null,
          stream_id: null,
          completed_run_id: 'r-ghost-1',
          outcome: 'completed',
        },
      })
    })
    expect(hasUnreadSessions('chat')).toBe(false)
  })
})
