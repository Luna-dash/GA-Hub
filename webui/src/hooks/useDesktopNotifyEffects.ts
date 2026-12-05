// Runtime subscriber; completions & approvals are independent of the mounted chat page.
import { useEffect } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { antiApi, api, type AntiSession } from '@/api/client'
import { queryKeys } from '@/queries/queryKeys'
import type { SessionRuntime } from '@/api/types'
import { openAntiSession, openSessionChat } from '@/utils/sessionUi'
import { useGuardedNavigate } from '@/hooks/useGuardedNavigate'
import { hubEventClient } from '@/runtime/hubEventClient'
import {
  extractPendingAskUserPayload,
  parseAssistantTranscript,
  stripAssistantTranscriptTags,
} from '@/utils/assistantTranscript'
import { dismissNotification, notify } from '@/utils/notify'
import {
  cleanNotificationTitle,
  extractErrorPreview,
  extractPlainTextPreview,
} from '@/utils/notifyPreview'
import { markSessionRead } from '@/stores/sessionUnreadStore'

function capSet(set: Set<string>, limit = 500) {
  while (set.size > limit) {
    const oldest = set.values().next().value
    if (oldest === undefined) break
    set.delete(oldest)
  }
}

export function useDesktopNotifyEffects() {
  const navigate = useGuardedNavigate()
  const qc = useQueryClient()
  useEffect(() => {
    let alive = true
    const seen = new Set<string>()
    const seenApprovals = new Set<string>()
    const activeApprovalTags = new Map<string, Map<string, string>>()
    const aborted = new Set<string>()

    const onOpen = (id: string, runId?: string) => () => {
      markSessionRead('chat', id, runId)
      openSessionChat(navigate, id)
    }

    const resolveAntiTitle = async (sessionId: string, inlineTitle?: string | null): Promise<string | undefined> => {
      if (inlineTitle && inlineTitle.trim()) return inlineTitle
      const cachedAnti = qc.getQueryData<AntiSession[]>(queryKeys.antiSessions)
      let session = Array.isArray(cachedAnti) ? cachedAnti.find((s) => s.id === sessionId) : undefined
      if (session?.title) return session.title
      if (typeof antiApi?.sessions === 'function') {
        try {
          session = (await antiApi.sessions()).find((s) => s.id === sessionId) ?? session
          return session?.title
        } catch {
          return undefined
        }
      }
      return undefined
    }

    const clearSessionApprovalNotifications = (sessionId: string, keepIds?: Set<string>) => {
      const tracked = activeApprovalTags.get(sessionId)
      if (!tracked || tracked.size === 0) return
      for (const [approvalId, tag] of [...tracked.entries()]) {
        if (keepIds && keepIds.has(approvalId)) continue
        tracked.delete(approvalId)
        void dismissNotification(tag)
      }
      if (tracked.size === 0) activeApprovalTags.delete(sessionId)
    }

    const unsubscribeRuntime = hubEventClient.subscribe('session:runtime', (event) => {
      if (event.topic !== 'session:runtime') return
      const state = event.payload as unknown as SessionRuntime
      // completed_run_id is emitted only for settled runs, not a tab/WS switch.
      const run = state.completed_run_id
      if (state.status === 'aborting' && state.run_id) {
        aborted.add(state.run_id)
        capSet(aborted)
      }
      if (!state.session_id || !run || state.status !== 'idle') return
      const wasAborted = aborted.delete(run)
      if (state.outcome === 'cancelled' || wasAborted) return
      const key = `${state.session_id}:${run}`
      if (seen.has(key)) return
      seen.add(key)
      capSet(seen)
      void (async () => {
        let session = qc.getQueryData<Awaited<ReturnType<typeof api.sessions>>>(queryKeys.sessions)?.items.find(s => s.id === state.session_id)
        if (!session?.title) {
          try { session = (await api.sessions()).items.find(s => s.id === state.session_id) ?? session } catch { /* fallback title */ }
        }
        const title = cleanNotificationTitle(session?.title, '未命名会话')
        const themeTask = !!session?.theme_task
        const failed = state.outcome === 'failed' || !!state.error
        let needsInput = false
        let classified = false
        let preview: string | undefined
        if (failed) {
          preview = extractErrorPreview(state.error)
        } else {
          try {
            const snapshot = await api.getSessionMessages(state.session_id, { limit: 2 })
            const last = snapshot.items.at(-1)
            const matchesRun = last?.role === 'assistant'
              && (!last.run_id || last.run_id === run)
              && last.outcome !== 'cancelled'
              && last.outcome !== 'failed'
            classified = matchesRun
            if (matchesRun && typeof last?.content === 'string') {
              // A newer run may already be visible by the time this fetch returns.
              // Never use its question to classify a previous completion.
              const askUser = extractPendingAskUserPayload(last.content)
              if (askUser) {
                needsInput = true
                preview = extractPlainTextPreview(askUser.question, 80)
              } else {
                const parsed = parseAssistantTranscript(last.content)
                preview = extractPlainTextPreview(
                  parsed.finalBody || stripAssistantTranscriptTags(last.content),
                  76,
                )
              }
            }
          } catch { /* still notify completion without preview */ }
        }
        if (!alive) return
        const eyebrow = failed
          ? 'Gyra · GA 处理失败'
          : needsInput
            ? 'Gyra · GA 等待回复'
            : classified
              ? 'Gyra · GA 已完成'
              : 'Gyra · GA 有更新'
        await notify(title, {
          eyebrow,
          status: failed ? 'danger' : needsInput ? 'warning' : 'success',
          body: preview,
          // Theme tasks open their conclusion; questions & failures still go to the chat.
          confirmText: failed ? '查看原因' : needsInput ? '前往回复' : themeTask ? '查看结论' : '查看会话',
          tag: key,
          onOpen: themeTask && !needsInput && !failed
            ? () => navigate(`/theme-tasks?open=${encodeURIComponent(state.session_id)}`)
            : onOpen(state.session_id, run),
        })
      })().catch(() => undefined)
    })

    const unsubscribeAnti = hubEventClient.subscribe('anti:runtime', (event) => {
      if (event.topic !== 'anti:runtime') return
      const state = event.payload
      if (!state?.session_id) return

      // 1) Pending approval / interactive question updates.
      if (Array.isArray(state.pending_approvals)) {
        const pendingList = state.pending_approvals
        const currentIds = new Set(
          pendingList
            .map((item) => item?.id)
            .filter((id): id is string => typeof id === 'string' && id.length > 0),
        )
        clearSessionApprovalNotifications(state.session_id, currentIds)

        const unseen = pendingList.filter((item) => {
          const dedupeKey = item?.id
            ? `anti-approval:${state.session_id}:${item.id}`
            : `anti-approval:${state.session_id}:${item?.title ?? ''}:${item?.command ?? item?.details ?? ''}`
          return !seenApprovals.has(dedupeKey)
        })

        if (unseen.length > 0) {
          const primary = unseen[0]
          for (const item of pendingList) {
            const dedupeKey = item?.id
              ? `anti-approval:${state.session_id}:${item.id}`
              : `anti-approval:${state.session_id}:${item?.title ?? ''}:${item?.command ?? item?.details ?? ''}`
            seenApprovals.add(dedupeKey)
          }
          capSet(seenApprovals)

          const approvalId = primary.id || 'pending'
          const tag = `anti-approval:${state.session_id}:${approvalId}`
          let tracked = activeApprovalTags.get(state.session_id)
          if (!tracked) {
            tracked = new Map()
            activeApprovalTags.set(state.session_id, tracked)
          }
          tracked.set(approvalId, tag)

          const total = Math.max(pendingList.length, Number(state.pending_approval_count ?? 0) || 0)
          void (async () => {
            const sessionTitle = await resolveAntiTitle(state.session_id, state.title)
            if (!alive) return
            const isQuestion = primary.prompt_type === 'question' || Boolean(primary.question?.question)
            const eyebrow = primary.source_subagent_label
              ? 'Gyra · Agy 子代理审批'
              : isQuestion
                ? 'Gyra · Agy 等待回复'
                : 'Gyra · Agy 等待审批'
            const baseTitle = cleanNotificationTitle(
              primary.title,
              cleanNotificationTitle(sessionTitle, isQuestion ? '需要你回复' : '等待审批'),
            )
            const title = total > 1 ? `${baseTitle} 等 ${total} 项` : baseTitle
            const body = extractPlainTextPreview(primary.command, 80)
              ?? extractPlainTextPreview(primary.question?.question, 80)
              ?? extractPlainTextPreview(primary.details, 80)
              ?? (primary.title && sessionTitle ? cleanNotificationTitle(sessionTitle, '') || undefined : undefined)
            await notify(title, {
              eyebrow,
              status: 'warning',
              body,
              confirmText: isQuestion ? '前往回复' : '前往审批',
              tag,
              onOpen: () => {
                openAntiSession(navigate, state.session_id)
              },
            })
          })().catch(() => undefined)
        }
      }

      // 2) Settled run completions & failures.
      const run = state.completed_run_id
      if (!run || state.status !== 'idle' || state.outcome === 'cancelled') return
      clearSessionApprovalNotifications(state.session_id)
      const key = `anti:${state.session_id}:${run}`
      if (seen.has(key)) return
      seen.add(key)
      capSet(seen)
      void (async () => {
        const sessionTitle = await resolveAntiTitle(state.session_id, state.title)
        const failed = state.outcome === 'failed' || Boolean(state.error)
        let preview: string | undefined
        if (failed) {
          preview = extractErrorPreview(state.error)
        } else {
          preview = extractPlainTextPreview(state.answer_preview, 76)
          if (!preview && typeof antiApi?.run === 'function') {
            try {
              const runDetail = await antiApi.run(state.session_id, run)
              preview = extractPlainTextPreview(runDetail?.answer, 76)
            } catch { /* fallback to title-only card */ }
          }
        }
        if (!alive) return
        const title = cleanNotificationTitle(sessionTitle, '未命名会话')
        await notify(title, {
          eyebrow: failed ? 'Gyra · Agy 处理失败' : 'Gyra · Agy 已完成',
          status: failed ? 'danger' : 'success',
          body: preview,
          confirmText: failed ? '查看原因' : '查看会话',
          tag: key,
          onOpen: () => {
            markSessionRead('anti', state.session_id, run)
            openAntiSession(navigate, state.session_id)
          },
        })
      })().catch(() => undefined)
    })

    const unsubscribeConductor = hubEventClient.subscribe('conductor:workflow_completed', (event) => {
      const payload = (event.payload ?? {}) as Record<string, unknown>
      const item = payload.item && typeof payload.item === 'object'
        ? (payload.item as Record<string, unknown>)
        : null
      const title = cleanNotificationTitle(payload.title, 'Conductor 协作流程')
      const preview = extractPlainTextPreview(
        item?.msg ?? item?.content ?? item?.text ?? item?.summary ?? payload.summary,
        76,
      )
      const reqId = typeof payload.request_id === 'string' && payload.request_id ? `:${payload.request_id}` : ''
      void notify(title, {
        eyebrow: 'Gyra · Conductor 已完成',
        status: 'success',
        body: preview,
        confirmText: '查看流程',
        tag: `conductor-task-done${reqId}`,
        onOpen: () => navigate('/conductor'),
      })
    })

    const unsubscribeConductorFailed = hubEventClient.subscribe('conductor:workflow_failed', (event) => {
      const payload = (event.payload ?? {}) as Record<string, unknown>
      // The backend also emits workflow_failed for deliberate cancellation.
      if (payload.status === 'cancelled' || payload.status === 'killed') return
      const title = cleanNotificationTitle(payload.title, 'Conductor 协作流程')
      const preview = extractErrorPreview(payload.error)
      void notify(title, {
        eyebrow: 'Gyra · Conductor 失败',
        status: 'danger',
        body: preview,
        confirmText: '查看原因',
        tag: `conductor-task-failed:${String(payload.request_id ?? '')}`,
        onOpen: () => navigate('/conductor'),
      })
    })

    return () => {
      alive = false
      unsubscribeRuntime()
      unsubscribeAnti()
      unsubscribeConductor()
      unsubscribeConductorFailed()
    }
  }, [navigate, qc])
}
