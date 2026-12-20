import { useEffect } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { antiApi, api, type AntiSession } from '@/api/client'
import type { SessionRuntime } from '@/api/types'
import { queryKeys } from '@/queries/queryKeys'
import { markSessionUsed } from '@/queries/sessions'
import { hubEventClient } from '@/runtime/hubEventClient'
import {
  markSessionActive,
  reconcileScopeSessions,
  recordSessionTerminal,
  syncRuntimeSnapshot,
} from '@/stores/sessionUnreadStore'
import { antiSessionToRuntime, sessionActivity } from '@/utils/sessionUi'

function isExactQueryKey(actual: readonly unknown[], expected: readonly unknown[]): boolean {
  if (actual === expected) return true
  if (actual.length !== expected.length) return false
  for (let i = 0; i < expected.length; i += 1) {
    if (actual[i] !== expected[i]) return false
  }
  return true
}

function sameValueOrEmptyArray(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true
  return Array.isArray(a) && Array.isArray(b) && a.length === 0 && b.length === 0
}

/** Global lifetime: keep Chat & Agy unread state synchronized across routes and reconnects. */
export function useSessionUnreadEffects() {
  const qc = useQueryClient()

  useEffect(() => {
    let alive = true

    const shouldTrackChatSession = async (sessionId: string): Promise<boolean> => {
      if (sessionId.startsWith('system-')) return false
      const cached = qc.getQueryData<Awaited<ReturnType<typeof api.sessions>>>(queryKeys.sessions)
      let found = cached?.items.find((item) => item.id === sessionId)
      if (!found) {
        try {
          const fresh = await qc.fetchQuery({
            queryKey: queryKeys.sessions,
            queryFn: api.sessions,
            staleTime: 0,
          })
          found = fresh.items.find((item) => item.id === sessionId)
        } catch {
          return false
        }
      }
      return Boolean(found && !found.theme_task && found.kind !== 'system')
    }

    const reconcileChat = async () => {
      try {
        const [sessionsResp, runtimes] = await Promise.all([
          qc.fetchQuery({ queryKey: queryKeys.sessions, queryFn: api.sessions, staleTime: 1000 }),
          qc.fetchQuery({ queryKey: queryKeys.runtimes, queryFn: api.sessionRuntimes, staleTime: 1000 }),
        ])
        if (!alive) return
        const validIds = new Set(sessionsResp.items.filter((s) => !s.theme_task).map((s) => s.id))
        syncRuntimeSnapshot('chat', runtimes, validIds)
      } catch {
        // Retry on next reconnect or event; never clear unread when offline.
      }
    }

    const reconcileAnti = async () => {
      try {
        const rows = await qc.fetchQuery({
          queryKey: queryKeys.antiSessions,
          queryFn: ({ signal }) => antiApi.sessions(signal),
          staleTime: 1000,
          gcTime: Infinity,
        })
        if (!alive) return
        const validIds = new Set<string>()
        const runtimes: Record<string, SessionRuntime> = {}
        for (const row of rows) {
          validIds.add(row.id)
          runtimes[row.id] = antiSessionToRuntime(row)
        }
        syncRuntimeSnapshot('anti', runtimes, validIds)
        void qc.invalidateQueries({ queryKey: ['anti-runs'] })
      } catch {
        // Retry on next reconnect or event; never clear unread when offline.
      }
    }

    const reconcileAll = () => {
      void reconcileChat()
      void reconcileAnti()
    }

    const offCache = qc.getQueryCache().subscribe((event) => {
      if (event.type !== 'updated' || event.action.type !== 'success' || !alive) return
      const key = event.query.queryKey
      if (isExactQueryKey(key, queryKeys.sessions)) {
        const data = event.query.state.data as Awaited<ReturnType<typeof api.sessions>> | undefined
        if (Array.isArray(data?.items)) {
          reconcileScopeSessions('chat', new Set(data.items.filter((s) => !s.theme_task).map((s) => s.id)))
        }
      } else if (isExactQueryKey(key, queryKeys.antiSessions)) {
        const data = event.query.state.data as AntiSession[] | undefined
        if (Array.isArray(data)) {
          reconcileScopeSessions('anti', new Set(data.map((s) => s.id)))
        }
      }
    })

    const offChatRuntime = hubEventClient.subscribe('session:runtime', (event) => {
      if (event.topic !== 'session:runtime') return
      const state = event.payload as Partial<SessionRuntime> | undefined
      const sid = state?.session_id
      if (typeof sid !== 'string' || !sid) return

      qc.setQueryData<Record<string, SessionRuntime>>(queryKeys.runtimes, (current) => ({
        ...(current ?? {}),
        [sid]: {
          ...(current?.[sid] ?? {}),
          ...state,
        } as SessionRuntime,
      }))

      if (state.status === 'idle' && state.completed_run_id && !sid.startsWith('system-')) {
        markSessionUsed(qc, sid)
        void qc.invalidateQueries({ queryKey: queryKeys.sessions, exact: true })
      }

      void (async () => {
        if (!(await shouldTrackChatSession(sid)) || !alive) return
        const full = state as SessionRuntime
        if (sessionActivity(full) === 'active') {
          markSessionActive('chat', sid)
        } else if (full.completed_run_id) {
          recordSessionTerminal(
            'chat',
            sid,
            full.completed_run_id,
            full.outcome ?? (full.error ? 'failed' : 'completed'),
          )
        } else if (full.status === 'error') {
          recordSessionTerminal('chat', sid, full.run_id ?? 'error', 'failed')
        }
      })()
    })

    const offAntiRuntime = hubEventClient.subscribe('anti:runtime', (event) => {
      if (event.topic !== 'anti:runtime') return
      const payload = event.payload
      if (!payload || typeof payload.session_id !== 'string' || !payload.session_id) return
      const sid = payload.session_id
      if (payload.event_kind === 'run_updated') {
        void qc.invalidateQueries({ queryKey: ['anti-runs', sid] })
        return
      }
      const isPatch = payload.event_kind === 'patch'

      let matched = false
      let prevActiveRunId: string | null = null
      qc.setQueryData<AntiSession[]>(queryKeys.antiSessions, (current) => {
        if (!Array.isArray(current)) return current
        let changed = false
        const nextList = current.map((row) => {
          if (row.id !== sid) return row
          matched = true
          prevActiveRunId = row.active_run_id ?? null
          const nextActiveRunId =
            payload.status === 'running' || payload.status === 'waiting_input'
              ? (payload.run_id ?? row.active_run_id ?? null)
              : null
          const isTerminalIdle = payload.status === 'idle' && !isPatch
          const patch: Partial<AntiSession> = {
            ...(payload.title ? { title: payload.title } : {}),
            ...(payload.updated_at ? { updated_at: payload.updated_at } : {}),
            ...(typeof payload.acp_connected === 'boolean'
              ? { acp_connected: payload.acp_connected }
              : {}),
            ...(typeof payload.background_watching === 'boolean'
              ? { background_watching: payload.background_watching }
              : {}),
            ...(payload.subagent_state !== undefined && payload.subagent_state !== null
              ? { subagent_state: payload.subagent_state }
              : isTerminalIdle && payload.background_watching === false
                ? { subagent_state: 'none' as const }
                : {}),
            ...(typeof payload.subagent_count === 'number'
              ? { subagent_count: payload.subagent_count }
              : isTerminalIdle && payload.background_watching === false
                ? { subagent_count: 0 }
                : {}),
            ...(Array.isArray(payload.active_subagents)
              ? { active_subagents: payload.active_subagents }
              : isTerminalIdle && payload.background_watching === false
                ? { active_subagents: [] }
                : {}),
            ...(Array.isArray(payload.pending_approvals)
              ? { pending_approvals: payload.pending_approvals }
              : {}),
            ...(Array.isArray(payload.task_steps)
              ? { task_steps: payload.task_steps }
              : {}),
            ...(payload.task_focus !== undefined
              ? { task_focus: payload.task_focus }
              : {}),
            ...(payload.context_used !== undefined
              ? { context_used: payload.context_used }
              : {}),
            ...(payload.context_size !== undefined
              ? { context_size: payload.context_size }
              : {}),
            ...(payload.mode === 'plan' || payload.mode === 'accept-edits'
              ? { mode: payload.mode }
              : {}),
            ...(payload.permission_mode === 'approval-required'
              || payload.permission_mode === 'auto-accept-edits'
              || payload.permission_mode === 'full-access'
              ? { permission_mode: payload.permission_mode }
              : {}),
            ...(Array.isArray(payload.artifacts)
              ? { artifacts: payload.artifacts }
              : {}),
            ...(typeof payload.queued_count === 'number'
              ? { queued_count: payload.queued_count }
              : {}),
            active_run_id: nextActiveRunId,
            completed_run_id: payload.status === 'idle'
              ? (payload.completed_run_id ?? row.completed_run_id ?? null)
              : (payload.status === 'waiting_input' ? (row.completed_run_id ?? null) : null),
            last_outcome: payload.status === 'idle'
              ? (payload.outcome ?? row.last_outcome ?? null)
              : (payload.status === 'waiting_input' ? (row.last_outcome ?? null) : null),
            last_error: payload.status === 'idle'
              ? (payload.error ?? row.last_error ?? null)
              : (payload.status === 'waiting_input' ? (row.last_error ?? null) : null),
          }
          let rowChanged = false
          for (const key of Object.keys(patch) as (keyof AntiSession)[]) {
            if (!sameValueOrEmptyArray(row[key], patch[key])) {
              rowChanged = true
              break
            }
          }
          if (!rowChanged) return row
          changed = true
          return { ...row, ...patch }
        })
        return changed ? nextList : current
      })
      if (!matched) {
        void qc.invalidateQueries({ queryKey: queryKeys.antiSessions, exact: true })
      }

      if (payload.status === 'running' || payload.status === 'waiting_input') {
        markSessionActive('anti', sid)
        // Only invalidate run/queue lists on state transition (e.g. new run started), never on
        // high-frequency streaming patches (steps/context/title/mode/approval queue updates).
        const runStarted = !isPatch && payload.status === 'running' && payload.run_id !== prevActiveRunId
        if (runStarted) {
          void qc.invalidateQueries({ queryKey: ['anti-runs', sid] })
          void qc.invalidateQueries({ queryKey: ['anti-queue', sid] })
        }
      } else if (payload.status === 'idle' && !isPatch) {
        if (payload.completed_run_id) {
          recordSessionTerminal(
            'anti',
            sid,
            payload.completed_run_id,
            payload.outcome ?? (payload.error ? 'failed' : 'completed'),
          )
        }
        // Targeted refresh on terminal/disconnect/reset transitions so new artifacts, grants,
        // queue pause reasons, and run summaries appear immediately without waiting for 5s poll.
        void qc.invalidateQueries({ queryKey: ['anti-runs', sid] })
        void qc.invalidateQueries({ queryKey: ['anti-queue', sid] })
        void qc.invalidateQueries({ queryKey: queryKeys.antiSessions, exact: true })
      }
    })

    reconcileAll()
    const offState = hubEventClient.subscribeState((state) => {
      if (state === 'open') reconcileAll()
    })
    const offControl = hubEventClient.subscribeControl((control) => {
      if (control.type === 'resync_required') reconcileAll()
    })

    return () => {
      alive = false
      offCache()
      offChatRuntime()
      offAntiRuntime()
      offState()
      offControl()
    }
  }, [qc])
}
