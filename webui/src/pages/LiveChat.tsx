import { FileLinkContext } from '@/components/FileCitation'
// LiveChat — the UI for one durable GA-Hub session.
//
// chatStore owns only the selected session's receive-only WebSocket and
// archive-hydrated message projection. Submissions and aborts use the session
// HTTP API; switching sessions tears down the old socket and ignores stale
// async completions so events cannot leak across sessions.

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { useGuardedNavigate } from '@/hooks/useGuardedNavigate'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { conversationKeys } from '@/queries/conversations'
import { api } from '@/api/client'
import { storageKeys } from '@/config/storageKeys'
import type {
  HubSession,
  ScheduledChat,
  SessionRuntime,
} from '@/api/types'
import {
  LiveChatComposer,
  readLiveChatDraftSnapshot,
  type LiveChatDraftSnapshot,
} from '@/components/LiveChatComposer'
import {
  LiveChatTranscript,
  type LiveChatTranscriptHandle,
} from '@/components/LiveChatTranscript'
import { SessionRail } from '@/components/SessionRail'
import { ModalOverlay } from '@/components/ModalOverlay'
import { StatusIconBadge, Trash2 } from '@/components/ActionIcons'
import {
  findLatestRewindStreamId,
  rewindTurnCountFromAssistant,
  type SlashCommand,
} from '@/components/slashCommands'
import { guessTransferMime, type TransferredFile } from '@/components/FileTransferBox'
import { MAX_ATTACHMENTS } from '@/components/ImagePasteInput'
import { PageShell } from '@/components/PageShell'
import { dialog } from '@/stores/dialogStore'
import { toast } from '@/stores/toastStore'
import { noticeKeys, useChatStore } from '@/stores/chatStore'
import { formatDateTime } from '@/utils/formatTime'
import { useDraftStore } from '@/stores/draftStore'
import { extractErrorMessage, markErrorHandled } from '@/utils/errors'
import { capacityConflictFromError, errorMessageFromError, openSessionChat, sessionChatHref, startAbortedFromError } from '@/utils/sessionUi'
import { markSessionRead } from '@/stores/sessionUnreadStore'
import { buildSessionPromptText } from '@/utils/sessionPrompt'
import { isTauriDesktop, selectDirectory, referenceAttachments } from '@/utils/desktop'
import { defaultSessionLlmKey, resolveSessionLlmKey } from '@/utils/llm'
import { MainModelSelect } from '@/components/ModelSelect'
import { ProjectSelect } from '@/components/ProjectSelect'
import { useHubEvent } from '@/hooks/useHubEvent'
import { useDirtyClose } from '@/hooks/useDirtyClose'
import { useSessionSelectionGuard } from '@/hooks/useSessionSelectionGuard'
import { createAndOpenSession, markSessionUsed, upsertSessionInList, type SessionListData } from '@/queries/sessions'
import { queryKeys } from '@/queries/queryKeys'

export default function LiveChat() {
  // `location.search` carries the selected session (`?session=<id>`); the
  // effect below resolves it against the session list.
  const location = useLocation()
  const nav = useGuardedNavigate()
  const captureSelection = useSessionSelectionGuard()

  const streaming = useChatStore((s) => s.streaming)
  const retryPending = useChatStore((s) => s.retryPending)
  const conn = useChatStore((s) => s.conn)
  const dropSessionView = useChatStore((s) => s.dropSessionView)
  const settleInactiveSessionView = useChatStore((s) => s.settleInactiveSessionView)
  const startChat = useChatStore((s) => s.start)
  const teardownChat = useChatStore((s) => s.teardown)
  const stageWebui = useChatStore((s) => s.stageWebui)
  const rollbackWebui = useChatStore((s) => s.rollbackWebui)
  const clearLocal = useChatStore((s) => s.clearLocal)
  const pushSystem = useChatStore((s) => s.pushSystem)

  const queryClient = useQueryClient()
  const sessionsQuery = useQuery({
    queryKey: queryKeys.sessions,
    queryFn: api.sessions,
  })
  const sessions = useMemo(() => sessionsQuery.data?.items ?? [], [sessionsQuery.data])
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null)
  const session = useMemo(
    () => (selectedSessionId ? sessions.find((item) => item.id === selectedSessionId) ?? null : null),
    [selectedSessionId, sessions],
  )
  const draftKey = session ? `liveChat:${session.id}` : 'liveChat:pending'
  const draftKeyRef = useRef(draftKey)
  draftKeyRef.current = draftKey
  const [sessionError, setSessionError] = useState('')
  const llmsQuery = useQuery({
    queryKey: queryKeys.llms,
    queryFn: api.llms,
  })
  const llms = useMemo(() => llmsQuery.data?.llms ?? [], [llmsQuery.data])
  const llmLoading = llmsQuery.isLoading
  const [llmSaving, setLlmSaving] = useState(false)
  const [projectSaving, setProjectSaving] = useState(false)
  const projectChangeSeqRef = useRef(0)
  const sessionIdRef = useRef<string | null>(null)
  const transcriptRef = useRef<LiveChatTranscriptHandle>(null)
  const sessionSwitchSeqRef = useRef(0)
  const creatingSessionRef = useRef(false)
  const [creatingSession, setCreatingSession] = useState(false)
  const [submittingSid, setSubmittingSid] = useState<string | null>(null)
  const [abortPendingSid, setAbortPendingSid] = useState<string | null>(null)
  const [scheduleOpen, setScheduleOpen] = useState(false)
  const [scheduleAt, setScheduleAt] = useState('')
  const [initialScheduleAt, setInitialScheduleAt] = useState('')
  const [scheduleSaving, setScheduleSaving] = useState(false)
  const { requestClose: requestCloseSchedule } = useDirtyClose({
    dirty: scheduleOpen && scheduleAt !== initialScheduleAt,
    busy: scheduleSaving,
    onClose: () => setScheduleOpen(false),
  })
  const [scheduleError, setScheduleError] = useState('')
  const [scheduleNow, setScheduleNow] = useState(() => Date.now())
  const llmChangeSeqRef = useRef(0)
  const llmRepairAttemptedRef = useRef(new Map<string, string>())
  const projectsQuery = useQuery({
    queryKey: queryKeys.projects,
    queryFn: api.projects,
  })
  const projects = projectsQuery.data?.items ?? []
  const runtimesQuery = useQuery({
    queryKey: queryKeys.runtimes,
    queryFn: api.sessionRuntimes,
    enabled: sessions.length > 0,
    refetchInterval: 30_000,
    refetchIntervalInBackground: false,
  })
  const runtimes = runtimesQuery.data ?? {}
  const scheduledChatsQuery = useQuery({
    queryKey: queryKeys.scheduledChats(session?.id),
    queryFn: () => api.scheduledChats(session!.id),
    enabled: Boolean(session?.id),
    refetchInterval: (query) => {
      const items = query.state.data?.items ?? []
      if (items.length === 0) return 60_000
      const nextDueIn = Math.min(...items.map((task) => task.scheduled_for * 1000 - Date.now()))
      // Retain the low-cost minute cadence normally, then observe dispatch closely
      // so a completed task leaves the utility rail promptly.
      return nextDueIn <= 60_000 ? 1_000 : 60_000
    },
    refetchIntervalInBackground: false,
  })
  const scheduledChats = useMemo(
    () => [...(scheduledChatsQuery.data?.items ?? [])]
      .filter((task) => task.status === 'pending')
      .sort((a, b) => a.scheduled_for - b.scheduled_for),
    [scheduledChatsQuery.data],
  )

  useEffect(() => {
    if (scheduledChats.length === 0) return
    const timer = window.setInterval(() => setScheduleNow(Date.now()), 60_000)
    return () => window.clearInterval(timer)
  }, [scheduledChats.length])

  useHubEvent('session:', (event) => {
    if (event.topic !== 'session:runtime') return
    const runtime = event.payload as Partial<SessionRuntime>
    if (typeof runtime.session_id !== 'string') return
    queryClient.setQueryData<Record<string, SessionRuntime>>(
      queryKeys.runtimes,
      (current) => ({
        ...(current ?? {}),
        [runtime.session_id as string]: {
          ...(current?.[runtime.session_id as string] ?? {}),
          ...runtime,
        } as SessionRuntime,
      }),
    )
    if (runtime.status === 'idle' && runtime.completed_run_id && runtime.outcome) {
      markSessionUsed(queryClient, runtime.session_id)
      settleInactiveSessionView({
        type: 'session_runtime', session_id: runtime.session_id, status: runtime.status,
        run_id: runtime.run_id ?? null, stream_id: runtime.stream_id ?? null,
        completed_run_id: runtime.completed_run_id, outcome: runtime.outcome,
      })
    }
  })

  useEffect(() => {
    let cancelled = false
    const initSeq = ++sessionSwitchSeqRef.current
    void (async () => {
      try {
        const requestedId = new URLSearchParams(location.search).get('session')
        const storedId = localStorage.getItem(storageKeys.currentSessionId)
        const listed = await queryClient.fetchQuery({ queryKey: queryKeys.sessions, queryFn: api.sessions })
        const regularItems = listed.items.filter((item) => !item.theme_task)
        let current = requestedId ? listed.items.find((item) => item.id === requestedId) : undefined
        if (!current) current = storedId ? regularItems.find((item) => item.id === storedId) : undefined
        if (!current) current = regularItems[0]
        if (cancelled || sessionSwitchSeqRef.current !== initSeq) return
        if (!current) {
          sessionIdRef.current = null
          localStorage.removeItem(storageKeys.currentSessionId)
          setSessionError('')
          setSelectedSessionId(null)
          teardownChat()
          clearLocal()
          return
        }
        sessionIdRef.current = current.id
        localStorage.setItem(storageKeys.currentSessionId, current.id)
        setSessionError('')
        setSelectedSessionId(current.id)
        startChat(current.id)
      } catch (e: any) {
        if (!cancelled && sessionSwitchSeqRef.current === initSeq) {
          setSessionError(errorMessageFromError(e))
        }
      }
    })()
    return () => { cancelled = true }
  }, [startChat, location.search, queryClient, teardownChat, clearLocal])

  useEffect(() => {
    if (llmsQuery.isError && llmsQuery.error) {
      toast.error(`加载模型列表失败：${extractErrorMessage(llmsQuery.error)}`)
    }
  }, [llmsQuery.isError, llmsQuery.error])

  const runtime = session ? runtimes[session.id] : undefined
  const refreshRuntime = useCallback(async (sessionId?: string) => {
    const sid = sessionId ?? sessionIdRef.current
    if (!sid || sessionIdRef.current !== sid) return
    const state = await api.sessionRuntime(sid)
    if (!state || typeof state !== 'object' || sessionIdRef.current !== sid) return
    queryClient.setQueryData<Record<string, SessionRuntime>>(queryKeys.runtimes, (cached) => ({
      ...(cached ?? {}),
      [sid]: state,
    }))
    return state
  }, [queryClient])
  useEffect(() => {
    if (!session?.id) return
    void refreshRuntime(session.id).catch(() => undefined)
  }, [session?.id, refreshRuntime])
  const sessionAborting = runtime?.status === 'aborting'
  const sessionAbortTimedOut = runtime?.status === 'error' && runtime?.error === 'abort_timeout'
  const sessionRunning = runtime?.status === 'starting' || runtime?.status === 'running' || submittingSid === session?.id
  const abortPending = Boolean(session?.id && abortPendingSid === session.id)
  const canStop = sessionRunning || sessionAborting || sessionAbortTimedOut || retryPending || streaming
  const stopState: 'idle' | 'stopping' | 'force' = sessionAbortTimedOut
    ? 'force'
    : (sessionAborting || abortPending)
      ? 'stopping'
      : 'idle'
  const activeProjectPath = session?.project_path
    ?? (session?.project_name ? projects.find((project) => project.name === session.project_name)?.path : undefined)
    ?? ''
  const activeProjectMeta = projects.find(
    (item) => (activeProjectPath && item.path === activeProjectPath) || (session?.project_name && item.name === session.project_name),
  )
  const activeProjectLabel = activeProjectPath || session?.project_name
    ? (activeProjectMeta?.display_name || projectDisplayName(activeProjectPath, session?.project_name ?? '') || undefined)
    : undefined
  const defaultLlmKey = defaultSessionLlmKey(llms)
  const selectedLlmKey = resolveSessionLlmKey(llms, session?.llm_key)
  const sessionLlmNeedsRepair = Boolean(
    session
    && selectedLlmKey
    && session.llm_key !== selectedLlmKey,
  )
  const [llmRepairFailedSid, setLlmRepairFailedSid] = useState<string | null>(null)
  const llmRepairBlocking = sessionLlmNeedsRepair && llmRepairFailedSid !== session?.id

  useEffect(() => {
    const sid = session?.id
    setLlmRepairFailedSid((prev) => (prev === sid ? prev : null))
    return () => {
      if (sid) llmRepairAttemptedRef.current.delete(sid)
    }
  }, [session?.id])

  // Old positional bindings, empty bindings, and bindings to deleted models
  // all converge on the first configured model. Persist the resolved key so
  // switching sessions cannot revive stale positional/model identities.
  useEffect(() => {
    const sid = session?.id
    const repairKey = `${session?.llm_key ?? ''}:${session?.llm_index ?? ''}->${selectedLlmKey ?? ''}`
    if (
      !sid
      || !selectedLlmKey
      || !sessionLlmNeedsRepair
      || llmLoading
      || llmSaving
      || sessionRunning
      || llmRepairAttemptedRef.current.get(sid) === repairKey
    ) return

    llmRepairAttemptedRef.current.set(sid, repairKey)
    const changeSeq = ++llmChangeSeqRef.current
    setLlmSaving(true)
    void api.updateSessionModel(sid, selectedLlmKey)
      .then((updated) => {
        queryClient.setQueryData<SessionListData>(queryKeys.sessions, (cached) => upsertSessionInList(cached, updated))
        llmRepairAttemptedRef.current.delete(sid)
        setLlmRepairFailedSid((prev) => (prev === sid ? null : prev))
      })
      .catch((e: any) => {
        setLlmRepairFailedSid(sid)
        if (sessionIdRef.current === sid && llmChangeSeqRef.current === changeSeq) {
          pushSystem(`_保存会话模型失败:${errorMessageFromError(e)}_`, noticeKeys.llmSwitchFail)
        }
      })
      .finally(() => {
        if (llmChangeSeqRef.current === changeSeq) setLlmSaving(false)
      })
  }, [llmLoading, llmSaving, pushSystem, queryClient, selectedLlmKey, session?.id, session?.llm_index, session?.llm_key, sessionLlmNeedsRepair, sessionRunning])

  const changeModel = async (value: string) => {
    const sid = session?.id
    if (
      !sid
      || !value
      || sessionIdRef.current !== sid
      || (value === selectedLlmKey && session.llm_key === selectedLlmKey)
    ) return
    const changeSeq = ++llmChangeSeqRef.current
    setLlmSaving(true)
    try {
      const updated = await api.updateSessionModel(sid, value)
      if (sessionIdRef.current !== sid || llmChangeSeqRef.current !== changeSeq) return
      queryClient.setQueryData<SessionListData>(queryKeys.sessions, (cached) => upsertSessionInList(cached, updated))
      toast.success(`已切换模型：${llms.find((item) => item.key === updated.llm_key)?.name || updated.llm_key}`)
    } catch (e: any) {
      if (sessionIdRef.current === sid && llmChangeSeqRef.current === changeSeq) {
        toast.error(`切换模型失败：${extractErrorMessage(e)}`)
      }
    } finally {
      if (llmChangeSeqRef.current === changeSeq) setLlmSaving(false)
    }
  }

  const submit = (draft: LiveChatDraftSnapshot) => {
    const t = draft.text.trim()
    if (!t && draft.attachments.length === 0) return
    if (t === '/new' || t === '/rewind') {
      handleSlashCommand(t, draft)
      return
    }
    if (streaming || sessionRunning || llmSaving || llmRepairBlocking || creatingSessionRef.current) return
    if (session && !selectedLlmKey) {
      pushSystem('_当前没有可用模型，请先在「LLM管理」中配置模型。草稿已保留。_', noticeKeys.sendBlocked)
      return
    }

    const sourceKey = draft.draftKey
    const sourceText = draft.text
    const sourceAtts = draft.attachments
    const transaction = useDraftStore.getState().beginSubmission(sourceKey, sourceText, sourceAtts)
    if (!transaction) return
    const initialSid = session?.id
    let preStagedId: string | null = null
    if (initialSid) {
      // Optimistically show the user message and pin to bottom on the exact submit tick,
      // before any local file re-stat or model-repair HTTP calls run.
      preStagedId = stageWebui(t, sourceAtts)
      useDraftStore.getState().bindSubmissionStage(transaction.id, preStagedId)
      transcriptRef.current?.pinToBottom()
      markSessionUsed(queryClient, initialSid)
      setSubmittingSid(initialSid)
    }
    void (async () => {
      let sid = initialSid
      let stageId = preStagedId
      let enteredRunTry = false
      try {
        // Re-stat local references; never read/copy their contents on send.
        const localPaths = sourceAtts.filter((a) => a.source === 'local_ref').map((a) => a.path)
        if (localPaths.length) await referenceAttachments(localPaths)
        if (!sid) {
          creatingSessionRef.current = true
          setCreatingSession(true)
          const switchSeq = ++sessionSwitchSeqRef.current
          const canSelect = captureSelection()
          try {
            const resolvedDefaultKey = defaultLlmKey ?? defaultSessionLlmKey(
              (await queryClient.fetchQuery({ queryKey: queryKeys.llms, queryFn: api.llms })).llms,
            )
            if (!resolvedDefaultKey) throw new Error('当前没有可用模型，请先配置模型')
            const created = await api.createSession({ title: '', llm_key: resolvedDefaultKey })
            if (!canSelect() || sessionSwitchSeqRef.current !== switchSeq || sessionIdRef.current) {
              useDraftStore.getState().failSubmission(transaction.id)
              return
            }
            sid = created.id
            useDraftStore.getState().moveSubmission(transaction.id, `liveChat:${created.id}`)
            queryClient.setQueryData<SessionListData>(queryKeys.sessions, (cached) => upsertSessionInList(cached, created))
            sessionIdRef.current = created.id
            setSelectedSessionId(created.id)
            setSessionError('')
            localStorage.setItem(storageKeys.currentSessionId, created.id)
            nav(sessionChatHref(created.id), { replace: true })
            startChat(created.id)
          } finally {
            creatingSessionRef.current = false
            setCreatingSession(false)
          }
        } else if (sessionIdRef.current !== sid) {
          if (stageId) rollbackWebui(stageId)
          useDraftStore.getState().failSubmission(transaction.id)
          return
        } else if (sessionLlmNeedsRepair && selectedLlmKey) {
          const changeSeq = ++llmChangeSeqRef.current
          setLlmSaving(true)
          try {
            const repaired = await api.updateSessionModel(sid, selectedLlmKey)
            queryClient.setQueryData<SessionListData>(queryKeys.sessions, (cached) => upsertSessionInList(cached, repaired))
            llmRepairAttemptedRef.current.delete(sid)
            setLlmRepairFailedSid((prev) => (prev === sid ? null : prev))
          } catch (e: any) {
            if (stageId) rollbackWebui(stageId)
            useDraftStore.getState().failSubmission(transaction.id)
            if (sessionIdRef.current === sid) {
              pushSystem(`_保存会话模型失败:${errorMessageFromError(e)}_`, noticeKeys.llmSwitchFail)
            }
            return
          } finally {
            if (llmChangeSeqRef.current === changeSeq) setLlmSaving(false)
          }
          if (sessionIdRef.current !== sid) {
            if (stageId) rollbackWebui(stageId)
            useDraftStore.getState().failSubmission(transaction.id)
            return
          }
        }

        const promptText = buildSessionPromptText(t, sourceAtts)
        if (!stageId) {
          stageId = stageWebui(t, sourceAtts)
          useDraftStore.getState().bindSubmissionStage(transaction.id, stageId)
          transcriptRef.current?.pinToBottom()
          // Lift the row the moment the user sends. A cold-start submit holds its
          // HTTP response until the runtime is admitted, so waiting for the
          // response left the rail showing the old order for seconds.
          markSessionRead('chat', sid)
          markSessionUsed(queryClient, sid)
          setSubmittingSid(sid)
        }
        enteredRunTry = true
        try {
          await api.sessionRun(sid, promptText, [], sourceAtts.map(({ path, name, source, size }) => ({ path, name, source, size })))
          useDraftStore.getState().finishSubmission(transaction.id)
          if (sessionIdRef.current === sid) void refreshRuntime(sid).catch(() => undefined)
        } catch (e: any) {
          if (!useDraftStore.getState().submissions[transaction.id]) return // WS receipt outranks a lost HTTP response.
          const conflict = capacityConflictFromError(e)
          const definiteFailure = !!conflict || startAbortedFromError(e)
            || (typeof e?.status === 'number' && e.status >= 400 && e.status < 500)
          const restored = useDraftStore.getState().failSubmission(transaction.id, !definiteFailure)
          if (definiteFailure) rollbackWebui(stageId)
          if (sessionIdRef.current !== sid) return
          if (!definiteFailure) {
            pushSystem(`_发送状态未确认：${errorMessageFromError(e)}。请先核对对话，避免重复发送；内容已保留，可在输入栏恢复。_`, noticeKeys.sendBlocked)
            refreshRuntime(sid)
            return
          }
          const recoveryHint = restored ? '草稿已恢复，可直接重试。' : '内容已保留，可在输入栏恢复；新草稿未被覆盖。'
          if (startAbortedFromError(e)) {
            // The user pressed stop while the runtime was still cold-starting:
            // nothing was sent, so this is a stop, not a send failure.
            pushSystem(`_本次运行在启动完成前已停止，消息未发出。${recoveryHint}_`, noticeKeys.sendBlocked)
          } else if (conflict) {
            if (conflict.reason === 'session_active') {
              pushSystem(`_当前会话仍有任务运行中（或正在停止中），请等待结束后重试。${recoveryHint}_`, noticeKeys.sendBlocked)
            } else {
              const usage = conflict.activeCount != null && conflict.capacity != null
                ? `（${conflict.activeCount}/${conflict.capacity}）`
                : ''
              pushSystem(`_会话运行容量已满${usage}，请先在左侧会话栏选择一个运行中的会话并停止任务。${recoveryHint}_`, noticeKeys.sendBlocked)
            }
          } else {
            pushSystem(`_发送失败：${errorMessageFromError(e)}。${recoveryHint}_`, noticeKeys.sendBlocked)
          }
        } finally {
          setSubmittingSid((currentSid) => (currentSid === sid ? null : currentSid))
          // The optimistic bump above is only a guess: the sidecar stamps its own
          // `updated_at` on submit, and a refused submit never stamps at all.
          // Revalidate so the rail converges on the sidecar's order either way.
          void queryClient.invalidateQueries({ queryKey: queryKeys.sessions })
        }
      } catch (e: any) {
        if (stageId) rollbackWebui(stageId)
        useDraftStore.getState().failSubmission(transaction.id)
        if (draftKeyRef.current === sourceKey) {
          const prefix = initialSid ? '发送失败' : '创建会话失败'
          pushSystem(`_${prefix}：${errorMessageFromError(e)}。内容已保留，新草稿未被覆盖。_`, initialSid ? noticeKeys.sendBlocked : noticeKeys.sessionCreateFail)
        }
      } finally {
        if (!enteredRunTry && sid) {
          setSubmittingSid((currentSid) => (currentSid === sid ? null : currentSid))
        }
      }
    })()
  }

  const openSchedule = () => {
    const next = new Date(Date.now() + 5 * 60_000)
    next.setSeconds(0, 0)
    const initialValue = toLocalDateTimeValue(next)
    setInitialScheduleAt(initialValue)
    setScheduleAt(initialValue)
    setScheduleError('')
    setScheduleOpen(true)
  }

  const saveSchedule = async () => {
    if (scheduleSaving) return
    const draft = readLiveChatDraftSnapshot(draftKey)
    const sourceText = draft.text
    const sourceAtts = draft.attachments
    const t = sourceText.trim()
    if (!t && sourceAtts.length === 0) return
    const scheduledFor = new Date(scheduleAt).getTime()
    const now = Date.now()
    if (!Number.isFinite(scheduledFor) || scheduledFor <= now) {
      setScheduleError('请选择未来的发送时间。')
      return
    }
    if (scheduledFor > now + 48 * 60 * 60_000) {
      setScheduleError('发送时间不能超过未来 48 小时。')
      return
    }
    if (llmSaving || llmRepairBlocking) {
      setScheduleError('正在应用默认模型，请稍候。')
      return
    }
    if (session && !selectedLlmKey) {
      setScheduleError('当前没有可用模型，请先在「LLM管理」中配置模型。')
      return
    }

    // The sent snapshot follows a newly created session; newer edits stay put.
    const transaction = session ? null : useDraftStore.getState().beginSubmission(draft.draftKey, sourceText, sourceAtts)
    if (!session && !transaction) return
    setScheduleSaving(true)
    setScheduleError('')
    try {
      const localPaths = sourceAtts.filter((a) => a.source === 'local_ref').map((a) => a.path)
      if (localPaths.length) await referenceAttachments(localPaths)
      let sid = session?.id
      if (!sid) {
        const resolvedDefaultKey = defaultLlmKey ?? defaultSessionLlmKey(
          (await queryClient.fetchQuery({ queryKey: queryKeys.llms, queryFn: api.llms })).llms,
        )
        if (!resolvedDefaultKey) throw new Error('当前没有可用模型，请先配置模型')
        const created = await api.createSession({ title: '', llm_key: resolvedDefaultKey })
        sid = created.id
        if (transaction) useDraftStore.getState().moveSubmission(transaction.id, `liveChat:${sid}`)
        queryClient.setQueryData<SessionListData>(queryKeys.sessions, (cached) => upsertSessionInList(cached, created))
        sessionIdRef.current = sid
        setSelectedSessionId(sid)
        localStorage.setItem(storageKeys.currentSessionId, sid)
        nav(sessionChatHref(sid), { replace: true })
        startChat(sid)
      }
      const promptText = buildSessionPromptText(t, sourceAtts)
      await api.createScheduledChat(sid, promptText, [], scheduledFor / 1000, sourceAtts.map(({ path, name, source, size }) => ({ path, name, source, size })))
      if (transaction) useDraftStore.getState().finishSubmission(transaction.id)
      else useDraftStore.getState().clearDraftIfMatch(draft.draftKey, sourceText, sourceAtts)
      await queryClient.invalidateQueries({ queryKey: queryKeys.scheduledChats(sid) })
      setScheduleNow(Date.now())
      setScheduleOpen(false)
    } catch (e: any) {
      if (transaction) useDraftStore.getState().failSubmission(transaction.id)
      setScheduleError(errorMessageFromError(e))
    } finally {
      setScheduleSaving(false)
    }
  }

  const cancelSchedule = async (task: ScheduledChat) => {
    if (!session?.id) return
    const ok = await dialog.confirm(
      '取消定时发送？',
      `确定取消 ${formatDateTime(task.scheduled_for)} 的定时消息吗？`,
      { confirmText: '取消任务', tone: 'danger' },
    )
    if (!ok) return
    try {
      await api.cancelScheduledChat(session.id, task.id)
      await queryClient.invalidateQueries({ queryKey: queryKeys.scheduledChats(session.id) })
      toast.success('已取消定时发送')
    } catch (e: any) {
      toast.error(`取消定时消息失败：${extractErrorMessage(e)}`)
    }
  }

  const newConv = useCallback(async (): Promise<boolean> => {
    if (creatingSessionRef.current) return false
    creatingSessionRef.current = true
    setCreatingSession(true)
    const switchSeq = ++sessionSwitchSeqRef.current
    const previousSid = sessionIdRef.current
    const canSelect = captureSelection()
    try {
      const llmKey = session?.llm_key ?? defaultLlmKey ?? defaultSessionLlmKey(
        (await queryClient.fetchQuery({ queryKey: queryKeys.llms, queryFn: api.llms })).llms,
      )
      return await createAndOpenSession(queryClient, nav, llmKey, () => (
        canSelect() && sessionSwitchSeqRef.current === switchSeq && sessionIdRef.current === previousSid
      ))
    } finally {
      creatingSessionRef.current = false
      setCreatingSession(false)
    }
  }, [defaultLlmKey, nav, queryClient, session?.llm_key, captureSelection])

  const selectSession = useCallback((id: string) => {
    if (id === sessionIdRef.current) return
    openSessionChat(nav, id)
  }, [nav])

  // The rail short-cuts to the history page instead of growing its own archive
  // picker; the target archive is chosen (and imported) there.
  const openHistoryImport = useCallback(() => {
    nav('/conversations')
  }, [nav])

  const createSession = useCallback(async () => {
    try {
      await newConv()
    } catch (error: any) {
      toast.error(`新建会话失败：${extractErrorMessage(error)}`)
    }
  }, [newConv])

  const renameSession = useCallback(async (id: string, title: string) => {
    try {
      const updated = await api.updateSession(id, { title })
      queryClient.setQueryData<SessionListData>(queryKeys.sessions, (cached) => upsertSessionInList(cached, updated))
    } catch (error: any) {
      toast.error(`重命名失败：${extractErrorMessage(error)}`)
      markErrorHandled(error)
      throw error
    }
  }, [queryClient])

  const changeProject = useCallback(async (value: string) => {
    const sid = sessionIdRef.current
    if (!sid || projectSaving) return
    const changeSeq = ++projectChangeSeqRef.current
    setProjectSaving(true)
    try {
      let updated: HubSession
      if (value === '__new__') {
        const proceed = await dialog.confirm(
          '选择项目根目录',
          '选择要绑定的项目文件夹，用于关联工作目录与项目记忆。',
          { confirmText: '选择目录' },
        )
        if (!proceed) return
        if (!isTauriDesktop()) {
          await dialog.alert('无法选择目录', '目录选择需要使用 Gyra 桌面窗口，请在桌面版中重试。')
          return
        }
        const selection = await selectDirectory()
        if (selection?.cancelled) return
        if (!selection?.ok || !selection.path) {
          throw new Error(selection?.error || '未能打开目录选择器')
        }
        let displayName = projectDisplayName(selection.path, '')
        while (true) {
          const entered = await dialog.prompt('命名项目', {
            message: '设置项目的显示名称（不修改本地目录名）。',
            defaultValue: displayName,
            placeholder: '项目名称（最多 100 字）',
            confirmText: '创建并绑定',
          })
          if (entered === null) return
          displayName = entered.trim()
          if (displayName && Array.from(displayName).length <= 100 && !/[\x00-\x1f]/.test(displayName)) break
          await dialog.alert('项目名称无效', '请输入 1–100 字的项目名称，不要包含换行或控制字符。')
        }
        if (sessionIdRef.current !== sid || projectChangeSeqRef.current !== changeSeq) return
        const created = await api.createProject(selection.path, displayName)
        await queryClient.invalidateQueries({ queryKey: queryKeys.projects })
        updated = await api.bindProject(sid, created.name, created.path)
      } else if (!value) {
        updated = await api.unbindProject(sid)
      } else {
        const selected = projects.find((item) => item.path === value)
        if (!selected) throw new Error('所选项目已不存在，请刷新后重试')
        updated = await api.bindProject(sid, selected.name, selected.path)
      }
      queryClient.setQueryData<SessionListData>(queryKeys.sessions, (cached) => upsertSessionInList(cached, updated))
    } catch (error: unknown) {
      toast.error(`切换项目失败：${extractErrorMessage(error)}`)
    } finally {
      if (projectChangeSeqRef.current === changeSeq) setProjectSaving(false)
    }
  }, [projectSaving, projects, queryClient])

  const deleteCurrentProject = useCallback(async () => {
    const sid = sessionIdRef.current
    const selected = projects.find((item) => item.path === session?.project_path)
    if (!sid || !selected || projectSaving) return
    const displayName = selected.display_name || projectDisplayName(selected.path, selected.name)
    const confirmed = await dialog.confirm(
      `移除“${displayName}”的项目映射？`,
      '仅移除工作区中的项目绑定，不删除本地目录及文件。',
      { confirmText: '移除映射', tone: 'danger' },
    )
    if (!confirmed) return

    const changeSeq = ++projectChangeSeqRef.current
    setProjectSaving(true)
    try {
      const updated = await api.unbindProject(sid)
      queryClient.setQueryData<SessionListData>(queryKeys.sessions, (cached) => upsertSessionInList(cached, updated))

      await api.deleteProject(selected.name)
      await queryClient.invalidateQueries({ queryKey: queryKeys.projects })
      toast.success('已移除项目映射')
    } catch (error: unknown) {
      toast.error(`移除项目映射失败：${extractErrorMessage(error)}`)
    } finally {
      if (projectChangeSeqRef.current === changeSeq) setProjectSaving(false)
    }
  }, [projectSaving, projects, queryClient, session?.project_path])

  const deleteSession = useCallback(async (id: string) => {
    try {
      await api.deleteSession(id)
      markSessionRead('chat', id)
      void queryClient.invalidateQueries({ queryKey: conversationKeys.details() })
      dropSessionView(id)
      useDraftStore.getState().clearDraft(`liveChat:${id}`)
      const remaining = sessions.filter((item) => item.id !== id)
      const remainingRegular = remaining.filter((item) => !item.theme_task)
      queryClient.setQueryData<SessionListData>(queryKeys.sessions, {
        total: remaining.length,
        items: remaining,
      })
      if (sessionIdRef.current !== id) return

      ++sessionSwitchSeqRef.current
      if (remainingRegular.length > 0) {
        localStorage.setItem(storageKeys.currentSessionId, remainingRegular[0].id)
        nav(sessionChatHref(remainingRegular[0].id))
        return
      }

      sessionIdRef.current = null
      setSelectedSessionId(null)
      localStorage.removeItem(storageKeys.currentSessionId)
      teardownChat()
      clearLocal()
      nav('/chat', { replace: true })
    } catch (error: any) {
      const detail = error?.status === 409
        ? '会话仍在运行，请先停止任务。'
        : extractErrorMessage(error)
      toast.error(`移除会话失败：${detail}`)
      markErrorHandled(error)
      throw error
    }
  }, [clearLocal, dropSessionView, nav, queryClient, sessions, teardownChat])

  // Keep the callback stable while streaming chunks update `msgs`; otherwise
  // every completed assistant bubble receives a new prop and rebuilds Markdown.
  const handleRewind = useCallback(async (sid: string) => {
    if (streaming || sessionRunning || sessionAborting || sessionAbortTimedOut) {
      pushSystem('_当前回复还在进行中。请先停止后再回退。_', noticeKeys.rollbackBlocked)
      return
    }
    const targetSessionId = sessionIdRef.current
    // Capture the message projection at event time.  Subscribing this page to
    // the whole message array would rebuild the composer and page chrome for
    // every streaming chunk.
    const chatState = useChatStore.getState()
    const turnCount = rewindTurnCountFromAssistant(chatState.msgs, sid, {
      historyHasMoreAfter: chatState.historyHasMoreAfter,
      outline: chatState.historyOutline,
    })
    if (!targetSessionId || turnCount == null) {
      pushSystem(
        chatState.historyHasMoreAfter
          ? '_当前位于较早历史窗口，无法确认后续轮次，请先跳回最新消息后再回退。_'
          : '_无法确定该回复对应的会话轮次，请刷新历史后重试。_',
        noticeKeys.rollbackBlocked,
      )
      return
    }
    const ok = await dialog.confirm(
      '回退此轮对话？',
      '本轮及之后的用户提问与 Assistant 回复都会从历史与界面中删除，且不可恢复。',
      { confirmText: '回退', tone: 'danger' },
    )
    if (!ok || sessionIdRef.current !== targetSessionId) return
    try {
      // `sid` MUST be the clicked bubble's stream id — the archive anchor.
      // (The session id would degrade to count-only and cut an extra turn
      // when the click sits on an aborted, never-completed turn.)
      const r = await api.rewindSession(targetSessionId, { n: turnCount, sid })
      if (sessionIdRef.current !== targetSessionId) return
      useChatStore.getState().reloadAfterRewind()
      pushSystem(`_已回退 ${turnCount} 轮（保留 ${r.kept} 轮）。_`, noticeKeys.rollback)
    } catch (e: any) {
      if (sessionIdRef.current === targetSessionId) {
        await dialog.alert('回退失败', errorMessageFromError(e, '会话回退失败，请稍后重试。'))
      }
    }
  }, [pushSystem, sessionAbortTimedOut, sessionAborting, sessionRunning, streaming])

  const handleSlashCommand = (
    command: Exclude<SlashCommand['name'], '/btw'>,
    draft: LiveChatDraftSnapshot,
  ) => {
    if (command === '/new') {
      const commandKey = draft.draftKey
      const commandText = draft.text
      const commandAtts = draft.attachments
      void newConv()
        .then((created) => {
          if (created) useDraftStore.getState().clearDraftIfMatch(commandKey, commandText, commandAtts)
        })
        .catch((error: any) => {
          pushSystem(`_新建会话失败：${errorMessageFromError(error)}。命令已保留，可直接重试。_`, noticeKeys.sessionCreateFail)
        })
      return
    }
    useDraftStore.getState().setText(draft.draftKey, '')
    const streamId = findLatestRewindStreamId(useChatStore.getState().msgs)
    if (!streamId) {
      pushSystem('_当前没有可回退的已完成回复。_', noticeKeys.rollbackBlocked)
      return
    }
    void handleRewind(streamId)
  }

  const insertTransferredFile = (file: TransferredFile) => {
    const drafts = useDraftStore.getState()
    const existing = drafts.attachments[draftKey] ?? []
    if (existing.some(item => item.path === file.path)) return
    if (existing.length >= MAX_ATTACHMENTS) {
      toast.warning(`一次最多添加 ${MAX_ATTACHMENTS} 个附件，请移除多余附件后重试`)
      return
    }
    drafts.setAttachments(draftKey, [...existing, {
      file_id: `transfer:${file.id}`, url: '',
      path: file.path, name: file.name, size: file.size, mime: guessTransferMime(file.name), source: 'local_ref',
    }])
  }

  const fileLinkContextValue = useMemo(
    () => ({ sessionId: session?.id, projectPath: activeProjectPath, ...(activeProjectLabel ? { project: activeProjectLabel } : {}) }),
    [session?.id, activeProjectPath, activeProjectLabel],
  )

  return (
    <FileLinkContext.Provider value={fileLinkContextValue}>
      <PageShell
        wrapHeader
        scrollBody={false}
        title="实时聊天"
        titleExtra={
          <StatusIconBadge
            kind={conn === 'open' ? 'connected' : conn === 'connecting' ? 'connecting' : 'offline'}
            label={conn === 'open' ? '已连接' : conn === 'connecting' ? '连接中…' : '断开'}
          />
        }
        middleArea={
          <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-1">
            <label
              htmlFor="current-project-select"
              className="shrink-0 text-xs font-medium text-ink-faint"
            >
              绑定项目：
            </label>
            <div className="flex min-w-0 max-w-full items-center">
              <ProjectSelect
                id="current-project-select"
                value={session?.project_path || ''}
                onChange={(path) => { void changeProject(path) }}
                disabled={!session || projectSaving || projectsQuery.isLoading}
                title={activeProjectPath || '选择当前会话的项目'}
                options={[
                  { key: '', name: '未绑定项目' },
                  ...projects.map((project) => ({
                    key: project.path,
                    name: `${project.display_name || projectDisplayName(project.path, project.name)}${project.dangling ? '（路径不可用）' : ''}`,
                    disabled: project.dangling,
                  })),
                  { key: '__new__', name: '新建项目…' },
                ]}
              />
              <button
                type="button"
                onClick={() => { void deleteCurrentProject() }}
                disabled={!session?.project_path || projectSaving || !projects.some((item) => item.path === session.project_path)}
                className="project-select-delete -ml-px inline-flex h-[35px] w-9 shrink-0 items-center justify-center border border-line text-ink-faint hover:z-10 hover:border-status-danger-line hover:bg-status-danger-soft hover:text-status-danger disabled:cursor-not-allowed disabled:opacity-35"
                title="移除项目绑定"
                aria-label="删除当前项目索引"
              >
                <Trash2 className="h-4 w-4" aria-hidden="true" />
              </button>
            </div>
            <span
              className="min-w-0 flex-1 truncate text-xs text-ink-faint"
              title={activeProjectPath || '当前会话未绑定项目'}
              aria-label="当前项目路径"
            >
              {activeProjectPath || '未绑定项目'}
            </span>
          </div>
        }
        actions={<>
          <MainModelSelect
            llms={llms}
            value={selectedLlmKey ?? ''}
            onChange={(llmKey) => { void changeModel(llmKey) }}
            disabled={!session || !selectedLlmKey || llmLoading || llmSaving || sessionRunning}
            title={sessionRunning ? '任务运行中，结束后可切换模型' : !session || !selectedLlmKey ? '当前没有可用模型，请先在「LLM管理」中配置模型' : '选择当前会话使用的模型'}
            aria-label="当前会话模型"
          />
        </>}
      >
        <div className="flex h-full min-h-0 flex-col md:flex-row">
          <SessionRail
            projects={projects}
            sessions={sessions.filter(s => !s.theme_task)}
            runtimes={runtimes}
            currentId={session?.id ?? null}
            onSelect={selectSession}
            onCreate={createSession}
            onImportFromHistory={openHistoryImport}
            creating={creatingSession}
            onRename={renameSession}
            onDelete={deleteSession}
          />
          {/* Keep the composer in the transcript column so the rail spans the full height. */}
          <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
            <LiveChatTranscript
              key={session?.id ?? 'transcript-empty'}
              ref={transcriptRef}
              sessionId={session?.id ?? null}
              sessionError={sessionError}
              fileTransfer={{
                canInsert: Boolean(session),
                source: session ? { engine: 'chat', sessionId: session.id, ...(activeProjectLabel ? { project: activeProjectLabel } : {}) } : undefined,
                onInsert: insertTransferredFile,
              }}
              scheduledChats={scheduledChats}
              scheduleNow={scheduleNow}
              onCancelSchedule={cancelSchedule}
              onRewind={handleRewind}
            />
            <LiveChatComposer
              draftKey={draftKey}
              sessionId={session?.id}
              onSubmit={submit}
              onSchedule={openSchedule}
              onStop={() => {
                const sid = session?.id
                if (!sid || sessionIdRef.current !== sid || !canStop || abortPending) return
                setAbortPendingSid(sid)
                void api.abortSession(sid)
                  .then((nextState) => {
                    if (sessionIdRef.current === sid && nextState && typeof nextState === 'object') {
                      queryClient.setQueryData<Record<string, SessionRuntime>>(queryKeys.runtimes, (cached) => ({
                        ...(cached ?? {}),
                        [sid]: nextState,
                      }))
                    }
                    return refreshRuntime(sid).catch(() => undefined)
                  })
                  .catch((e: unknown) => {
                    toast.error(`停止任务失败：${extractErrorMessage(e)}`)
                  })
                  .finally(() => {
                    setAbortPendingSid((currentSid) => (currentSid === sid ? null : currentSid))
                  })
              }}
              stopActive={canStop}
              stopState={stopState}
              stopDisabled={abortPending || (sessionAborting && !streaming && !retryPending)}
              stopTitle={sessionAbortTimedOut
                ? '停止超时，点击再次尝试中断底层请求'
                : sessionAborting
                  ? '正在停止当前任务…'
                  : '停止当前会话任务'}
              onSlashCommand={handleSlashCommand}
              placeholder="输入消息，或输入 / 查看命令"
              disabled={creatingSession}
              submitDisabled={streaming || sessionRunning || sessionAborting || sessionAbortTimedOut || llmSaving || llmRepairBlocking}
              scheduleDisabled={llmSaving || llmRepairBlocking}
            />
          </div>
        </div>

        {scheduleOpen && (
          <ModalOverlay onClose={requestCloseSchedule} labelledBy="schedule-title" closeOnBackdrop={false} panelClassName="p-5 w-full max-w-md rounded-2xl">
            <h2 id="schedule-title" className="text-lg font-semibold text-ink">定时发送</h2>
            <label className="mt-4 block text-sm font-medium text-ink">
              发送时间（24 小时制）
              <input
                type="datetime-local"
                value={scheduleAt}
                min={toLocalDateTimeValue(new Date(Date.now() + 60_000))}
                max={toLocalDateTimeValue(new Date(Date.now() + 48 * 60 * 60_000))}
                step="60"
                onChange={(event) => {
                  setScheduleAt(event.target.value)
                  setScheduleError('')
                }}
                className="mt-2 w-full rounded-lg border border-line bg-bg px-3 py-2 text-ink outline-none focus:border-accent"
                autoFocus
              />
            </label>
            {scheduleError && <div className="mt-2 text-sm text-status-danger">{scheduleError}</div>}
            <div className="mt-5 flex justify-end gap-2">
              <button
                type="button"
                className="ga-btn"
                disabled={scheduleSaving}
                onClick={requestCloseSchedule}
              >取消</button>
              <button
                type="button"
                className="ga-btn-primary"
                disabled={scheduleSaving || !scheduleAt}
                onClick={() => { void saveSchedule() }}
              >{scheduleSaving ? '保存中…' : '确认定时'}</button>
            </div>
          </ModalOverlay>
        )}
      </PageShell>
    </FileLinkContext.Provider>
  )
}

function toLocalDateTimeValue(date: Date): string {
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function projectDisplayName(path: string, fallback: string): string {
  const normalized = path.replace(/[\\/]+$/, '')
  const leaf = normalized.split(/[\\/]/).pop()?.trim()
  return leaf || fallback
}
