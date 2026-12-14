// Centralized HTTP + WS client. Browser/server and Vite proxy modes keep
// relative same-origin paths; packaged Tauri injects the owned sidecar's
// random loopback origins before this module is evaluated.
import type {
  AgentStatus,
  AutonomousReportDetailResponse,
  AutonomousReportListResponse,
  AutonomousRunListResponse,
  BtwResp,
  ChatRetryConfig,
  ConductorChatMessage,
  ConductorChatListResponse,
  ConductorActivityListResponse,
  ConductorLifecycleResponse,
  ConductorStatus,
  ConductorSubagentActionResponse,
  ConductorSubagentListResponse,
  ConductorWorkflowListResponse,
  TokenStatsResponse,
  ServicePanelResponse,
  ConductorSubagent,
  Conversation,
  ConversationDeleteResponse,
  ConversationImportResponse,
  ConversationListResponse,
  ConversationSource,
  ConversationSummaryDetail,
  ConversationUpdateResponse,
  LLMInfo,
  MemoryTextResponse,
  MemoryWriteRequest,
  MemoryWriteResponse,
  MessageProcessResponse,
  MyKeyBackupListResponse,
  MyKeyData,
  MyKeyMutation,
  MyKeyOpenResponse,
  MyKeySession,
  MyKeySessionTestResult,
  MyKeySyncConfig,
  MyKeySyncKeyStatus,
  MyKeySyncResult,
  MyKeyWriteResult,
  DownloadProxyConfig,
  ProjectItem,
  RevealFileResponse,
  ResolveFileResponse,
  Schedule,
  ScheduleListResponse,
  ScheduleMutationResponse,
  ScheduleTriggerResponse,
  ScheduleType,
  ScheduledChat,
  ScheduledChatListResponse,
  SessionMessagesResponse,
  SessionRuntime,
  TaskActionListResponse,
  TaskRunListResponse,
  TaskRunResultResponse,
  TaskSchedule,
  TaskScheduleListResponse,
  TaskMutationResponse,
  TaskTriggerResponse,
  TaskScheduleType,
  SetupStatus,
  SOPDetailResponse,
  SOPListResponse,
  SkillDetailResponse,
  SkillListResponse,
  UploadResult,
} from './types'
import type { components as GeneratedApiComponents } from './generated/schema'
import { getRuntimeConfig, resolveApiUrl } from '@/runtime/runtimeConfig'

export { ChatSocket } from '@/runtime/chatSocket'

export interface SessionMessagePageOptions {
  view?: 'desktop' | 'summary'
  before?: number
  start?: number
  limit?: number
  maxChars?: number
  /** Real human↔assistant turns per page (takes precedence over limit). */
  turns?: number
  includeOutline?: boolean
  signal?: AbortSignal
}

export interface ConversationSummaryPageOptions {
  mode?: 'round' | 'flat'
  start?: number
  before?: number
  limit?: number
  turns?: number
  includeOutline?: boolean
  signal?: AbortSignal
}

export class HttpError extends Error {
  status: number
  body: any
  code: 'http_error'
  constructor(status: number, body: any, message?: string) {
    super(message ?? (typeof body === 'string' ? body : JSON.stringify(body)))
    this.name = 'HttpError'
    this.code = 'http_error'
    this.status = status
    this.body = body
  }
}

export class HttpTimeoutError extends Error {
  code = 'timeout' as const
  constructor(path: string, timeoutMs: number) {
    super(`Request timed out after ${timeoutMs}ms: ${path}`)
    this.name = 'HttpTimeoutError'
  }
}

export const DEFAULT_HTTP_TIMEOUT_MS = 30_000
export const MYKEY_SYNC_HTTP_TIMEOUT_MS = 240_000

type HttpOptions = RequestInit & {
  timeoutMs?: number
  query?: URLSearchParams
}
export type ApiComponents = GeneratedApiComponents
type GeneratedHubSession = ApiComponents['schemas']['HubSession'] & { theme_task?: import('./types').ThemeTaskConfig | null }
type NavigationPreferences = ApiComponents['schemas']['NavPreferencesResp']
type UiSettings = ApiComponents['schemas']['UiSettingsResp']
type SessionList = Omit<ApiComponents['schemas']['SessionListResp'], 'items'> & { items: GeneratedHubSession[] }
type AbortSource = 'timeout' | 'external' | null
export type ConductorSubagentModelPolicy = 'follow_main' | 'default' | 'locked'
export interface ConductorModelSettings {
  llmIndex?: number | null
  subagentLlmIndex?: number | null
  subagentModelPolicy?: ConductorSubagentModelPolicy
}
export type ConductorActionVersion = {
  expected_boot_id?: string
  expected_generation?: number
  expected_command_revision?: number
}

function requestAbortContext(externalSignal: AbortSignal | null | undefined, timeoutMs: number) {
  const controller = new AbortController()
  let source: AbortSource = null
  const abort = (nextSource: Exclude<AbortSource, null>) => {
    if (controller.signal.aborted) return
    source = nextSource
    controller.abort()
  }
  const timeout = window.setTimeout(() => abort('timeout'), timeoutMs)
  const abortFromExternal = () => abort('external')
  if (externalSignal?.aborted) abortFromExternal()
  else externalSignal?.addEventListener('abort', abortFromExternal, { once: true })

  return {
    signal: controller.signal,
    source: () => source,
    cleanup: () => {
      window.clearTimeout(timeout)
      externalSignal?.removeEventListener('abort', abortFromExternal)
    },
  }
}

/** One id per logical mutating call; the conductor boundary replays it. */
function newOperationId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `op-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
}

async function http<T>(method: string, path: string, body?: unknown, init?: HttpOptions): Promise<T> {
  const { timeoutMs = DEFAULT_HTTP_TIMEOUT_MS, signal: externalSignal, query, ...requestInit } = init ?? {}
  const abortContext = requestAbortContext(externalSignal, timeoutMs)
  const queryString = query?.toString()
  const requestPath = queryString
    ? `${path}${path.includes('?') ? '&' : '?'}${queryString}`
    : path

  const { instanceToken } = getRuntimeConfig()
  const baseHeaders: Record<string, string> = {}
  if (body) baseHeaders['Content-Type'] = 'application/json'
  if (instanceToken) baseHeaders['X-GA-Hub-Instance'] = instanceToken
  const mergedHeaders = requestInit.headers
    ? { ...baseHeaders, ...(requestInit.headers as Record<string, string>) }
    : (Object.keys(baseHeaders).length > 0 ? baseHeaders : undefined)

  try {
    const res = await fetch(resolveApiUrl(requestPath), {
      method,
      body: body ? JSON.stringify(body) : undefined,
      ...requestInit,
      headers: mergedHeaders,
      signal: abortContext.signal,
    })
    if (!res.ok) {
      let msg: any = null
      if (typeof res.text === 'function') {
        msg = await res.text()
        try { msg = JSON.parse(msg) } catch { }
      } else if (typeof res.json === 'function') {
        msg = await res.json().catch(() => null)
      }
      throw new HttpError(res.status, msg)
    }
    if (res.status === 204) return undefined as unknown as T
    const ct = res.headers?.get?.('content-type') || ''
    // Keep the abort signal and deadline active until the response body is read.
    if (ct.includes('application/json') || (!ct && typeof res.json === 'function' && typeof res.text !== 'function')) {
      return (await res.json()) as T
    }
    return (await res.text()) as unknown as T
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      if (abortContext.source() === 'external') throw error
      if (abortContext.source() === 'timeout') throw new HttpTimeoutError(requestPath, timeoutMs)
    }
    if (error instanceof TypeError) {
      const networkError = new Error(`Network request failed: ${requestPath}`)
      networkError.name = 'NetworkError'
        ; (networkError as Error & { code: string }).code = 'network_error'
      throw networkError
    }
    throw error
  } finally {
    abortContext.cleanup()
  }
}

type ConductorOperation = ApiComponents['schemas']['ConductorOperationResp']
type PendingConductorOperation = { id: string; body: Record<string, unknown> }
const pendingConductorOperations = new Map<string, PendingConductorOperation>()
const pendingOperationStorageKey = 'conductor.pendingOperations.v1'

function persistConductorOperations() {
  try {
    sessionStorage.setItem(pendingOperationStorageKey, JSON.stringify([...pendingConductorOperations]))
  } catch { /* In-memory identities still cover retries when storage is unavailable. */ }
}

async function conductorWrite<T>(path: string, body: Record<string, unknown>, init?: HttpOptions): Promise<T> {
  try {
    const saved: unknown = JSON.parse(sessionStorage.getItem(pendingOperationStorageKey) || '[]')
    if (Array.isArray(saved)) {
      for (const entry of saved) {
        if (Array.isArray(entry) && typeof entry[0] === 'string') {
          const value = entry[1]
          if (value && typeof value.id === 'string' && value.body && typeof value.body === 'object') {
            pendingConductorOperations.set(entry[0], value)
          } else if (typeof value === 'string') {
            const [, originalBody] = JSON.parse(entry[0])
            if (originalBody && typeof originalBody === 'object') {
              pendingConductorOperations.set(entry[0], { id: value, body: originalBody })
            }
          }
        }
      }
    }
  } catch { /* Storage is optional; invalid data cannot supply an operation id. */ }
  // Snapshot updates must not change an unconfirmed command's identity or guards.
  const intent = Object.fromEntries(Object.entries(body).filter(([key]) => !key.startsWith('expected_')))
  const key = JSON.stringify([resolveApiUrl(path), intent])
  const pending = pendingConductorOperations.get(key) || { id: newOperationId(), body }
  const operationId = pending.id
  pendingConductorOperations.set(key, pending)
  persistConductorOperations()
  const complete = (result: T) => {
    pendingConductorOperations.delete(key)
    persistConductorOperations()
    return result
  }
  try {
    return complete(await http<T>('POST', path, { ...pending.body, operation_id: operationId }, init))
  } catch (error) {
    const detail = error instanceof HttpError ? error.body?.detail ?? error.body : undefined
    const uncertain = !(error instanceof HttpError) || error.status >= 500
      || ['operation_in_progress', 'operation_unknown', 'recovery_pending'].includes(detail?.error)
      || detail?.operation_state === 'unknown'
    if (uncertain) {
      try {
        const receipt = await http<ConductorOperation>('GET', `/api/conductor/operations/${encodeURIComponent(operationId)}`)
        if (receipt.state === 'succeeded' && receipt.result) return complete(receipt.result as T)
        if (receipt.state === 'rejected') complete(undefined as T)
      } catch { /* Keep the original id and original error for the next retry. */ }
    } else {
      complete(undefined as T)
    }
    throw error
  }
}

export const api = {
  // ── setup (always available, even in setup mode) ────
  setupStatus: () => http<SetupStatus>('GET', '/api/setup/status'),
  setupValidate: (ga_root: string) =>
    http<{ valid: boolean; resolved: string }>('POST', '/api/setup/validate', { ga_root }),
  setupSave: (ga_root: string, python_path?: string) =>
    http<{ ok: boolean; ga_root: string; python_path: string | null; resolved_python: string | null; resolved_python_source: string; restart_required: boolean }>(
      'POST',
      '/api/setup/save',
      { ga_root, python_path },
    ),

  // ── persistent UI preferences ────────────────────────
  navigationPreferences: () =>
    http<NavigationPreferences>('GET', '/api/preferences/navigation'),
  saveNavigationPreferences: (preferences: Array<{ id: string; visible: boolean }>) =>
    http<NavigationPreferences>(
      'PUT',
      '/api/preferences/navigation',
      { preferences },
    ),
  uiPreferences: () =>
    http<UiSettings>('GET', '/api/preferences/ui'),
  saveUiPreferences: (settings: Record<string, string | null>) =>
    http<UiSettings>('PUT', '/api/preferences/ui', { settings }),

  // ── agent ────────────────────────────────────────────
  agentStatus: (init?: Pick<RequestInit, 'signal'>) =>
    http<AgentStatus>('GET', '/api/agent/status', undefined, init),
  chatRetryConfig: () => http<ChatRetryConfig>('GET', '/api/agent/chat-retry-config'),
  saveChatRetryConfig: (cfg: ChatRetryConfig) =>
    http<ChatRetryConfig>('PUT', '/api/agent/chat-retry-config', cfg),

  // ── llms ─────────────────────────────────────────────
  llms: () => http<{ llms: LLMInfo[] }>('GET', '/api/llms'),
  switchLLM: (index: number) => http<{ llm_no: number; name: string }>('POST', '/api/llms/switch', { index }),

  // ── mykey.py editor ──────────────────────────────────
  mykey: () => http<MyKeyData>('GET', '/api/mykey'),
  putMyKeyRaw: (raw: string) => http<MyKeyWriteResult>('PUT', '/api/mykey/raw', { raw }),
  mutateMyKey: (mutation: MyKeyMutation) =>
    http<MyKeyWriteResult>('POST', '/api/mykey/mutation', mutation),
  mykeyBackups: () => http<MyKeyBackupListResponse>('GET', '/api/mykey/backups'),
  restoreMyKeyBackup: (name: string) =>
    http<MyKeyWriteResult>('POST', `/api/mykey/backups/${encodeURIComponent(name)}/restore`),
  testMyKeySession: (varName: string) =>
    http<MyKeySessionTestResult>('POST', `/api/mykey/sessions/${encodeURIComponent(varName)}/test`),
  myKeyAutoSync: () => http<import('./types').MyKeyAutoSyncStatus>('GET', '/api/mykey/sync/auto'),
  setMyKeyAutoSync: (enabled: boolean, mode?: 'auto' | 'notify') =>
    http<import('./types').MyKeyAutoSyncStatus>('PUT', '/api/mykey/sync/auto', mode ? { enabled, mode } : { enabled }),
  myKeySyncConfig: () => http<MyKeySyncConfig>('GET', '/api/mykey/sync/config'),
  saveMyKeySyncConfig: (sync_url: string) =>
    http<MyKeySyncConfig>('PUT', '/api/mykey/sync/config', { sync_url }),
  myKeySyncKey: () => http<MyKeySyncKeyStatus>('GET', '/api/mykey/sync/key'),
  saveMyKeySyncKey: (payload: { sync_key?: string; clear?: boolean }) =>
    http<MyKeySyncKeyStatus>('PUT', '/api/mykey/sync/key', payload),
  saveMyKeyWriteKey: (payload: { write_token?: string; clear?: boolean }) =>
    http<MyKeySyncKeyStatus>('PUT', '/api/mykey/sync/write-key', payload),
  myKeySyncStatus: () => http<import('./types').MyKeySyncStatus>(
    'GET', '/api/mykey/sync/status', undefined, { timeoutMs: MYKEY_SYNC_HTTP_TIMEOUT_MS },
  ),
  testMyKeySyncConnection: () => http<import('./types').MyKeySyncTestResult>(
    'POST', '/api/mykey/sync/test', undefined, { timeoutMs: MYKEY_SYNC_HTTP_TIMEOUT_MS },
  ),
  exportMyKeyOnboarding: () => http<{ code: string }>('POST', '/api/mykey/sync/onboarding/export'),
  importMyKeyOnboarding: (code: string) =>
    http<import('./types').MyKeyOnboardingImportResult>('POST', '/api/mykey/sync/onboarding/import', { code }),
  openMyKeyFile: () => http<MyKeyOpenResponse>('POST', '/api/mykey/open'),
  uploadMyKeySync: (payload?: { expected_etag?: string | null; force?: boolean }) => http<MyKeySyncResult>(
    'POST', '/api/mykey/sync/upload', payload ?? {}, { timeoutMs: MYKEY_SYNC_HTTP_TIMEOUT_MS },
  ),
  fetchMyKeySync: () => http<MyKeySyncResult>(
    'POST', '/api/mykey/sync/fetch', undefined, { timeoutMs: MYKEY_SYNC_HTTP_TIMEOUT_MS },
  ),

  // ── conversations ────────────────────────────────────
  conversations: (q?: string, offset = 0, limit = 50, source?: ConversationSource) => {
    const sp = new URLSearchParams()
    if (q) sp.set('q', q)
    if (source) sp.set('source', source)
    sp.set('offset', String(offset))
    sp.set('limit', String(limit))
    return http<ConversationListResponse>(
      'GET', `/api/conversations?${sp}`)
  },
  conversation: (id: string) => http<Conversation>('GET', `/api/conversations/${encodeURIComponent(id)}`),
  conversationSummary: (id: string, options: ConversationSummaryPageOptions = {}) => {
    const query = new URLSearchParams()
    if (options.mode !== undefined) query.set('mode', options.mode)
    if (options.start !== undefined) query.set('start', String(options.start))
    if (options.before !== undefined) query.set('before', String(options.before))
    if (options.limit !== undefined) query.set('limit', String(options.limit))
    if (options.turns !== undefined) query.set('turns', String(options.turns))
    if (options.includeOutline !== undefined) query.set('include_outline', String(options.includeOutline))
    return http<ConversationSummaryDetail>(
      'GET',
      `/api/conversations/${encodeURIComponent(id)}/summary`,
      undefined,
      { signal: options.signal, query },
    )
  },
  conversationProcess: (id: string, ordinal: number, signal?: AbortSignal) => {
    const query = new URLSearchParams({ ordinal: String(ordinal) })
    return http<MessageProcessResponse>(
      'GET',
      `/api/conversations/${encodeURIComponent(id)}/process`,
      undefined,
      { signal, query },
    )
  },
  updateConversation: (id: string, title: string) =>
    http<ConversationUpdateResponse>('PATCH', `/api/conversations/${encodeURIComponent(id)}`, { title }),
  deleteConversation: (id: string) =>
    http<ConversationDeleteResponse>('DELETE', `/api/conversations/${encodeURIComponent(id)}`),
  exportConversation: (id: string, format: 'md' | 'json') =>
    resolveApiUrl(`/api/conversations/${encodeURIComponent(id)}/export?format=${format}`),
  // Mint a session that owns a cleaned copy of the archive (source read-only).
  // Conflicts carry a `code` (archive_already_bound / archive_not_importable)
  // the history page maps to its own message.
  importConversation: (id: string) =>
    http<ConversationImportResponse>('POST', `/api/conversations/${encodeURIComponent(id)}/import`),

  // ── memory ───────────────────────────────────────────
  globalMem: () => http<MemoryTextResponse>('GET', '/api/memory/global'),
  setGlobalMem: (body: MemoryWriteRequest) => http<MemoryWriteResponse>('PUT', '/api/memory/global', body),
  insight: () => http<MemoryTextResponse>('GET', '/api/memory/insight'),
  setInsight: (body: MemoryWriteRequest) => http<MemoryWriteResponse>('PUT', '/api/memory/insight', body),
  sops: () => http<SOPListResponse>('GET', '/api/memory/sops'),
  sop: (name: string) => http<SOPDetailResponse>('GET', `/api/memory/sops/${encodeURIComponent(name)}`),
  setSop: (name: string, body: MemoryWriteRequest) =>
    http<MemoryWriteResponse>('PUT', `/api/memory/sops/${encodeURIComponent(name)}`, body),

  skills: (limit = 200) => http<SkillListResponse>('GET', `/api/memory/skills?limit=${limit}`),
  skill: (path: string) => http<SkillDetailResponse>('GET', `/api/memory/skills/read?path=${encodeURIComponent(path)}`),

  // ── autonomous ───────────────────────────────────────
  schedules: () => http<ScheduleListResponse>('GET', '/api/autonomous/schedules'),
  upsertSchedule: (s: Partial<Schedule> & { type: ScheduleType }) =>
    http<Schedule>('POST', '/api/autonomous/schedules', s),
  deleteSchedule: (id: string) => http<ScheduleMutationResponse>('DELETE', `/api/autonomous/schedules/${id}`),
  triggerSchedule: (id: string) => http<ScheduleTriggerResponse>('POST', `/api/autonomous/schedules/${id}/trigger`),
  runs: (limit = 100) => http<AutonomousRunListResponse>('GET', `/api/autonomous/runs?limit=${limit}`),
  reports: () => http<AutonomousReportListResponse>('GET', '/api/autonomous/reports'),
  report: (name: string) => http<AutonomousReportDetailResponse>('GET', `/api/autonomous/reports/${encodeURIComponent(name)}`),

  // ── scheduled tasks ──────────────────────────────────
  coreContractHealth: () => http<{ ok: boolean; status?: string }>('GET', '/api/health/core-contract'),
  taskActions: () => http<TaskActionListResponse>('GET', '/api/tasks/actions'),
  taskSchedules: () => http<TaskScheduleListResponse>('GET', '/api/tasks/schedules'),
  upsertTaskSchedule: (s: Partial<TaskSchedule> & { type: TaskScheduleType }) =>
    http<TaskSchedule>('POST', '/api/tasks/schedules', s),
  deleteTaskSchedule: (id: string) => http<TaskMutationResponse>('DELETE', `/api/tasks/schedules/${id}`),
  triggerTaskSchedule: (id: string) => http<TaskTriggerResponse>('POST', `/api/tasks/schedules/${id}/trigger`),
  taskRuns: (limit = 100, taskId?: string) => http<TaskRunListResponse>('GET', `/api/tasks/runs?limit=${limit}${taskId ? `&task_id=${encodeURIComponent(taskId)}` : ''}`),
  cancelTaskRun: (id: string) => http<TaskMutationResponse>('POST', `/api/tasks/runs/${encodeURIComponent(id)}/cancel`),
  taskRunResult: (id: string) => http<TaskRunResultResponse>('GET', `/api/tasks/runs/${encodeURIComponent(id)}/result`),

  // ── upload ───────────────────────────────────────────
  upload: async (file: File, init?: Pick<HttpOptions, 'signal' | 'timeoutMs'>): Promise<UploadResult> => {
    const fd = new FormData()
    fd.append('file', file)
    const { timeoutMs = DEFAULT_HTTP_TIMEOUT_MS, signal: externalSignal } = init ?? {}
    const abortContext = requestAbortContext(externalSignal, timeoutMs)
    try {
      const res = await fetch(resolveApiUrl('/api/upload'), { method: 'POST', body: fd, signal: abortContext.signal })
      if (!res.ok) throw new HttpError(res.status, await res.text())
      const result = await res.json() as UploadResult
      return { ...result, url: resolveApiUrl(result.url) }
    } catch (error) {
      if (error instanceof DOMException && error.name === 'AbortError') {
        if (abortContext.source() === 'external') throw error
        if (abortContext.source() === 'timeout') throw new HttpTimeoutError('/api/upload', timeoutMs)
      }
      if (error instanceof TypeError) {
        const networkError = new Error('Network request failed: /api/upload')
        networkError.name = 'NetworkError'
          ; (networkError as Error & { code: string }).code = 'network_error'
        throw networkError
      }
      throw error
    } finally {
      abortContext.cleanup()
    }
  },
  fileUrlByPath: (absPath: string) =>
    resolveApiUrl(`/api/files-by-path?path=${encodeURIComponent(absPath)}`),
  revealFile: (path: string, mode: 'open' | 'folder' | 'parent' = 'open', sessionId?: string) =>
    http<RevealFileResponse>('POST', '/api/files/reveal', { path, mode, session_id: sessionId }),
  resolveFile: (path: string, sessionId?: string, engine?: 'chat' | 'anti') =>
    http<ResolveFileResponse>('POST', '/api/files/resolve', { path, session_id: sessionId, engine }),


  // ── conductor ────────────────────────────────────────
  conductorChat: (last = 50) => http<ConductorChatListResponse>('GET', `/api/conductor/chat?last=${last}`),
  conductorSendChat: (
    msg: string,
    role: 'user' | 'assistant' = 'user',
    models: ConductorModelSettings = {},
    // Continuity: when set to the request id of an open workflow, the hub
    // appends to that workflow instead of admitting a new task. Undefined or
    // unknown ids keep the legacy fresh-admission behavior.
    requestId?: string,
    antiProject?: string,
  ) =>
    // Cold-starting gahub_app can legitimately take longer than the generic
    // 30s request budget. The server cannot cancel admission after a client
    // timeout, so avoid presenting a still-running request as a clean failure.
    conductorWrite<ConductorChatMessage>('/api/conductor/chat', {
      msg,
      role,
      ...(requestId ? { request_id: requestId } : {}),
      ...(antiProject ? { anti_project: antiProject } : {}),
      llm_index: models.llmIndex,
      subagent_llm_index: models.subagentLlmIndex,
      subagent_model_policy: models.subagentModelPolicy,
    }, { timeoutMs: 120_000 }),
  conductorSubagents: () => http<ConductorSubagentListResponse>('GET', '/api/conductor/subagent'),
  // Durable 动态 timeline for one task. The tab used to be a live-only SSE
  // projection, so a task reopened from history showed nothing; this is the
  // read that survives a reload. `beforeMs` pages backwards for scroll-up.
  conductorActivity: (requestId: string, opts: { limit?: number; beforeMs?: number } = {}) => {
    const limit = opts.limit ?? 200
    const before = typeof opts.beforeMs === 'number' ? `&before_ms=${opts.beforeMs}` : ''
    return http<ConductorActivityListResponse>(
      'GET',
      `/api/conductor/activity?request_id=${encodeURIComponent(requestId)}&limit=${limit}${before}`,
    )
  },
  // The history bar lists every retained task, so pull the route's full
  // window instead of the server's 20-item default.
  conductorWorkflows: () => http<ConductorWorkflowListResponse>('GET', '/api/conductor/workflow?last=100'),
  conductorDeleteWorkflow: (requestId: string) =>
    http<{ ok: boolean; request_id: string }>('DELETE', `/api/conductor/workflow/${requestId}`),
  conductorSubagent: (sid: string, max_len = 5000) => http<ConductorSubagent>('GET', `/api/conductor/subagent/${sid}?max_len=${max_len}`),
  conductorSubagentAction: (
    sid: string,
    action: 'keyinfo' | 'input' | 'reply' | 'append' | 'message' | 'msg' | 'accept' | 'rework' | 'abort' | 'stop',
    msg: string,
    llm_index?: number | null,
    models: ConductorModelSettings = {},
    force = false,
    expected: ConductorActionVersion = {},
  ) =>
    conductorWrite<ConductorSubagentActionResponse>(`/api/conductor/subagent/${sid}`, {
      action,
      msg,
      llm_index,
      conductor_llm_index: models.llmIndex,
      subagent_llm_index: models.subagentLlmIndex,
      subagent_model_policy: models.subagentModelPolicy,
      force,
      ...expected,
    }),
  conductorOperation: (operationId: string) =>
    http<ConductorOperation>('GET', `/api/conductor/operations/${encodeURIComponent(operationId)}`),
  tokenStats: () => http<TokenStatsResponse>('GET', '/api/tokens/stats'),
  servicePanel: () => http<ServicePanelResponse>('GET', '/api/services/panel'),
  conductorStatus: () => http<ConductorStatus>('GET', '/api/conductor/status'),
  conductorSettings: (autoAccept: boolean) =>
    http<ConductorStatus>('POST', '/api/conductor/settings', { auto_accept: autoAccept }),
  conductorStart: (models: ConductorModelSettings = {}) =>
    http<ConductorLifecycleResponse>('POST', '/api/conductor/start', {
      llm_index: models.llmIndex,
      subagent_llm_index: models.subagentLlmIndex,
      subagent_model_policy: models.subagentModelPolicy,
    }),
  conductorResumeWorkflow: (requestId: string) =>
    http<ConductorLifecycleResponse>('POST', `/api/conductor/workflow/${encodeURIComponent(requestId)}/resume`),
  sessions: () => http<SessionList>('GET', '/api/sessions'),
  themeConfig: (id: string, theme_task: import('./types').ThemeTaskConfig | null, title?: string) => http<GeneratedHubSession>('PATCH', `/api/sessions/${encodeURIComponent(id)}`, { theme_task, ...(title === undefined ? {} : { title }) }),
  themeRun: (id: string) => http<{ run: import('./types').ThemeRun | null }>('GET', `/api/sessions/${encodeURIComponent(id)}/theme-run`),
  startThemeRun: (id: string, text: string) => http<SessionRuntime>('POST', `/api/sessions/${encodeURIComponent(id)}/theme-run`, { text }),
  createSession: (req: Partial<ApiComponents['schemas']['SessionCreate']> = {}) =>
    http<GeneratedHubSession>('POST', '/api/sessions', req),
  updateSession: (id: string, changes: { title?: string; llm_key?: string | null }) =>
    http<GeneratedHubSession>('PATCH', `/api/sessions/${encodeURIComponent(id)}`, changes),
  deleteSession: (id: string) =>
    http<void>('DELETE', `/api/sessions/${encodeURIComponent(id)}`),
  projects: () => http<{ total: number; items: ProjectItem[] }>('GET', '/api/projects'),
  createProject: (path: string, display_name?: string) =>
    http<ProjectItem>('POST', '/api/projects', { path, display_name }),
  deleteProject: (name: string) =>
    http<void>('DELETE', `/api/projects/${encodeURIComponent(name)}`),
  bindProject: (id: string, name: string, path: string) =>
    http<GeneratedHubSession>('PUT', `/api/sessions/${encodeURIComponent(id)}/project`, { name, path }),
  unbindProject: (id: string) =>
    http<GeneratedHubSession>('DELETE', `/api/sessions/${encodeURIComponent(id)}/project`),
  sessionRun: (id: string, text: string, images: string[] = [], attachments: { path: string; name: string; source?: 'local_ref' | 'managed_upload'; size: number }[] = []) =>
    http<SessionRuntime>('POST', `/api/sessions/${encodeURIComponent(id)}/runs`, { text, images, attachments }),
  sessionRuntime: (id: string) =>
    http<SessionRuntime>('GET', `/api/sessions/${encodeURIComponent(id)}/runtime`),
  sessionRuntimes: () =>
    http<Record<string, SessionRuntime>>('GET', '/api/session-runtimes'),
  getSessionMessages: (id: string, options: SessionMessagePageOptions = {}) => {
    const query = new URLSearchParams()
    if (options.view !== undefined) query.set('view', options.view)
    if (options.before !== undefined) query.set('before', String(options.before))
    if (options.start !== undefined) query.set('start', String(options.start))
    if (options.limit !== undefined) query.set('limit', String(options.limit))
    if (options.maxChars !== undefined) query.set('max_chars', String(options.maxChars))
    if (options.turns !== undefined) query.set('turns', String(options.turns))
    if (options.includeOutline !== undefined) query.set('include_outline', String(options.includeOutline))
    return http<SessionMessagesResponse>(
      'GET',
      `/api/sessions/${encodeURIComponent(id)}/messages`,
      undefined,
      { signal: options.signal, query },
    )
  },
  getSessionMessageProcess: (id: string, ordinal: number, signal?: AbortSignal) =>
    http<MessageProcessResponse>(
      'GET',
      `/api/sessions/${encodeURIComponent(id)}/messages/${ordinal}/process`,
      undefined,
      { signal },
    ),
  sessionBtw: (id: string, text: string) =>
    http<BtwResp>('POST', `/api/sessions/${encodeURIComponent(id)}/btw`, { text }),
  rewindSession: (id: string, req: { sid?: string; n?: number }) =>
    http<{ removed_sids: string[]; kept: number; history_lines: number }>(
      'POST',
      `/api/sessions/${encodeURIComponent(id)}/rewind`,
      req,
    ),
  updateSessionModel: (id: string, llm_key: string | null) =>
    http<GeneratedHubSession>(
      'PUT',
      `/api/sessions/${encodeURIComponent(id)}/model`,
      { llm_key },
    ),
  abortSession: (id: string) =>
    http<SessionRuntime>('POST', `/api/sessions/${encodeURIComponent(id)}/abort`),
  scheduledChats: (id: string) =>
    http<ScheduledChatListResponse>('GET', `/api/sessions/${encodeURIComponent(id)}/scheduled-chats`),
  createScheduledChat: (id: string, text: string, images: string[], scheduled_for: number, attachments: { path: string; name: string; source?: 'local_ref' | 'managed_upload'; size: number }[] = []) =>
    http<ScheduledChat>('POST', `/api/sessions/${encodeURIComponent(id)}/scheduled-chats`, {
      text,
      images,
      scheduled_for,
      attachments,
    }),
  cancelScheduledChat: (id: string, taskId: string) =>
    http<void>('DELETE', `/api/sessions/${encodeURIComponent(id)}/scheduled-chats/${encodeURIComponent(taskId)}`),

  conductorStop: () => http<ConductorLifecycleResponse>('POST', '/api/conductor/stop'),
}

// Local-only Nova settings. Never persist account passwords or cloud cookies.
export type NovaStatus = ApiComponents['schemas']['NovaStatusResp']
export interface NovaAccountInput {
  username: string
  password: string
  name: string
  invite?: string
  confirm: boolean
}
export const novaApi = {
  status: () => http<NovaStatus>('GET', '/nova/status', undefined, { cache: 'no-store' }),
  action: async (action: 'associate' | 'revoke' | 'reconnect' | 'pause' | 'resume', body?: NovaAccountInput) => {
    const state = await http<NovaStatus>('GET', '/nova/settings', undefined, { cache: 'no-store' })
    if (!state.local_token) throw new Error('本机授权令牌不可用')
    const options = {
      timeoutMs: 120000,
      headers: { 'Content-Type': 'application/json', 'X-Nova-Local': state.local_token },
    }
    if (action === 'associate') return http<NovaStatus>('POST', '/nova/associate', body ?? {}, options)
    if (action === 'revoke') return http<NovaStatus>('POST', '/nova/revoke', body ?? {}, options)
    if (action === 'pause') return http<NovaStatus>('POST', '/nova/pause', {}, options)
    if (action === 'resume') return http<NovaStatus>('POST', '/nova/resume', {}, options)
    return http<NovaStatus>('POST', '/nova/reconnect', {}, options)
  },
}

export type UpdatePlan = ApiComponents['schemas']['UpdatePlanResp']
export type UpdateDownload = ApiComponents['schemas']['UpdateDownloadResp']
export type UpdateStatus = ApiComponents['schemas']['UpdateStatusResp']
export type UpdateRelease = ApiComponents['schemas']['UpdateReleaseResp']
export const updateApi = {
  release: () => http<UpdateRelease>('GET', '/api/updates/release', undefined, { timeoutMs: 90000 }),
  download: () => http<UpdateDownload>('POST', '/api/updates/release/download', {}, { timeoutMs: 15000 }),
  status: () => http<UpdateStatus>('GET', '/api/updates'),
  prepare: (archive: string, sha256: string, trusted: boolean) =>
    http<UpdatePlan>('POST', '/api/updates/prepare', {
      archive, sha256, trusted_source_confirmed: trusted,
    }, { timeoutMs: 180000 }),
  apply: (id: string) => http<UpdatePlan>('POST', '/api/updates/apply', { id }),
  cancel: (id: string) => http<UpdatePlan>('POST', '/api/updates/cancel', { id }),
  proxy: () => http<DownloadProxyConfig>('GET', '/api/updates/proxy'),
  saveProxy: (proxy: string) => http<DownloadProxyConfig>('PUT', '/api/updates/proxy', { proxy }),
}

export type FontSettings = ApiComponents['schemas']['FontSettingsResp']
export type FontPackInfo = ApiComponents['schemas']['FontPackInfoResp']
export type FontPackManifest = ApiComponents['schemas']['FontPackManifestResp']

export type FontRole = 'cjk' | 'latin' | 'mono'

export type FontPreferencePatch = {
  bold_style?: 'restrained' | 'standard'
  body_weight?: number
  bold_weight?: number
  ui_font_pack?: string
}

export const fontApi = {
  settings: () => http<FontSettings>('GET', '/api/appearance/fonts'),
  download: (packId: string) => http<FontSettings>('POST', '/api/appearance/fonts/download', { pack_id: packId }),
  downloadAll: (role?: FontRole) =>
    http<FontSettings>('POST', '/api/appearance/fonts/download-all', role ? { role } : {}),
  activate: (packId: string, role?: FontRole) =>
    http<FontSettings>('POST', '/api/appearance/fonts/activate', role ? { pack_id: packId, role } : { pack_id: packId }),
  updatePreferences: (patch: FontPreferencePatch | 'restrained' | 'standard') => {
    const body = typeof patch === 'string' ? { bold_style: patch } : patch
    return http<FontSettings>('PUT', '/api/appearance/fonts/preferences', body)
  },
  deletePack: (packId: string) => http<FontSettings>('DELETE', `/api/appearance/fonts/${encodeURIComponent(packId)}`),
  manifest: (packId: string) => http<FontPackManifest>('GET', `/api/appearance/fonts/packs/${encodeURIComponent(packId)}/manifest`),
  previewManifest: (packId: string) =>
    http<FontPackManifest>('GET', `/api/appearance/fonts/packs/${encodeURIComponent(packId)}/preview-manifest`),
  importFile: async (file: File, role: FontRole = 'cjk'): Promise<FontSettings> => {
    const fd = new FormData()
    fd.append('file', file)
    const abortContext = requestAbortContext(undefined, 60_000)
    try {
      const res = await fetch(resolveApiUrl(`/api/appearance/fonts/import?role=${encodeURIComponent(role)}`), {
        method: 'POST',
        body: fd,
        signal: abortContext.signal,
      })
      if (!res.ok) throw new HttpError(res.status, await res.text())
      return await res.json() as FontSettings
    } finally {
      abortContext.cleanup()
    }
  },
}

export type AntiDaemonStatus = ApiComponents['schemas']['AntiDaemonStatus']
export type AgyAcpCandidate = ApiComponents['schemas']['AgyAcpCandidate']
export type AgyAcpConfig = ApiComponents['schemas']['AgyAcpConfigResp']
export type AgyAcpDiscoverResponse = ApiComponents['schemas']['AgyAcpDiscoverResp']
export type AntiSession = ApiComponents['schemas']['AntiSessionResp']
export type AntiRun = ApiComponents['schemas']['AntiRunResp']
export type AntiRunOutlineItem = ApiComponents['schemas']['AntiRunOutlineItem']
export type AntiRunsWindow = ApiComponents['schemas']['AntiRunsWindowResp']
export type AntiApprovalPrompt = ApiComponents['schemas']['AntiApprovalPrompt']
export type AntiStep = ApiComponents['schemas']['AntiStep']
export type AntiModels = ApiComponents['schemas']['AntiModelList']
export type AntiModelsConfig = ApiComponents['schemas']['AntiModelsConfigResp']
export type AntiModelsConfigPatch = ApiComponents['schemas']['AntiModelsConfigPatch']
export type AntiCommandItem = ApiComponents['schemas']['AntiCommandItem']
export type AntiCommandList = ApiComponents['schemas']['AntiCommandList']
export type AntiRunUsage = ApiComponents['schemas']['AntiRunUsage']
export type AntiRunModelUsage = ApiComponents['schemas']['AntiRunModelUsage']
export type AntiRunActualModelUsage = ApiComponents['schemas']['AntiRunActualModelUsage']
export type AntiAccountUsage = ApiComponents['schemas']['AntiAccountUsage']
export type AntiQuotaPool = ApiComponents['schemas']['AntiQuotaPool']
export type AntiUsageStats = ApiComponents['schemas']['AntiUsageStats']
export type AntiUsageModelBreakdown = ApiComponents['schemas']['AntiUsageModelBreakdown']
export type AntiModelPricingOverride = ApiComponents['schemas']['AntiModelPricingOverride']
export type AntiDaemonLogs = ApiComponents['schemas']['AntiDaemonLogsResp']
export type AntiSubagentItem = ApiComponents['schemas']['AntiSubagentItem']
export type AntiTaskStep = ApiComponents['schemas']['AntiTaskStep']
export type AntiArtifactItem = ApiComponents['schemas']['AntiArtifactItem']
export type AntiArtifactContent = ApiComponents['schemas']['AntiArtifactContentResp']
export type AntiPermissionAllowlist = ApiComponents['schemas']['AntiPermissionAllowlistResp']
export type AntiWorkerItem = ApiComponents['schemas']['AntiWorkerItem']
export type AntiWorkerList = ApiComponents['schemas']['AntiWorkerList']
export type AgyProfile = ApiComponents['schemas']['AgyProfile']
export type AgyProfileUsageSnapshot = ApiComponents['schemas']['AgyProfileUsageSnapshot']
export type AgyProfiles = ApiComponents['schemas']['AgyProfiles']
export type AgyOrchestratorSettings = ApiComponents['schemas']['AgyOrchestratorSettings']
export type AntiOrchestratorPreset = ApiComponents['schemas']['AntiOrchestratorPreset']
export type AgyCodeLoginState = ApiComponents['schemas']['AgyCodeLoginState']
export type AntiAttachmentRef = ApiComponents['schemas']['AttachmentRef']
export type AntiQueuedPromptItem = ApiComponents['schemas']['AntiQueuedPromptItem']
export type AntiQueueState = ApiComponents['schemas']['AntiQueueStateResp']
export type AntiQueuePromoteResponse = ApiComponents['schemas']['AntiQueuePromoteResp']
export type AntiMode = 'plan' | 'accept-edits'
export type AntiPermissionMode = 'approval-required' | 'auto-accept-edits' | 'full-access'
export type AntiThoughtTranslateMode = 'summary' | 'bilingual' | 'ticker' | 'progress'
export type AntiProgressTranslateResponse = ApiComponents['schemas']['AntiProgressTranslateResp']
export type AntiThoughtTranslateStreamEvent =
  | { type: 'delta'; delta: string }
  | { type: 'paragraph_delta'; index: number; delta: string }
  | { type: 'paragraph_done'; index: number; translation: string }
  | { type: 'done'; mode: 'summary' | 'ticker' | 'progress'; translation: string; cached?: boolean }
  | { type: 'done'; mode: 'bilingual'; paragraphs: string[]; cached?: boolean }
  | { type: 'error'; message: string }
export type AntiSubmission = {
  prompt: string
  operation: string
  model: string
  effort: string
  mode?: AntiMode
  permission_mode?: AntiPermissionMode
  references?: { id: number; path: string }[]
  attachments?: AntiAttachmentRef[]
  orchestrator_planner?: string | null
  orchestrator_executor?: string | null
}
export type AntiQueueEnqueueSubmission = Omit<AntiSubmission, 'operation'>
export type AntiSteerSubmission = {
  prompt: string
  references?: { id: number; path: string }[]
  attachments?: AntiAttachmentRef[]
}

async function antiHttp<T>(method: string, path: string, body?: unknown, init?: HttpOptions): Promise<T> {
  try {
    return await http<T>(method, path, body, init)
  } catch (error) {
    if (error instanceof HttpError) {
      const detail = typeof error.body?.detail === 'string'
        ? error.body.detail
        : `Anti 请求失败 (${error.status})`
      throw new HttpError(error.status, error.body, detail)
    }
    throw error
  }
}

export const antiApi = {
  daemonStatus: (signal?: AbortSignal) =>
    antiHttp<AntiDaemonStatus>('GET', '/api/anti/status', undefined, {
      signal,
      headers: { 'X-GA-Hub-Action': 'verify-anti-auth' },
    }),
  daemonStart: () =>
    antiHttp<AntiDaemonStatus>('POST', '/api/anti/start', undefined, {
      headers: { 'X-GA-Hub-Action': 'start-anti' },
    }),
  daemonStop: (force = false) =>
    antiHttp<AntiDaemonStatus>('POST', force ? '/api/anti/stop?force=true' : '/api/anti/stop', undefined, {
      headers: { 'X-GA-Hub-Action': 'stop-anti' },
    }),
  daemonRestart: (force = false) =>
    antiHttp<AntiDaemonStatus>('POST', force ? '/api/anti/restart?force=true' : '/api/anti/restart', undefined, {
      headers: { 'X-GA-Hub-Action': 'restart-anti' },
    }),
  daemonLogs: (lines = 80, signal?: AbortSignal) =>
    antiHttp<AntiDaemonLogs>('GET', `/api/anti/logs?lines=${lines}`, undefined, { signal }),
  acpConfig: (signal?: AbortSignal) =>
    antiHttp<AgyAcpConfig>('GET', '/api/anti/acp/config', undefined, { signal }),
  discoverAcp: (autoRecord = false) =>
    antiHttp<AgyAcpDiscoverResponse>('POST', '/api/anti/acp/discover', { auto_record: autoRecord }, {
      headers: { 'X-GA-Hub-Action': 'manage-anti-gateway' },
    }),
  saveAcpConfig: (
    patch: string | {
      agy_path?: string
      auto_compact_override?: string
      compact_idle_minutes?: number
      compact_cold_minutes?: number
      compact_idle_model?: string
      compact_idle_auto?: boolean
      compact_idle_min_tokens?: string
    },
  ) => {
    const body = typeof patch === 'string' ? { agy_path: patch } : patch
    return antiHttp<AgyAcpConfig>('PUT', '/api/anti/acp/config', body, {
      headers: { 'X-GA-Hub-Action': 'manage-anti-gateway' },
    })
  },
  workers: (signal?: AbortSignal) =>
    antiHttp<AntiWorkerList>('GET', '/api/anti/workers', undefined, { signal }),
  profiles: (signal?: AbortSignal) =>
    antiHttp<AgyProfiles>('GET', '/api/anti/profiles', undefined, { signal }),
  switchProfile: (id: string) =>
    antiHttp<AgyProfiles>('POST', `/api/anti/profiles/${encodeURIComponent(id)}/switch`, undefined, {
      headers: { 'X-GA-Hub-Action': 'manage-agy-profiles' },
    }),
  captureProfile: (name: string) =>
    antiHttp<AgyProfile>('POST', '/api/anti/profiles/capture', { name }, {
      headers: { 'X-GA-Hub-Action': 'manage-agy-profiles' },
    }),
  deleteProfile: (id: string) =>
    antiHttp<void>('DELETE', `/api/anti/profiles/${encodeURIComponent(id)}`, undefined, {
      headers: { 'X-GA-Hub-Action': 'manage-agy-profiles' },
    }),
  clearProfileCredentials: (id: string) =>
    antiHttp<AgyProfile>('POST', `/api/anti/profiles/${encodeURIComponent(id)}/logout`, undefined, {
      headers: { 'X-GA-Hub-Action': 'manage-agy-profiles' },
    }),
  accountUsage: (profileId?: string) =>
    antiHttp<AntiAccountUsage>(
      'POST',
      profileId ? `/api/anti/account-usage?profile_id=${encodeURIComponent(profileId)}` : '/api/anti/account-usage',
      undefined,
      {
        headers: { 'X-GA-Hub-Action': 'check-anti-usage' },
        timeoutMs: 38_000,
      },
    ),
  quota: (signal?: AbortSignal, profileId?: string) =>
    antiHttp<AntiQuotaPool[]>(
      'GET',
      profileId ? `/api/anti/quota?profile_id=${encodeURIComponent(profileId)}` : '/api/anti/quota',
      undefined,
      { signal },
    ),
  resetBreaker: (modelGroup?: string, profileId?: string) =>
    antiHttp<void>(
      'POST',
      profileId ? `/api/anti/breaker/reset?profile_id=${encodeURIComponent(profileId)}` : '/api/anti/breaker/reset',
      { model_group: modelGroup ?? null },
      { headers: { 'X-GA-Hub-Action': 'manage-anti-gateway' } },
    ),
  calibrateQuota: (modelGroup: string, remainingPct: number, note?: string, profileId?: string) =>
    antiHttp<AntiQuotaPool>(
      'POST',
      profileId ? `/api/anti/quota/calibrate?profile_id=${encodeURIComponent(profileId)}` : '/api/anti/quota/calibrate',
      {
        model_group: modelGroup,
        remaining_pct: remainingPct,
        note: note ?? null,
      },
      { headers: { 'X-GA-Hub-Action': 'manage-anti-gateway' } },
    ),
  stats: (windowHours = 24, signal?: AbortSignal, profileId?: string, today = false) => {
    const query = new URLSearchParams()
    if (today) {
      query.set('today', 'true')
    } else {
      query.set('window_hours', String(windowHours))
    }
    if (profileId) query.set('profile_id', profileId)
    return antiHttp<AntiUsageStats>(
      'GET',
      `/api/anti/stats?${query.toString()}`,
      undefined,
      { signal },
    )
  },
  models: (signal?: AbortSignal, profileId?: string) =>
    // Allow the gateway attempt (2s connect + 23s read) and the 24s CLI fallback.
    antiHttp<AntiModels>(
      'GET',
      profileId ? `/api/anti/models?profile_id=${encodeURIComponent(profileId)}` : '/api/anti/models',
      undefined,
      { signal, timeoutMs: 60_000 },
    ),
  syncModels: (profileId?: string) =>
    antiHttp<AntiModels>(
      'POST',
      profileId ? `/api/anti/models/sync?profile_id=${encodeURIComponent(profileId)}` : '/api/anti/models/sync',
      {},
      { timeoutMs: 60_000 },
    ),
  modelsConfig: (signal?: AbortSignal) =>
    antiHttp<AntiModelsConfig>('GET', '/api/anti/models/config', undefined, { signal }),
  updateModelsConfig: (body: AntiModelsConfigPatch) =>
    antiHttp<AntiModelsConfig>('PATCH', '/api/anti/models/config', body, {
      headers: { 'X-GA-Hub-Action': 'manage-anti-gateway' },
    }),
  profileOrchestrator: (profileId: string, signal?: AbortSignal) =>
    antiHttp<AgyOrchestratorSettings>(
      'GET',
      `/api/anti/profiles/${encodeURIComponent(profileId)}/orchestrator`,
      undefined,
      { signal },
    ),
  updateProfileOrchestrator: (profileId: string, body: { planner: string | null; executor: string | null }) =>
    antiHttp<AgyOrchestratorSettings>(
      'PATCH',
      `/api/anti/profiles/${encodeURIComponent(profileId)}/orchestrator`,
      body,
      { headers: { 'X-GA-Hub-Action': 'manage-agy-profiles' } },
    ),
  commands: (signal?: AbortSignal, profileId?: string) =>
    antiHttp<AntiCommandList>(
      'GET',
      profileId ? `/api/anti/commands?profile_id=${encodeURIComponent(profileId)}` : '/api/anti/commands',
      undefined,
      { signal },
    ),
  sessions: (signal?: AbortSignal) =>
    antiHttp<AntiSession[]>('GET', '/api/anti/sessions', undefined, { signal }),
  createSession: (
    project: string,
    preferences?: {
      model?: string
      effort?: NonNullable<AntiSession['effort']>
      mode?: AntiMode
      permission_mode?: AntiPermissionMode
    },
  ) => antiHttp<AntiSession>('POST', '/api/anti/sessions', { project, ...(preferences ?? {}) }),
  renameSession: (id: string, title: string) =>
    antiHttp<AntiSession>('PATCH', `/api/anti/sessions/${id}`, { title }),
  updateSessionPreferences: (
    id: string,
    body: {
      model?: string
      effort?: NonNullable<AntiSession['effort']>
      mode?: AntiMode
      permission_mode?: AntiPermissionMode
    },
  ) => antiHttp<AntiSession>('PATCH', `/api/anti/sessions/${id}/preferences`, body),
  clearSessionGrants: (id: string, kind?: string) =>
    antiHttp<AntiSession>(
      'DELETE',
      kind ? `/api/anti/sessions/${id}/grants?kind=${encodeURIComponent(kind)}` : `/api/anti/sessions/${id}/grants`,
    ),
  compactSession: (
    id: string,
    body?: {
      model?: string
      effort?: string
      mode?: AntiMode
      permission_mode?: AntiPermissionMode
    },
  ) => antiHttp<AntiRun>('POST', `/api/anti/sessions/${id}/compact`, body ?? {}, { timeoutMs: 60_000 }),
  resetSession: (id: string, force = false) =>
    antiHttp<AntiSession>('POST', force ? `/api/anti/sessions/${id}/reset?force=true` : `/api/anti/sessions/${id}/reset`, {}),
  deleteSession: (id: string) =>
    antiHttp<void>('DELETE', `/api/anti/sessions/${id}`),
  runs: (sessionId: string, signal?: AbortSignal) =>
    antiHttp<AntiRun[]>('GET', `/api/anti/sessions/${sessionId}/runs`, undefined, { signal }),
  runsWindow: (
    sessionId: string,
    options: { before?: number; start?: number; limit?: number; includeOutline?: boolean; signal?: AbortSignal } = {},
  ) => {
    const query = new URLSearchParams()
    if (options.before !== undefined) query.set('before', String(options.before))
    if (options.start !== undefined) query.set('start', String(options.start))
    if (options.limit !== undefined) query.set('limit', String(options.limit))
    if (options.includeOutline !== undefined) query.set('include_outline', String(options.includeOutline))
    return antiHttp<AntiRunsWindow>(
      'GET',
      `/api/anti/sessions/${sessionId}/runs/window`,
      undefined,
      { signal: options.signal, query },
    )
  },
  run: (sessionId: string, runId: string, signal?: AbortSignal) =>
    antiHttp<AntiRun>('GET', `/api/anti/sessions/${sessionId}/runs/${runId}`, undefined, { signal }),
  runEvents: <T = unknown[]>(sessionId: string, runId: string, signal?: AbortSignal) =>
    antiHttp<T>('GET', `/api/anti/sessions/${sessionId}/runs/${runId}/events`, undefined, { signal }),
  submitRun: (sessionId: string, body: AntiSubmission) =>
    antiHttp<AntiRun>('POST', `/api/anti/sessions/${sessionId}/runs`, body),
  cancelRun: (sessionId: string, runId: string, force = false) =>
    antiHttp<AntiRun>('POST', force ? `/api/anti/sessions/${sessionId}/runs/${runId}/cancel?force=true` : `/api/anti/sessions/${sessionId}/runs/${runId}/cancel`, {}),
  steerRun: (sessionId: string, runId: string, body: AntiSteerSubmission) =>
    antiHttp<AntiRun>('POST', `/api/anti/sessions/${sessionId}/runs/${runId}/steer`, body),
  queue: (sessionId: string, signal?: AbortSignal) =>
    antiHttp<AntiQueueState>('GET', `/api/anti/sessions/${sessionId}/queue`, undefined, { signal }),
  enqueuePrompt: (sessionId: string, body: AntiQueueEnqueueSubmission) =>
    antiHttp<AntiQueueState>('POST', `/api/anti/sessions/${sessionId}/queue`, body),
  removeQueuedPrompt: (sessionId: string, queueId: string) =>
    antiHttp<AntiQueueState>('DELETE', `/api/anti/sessions/${sessionId}/queue/${queueId}`),
  clearQueue: (sessionId: string) =>
    antiHttp<AntiQueueState>('DELETE', `/api/anti/sessions/${sessionId}/queue`),
  moveQueuedPrompt: (sessionId: string, queueId: string, direction: 'up' | 'down' | 'top') =>
    antiHttp<AntiQueueState>('POST', `/api/anti/sessions/${sessionId}/queue/${queueId}/move`, { direction }),
  steerQueuedPrompt: (sessionId: string, queueId: string) =>
    antiHttp<AntiQueuePromoteResponse>('POST', `/api/anti/sessions/${sessionId}/queue/${queueId}/steer`),
  dispatchQueuedPrompt: (sessionId: string, itemId?: string) =>
    antiHttp<AntiQueuePromoteResponse>('POST', `/api/anti/sessions/${sessionId}/queue/dispatch`, itemId ? { item_id: itemId } : {}),
  listSessionApprovals: (sessionId: string, signal?: AbortSignal) =>
    antiHttp<AntiApprovalPrompt[]>('GET', `/api/anti/sessions/${sessionId}/approvals`, undefined, { signal }),
  decideSessionApproval: (
    sessionId: string,
    approvalId: string,
    body: { decision: 'allow' | 'allow_always' | 'reject' | 'cancel'; option_id?: string; persist?: boolean },
  ) =>
    antiHttp<AntiApprovalPrompt[]>(
      'POST',
      `/api/anti/sessions/${sessionId}/approvals/${encodeURIComponent(approvalId)}`,
      body,
      { headers: { 'X-GA-Hub-Action': 'approve-agy' } },
    ),
  approveRun: (
    sessionId: string,
    runId: string,
    body: { approval_id: string; decision: 'allow' | 'allow_always' | 'reject' | 'cancel'; option_id?: string; persist?: boolean },
  ) =>
    antiHttp<AntiRun>('POST', `/api/anti/sessions/${sessionId}/runs/${runId}/approval`, body, {
      headers: { 'X-GA-Hub-Action': 'approve-agy' },
    }),
  startCodeLogin: (profileId: string) =>
    antiHttp<AgyCodeLoginState>('POST', `/api/anti/profiles/${encodeURIComponent(profileId)}/login/start`, undefined, {
      headers: { 'X-GA-Hub-Action': 'manage-agy-profiles' },
    }),
  codeLoginStatus: (flowId: string, signal?: AbortSignal) =>
    antiHttp<AgyCodeLoginState>('GET', `/api/anti/profiles/login/status/${encodeURIComponent(flowId)}`, undefined, { signal }),
  submitCodeLogin: (flowId: string, code: string) =>
    antiHttp<AgyCodeLoginState>('POST', `/api/anti/profiles/login/submit/${encodeURIComponent(flowId)}`, { code }, {
      headers: { 'X-GA-Hub-Action': 'manage-agy-profiles' },
    }),
  cancelCodeLogin: (flowId: string) =>
    antiHttp<AgyCodeLoginState>('POST', `/api/anti/profiles/login/cancel/${encodeURIComponent(flowId)}`, undefined, {
      headers: { 'X-GA-Hub-Action': 'manage-agy-profiles' },
    }),
  readArtifact: (sid: string, filename: string, signal?: AbortSignal) =>
    antiHttp<AntiArtifactContent>('GET', `/api/anti/sessions/${encodeURIComponent(sid)}/artifacts/${encodeURIComponent(filename)}`, undefined, { signal }),
  permissionAllowlist: (signal?: AbortSignal) =>
    antiHttp<AntiPermissionAllowlist>('GET', '/api/anti/permissions/allowlist', undefined, { signal }),
  removePermissionAllowlist: (rule?: string) =>
    antiHttp<AntiPermissionAllowlist>(
      'DELETE',
      rule ? `/api/anti/permissions/allowlist?rule=${encodeURIComponent(rule)}` : '/api/anti/permissions/allowlist',
      undefined,
      { headers: { 'X-GA-Hub-Action': 'approve-agy' } },
    ),
  translateProgress: (texts: string[], signal?: AbortSignal) =>
    antiHttp<AntiProgressTranslateResponse>('POST', '/api/anti/progress/translate', { texts }, { signal }),
  translateThoughtStream: async (
    body: { text: string; mode: AntiThoughtTranslateMode },
    options: {
      signal?: AbortSignal
      onEvent: (event: AntiThoughtTranslateStreamEvent) => void
    },
  ): Promise<void> => {
    const { instanceToken } = getRuntimeConfig()
    const headers: Record<string, string> = { 'Content-Type': 'application/json' }
    if (instanceToken) headers['X-GA-Hub-Instance'] = instanceToken
    const res = await fetch(resolveApiUrl('/api/anti/thoughts/translate/stream'), {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
      signal: options.signal,
    })
    if (!res.ok) {
      let msg: unknown = null
      if (typeof res.text === 'function') {
        const raw = await res.text()
        try { msg = JSON.parse(raw) } catch { msg = raw }
      }
      const detail = typeof (msg as { detail?: unknown })?.detail === 'string'
        ? (msg as { detail: string }).detail
        : `翻译请求失败 (${res.status})`
      throw new HttpError(res.status, msg, detail)
    }

    const emitLines = (chunkText: string, state: { buffer: string }) => {
      state.buffer += chunkText.replace(/\r\n/g, '\n')
      let sepIndex = state.buffer.indexOf('\n\n')
      while (sepIndex >= 0) {
        const block = state.buffer.slice(0, sepIndex)
        state.buffer = state.buffer.slice(sepIndex + 2)
        for (const line of block.split('\n')) {
          const trimmed = line.trim()
          if (!trimmed.startsWith('data:')) continue
          const jsonStr = trimmed.slice(5).trim()
          if (!jsonStr || jsonStr === '[DONE]') continue
          try {
            options.onEvent(JSON.parse(jsonStr) as AntiThoughtTranslateStreamEvent)
          } catch {
            // Ignore malformed SSE event chunks.
          }
        }
        sepIndex = state.buffer.indexOf('\n\n')
      }
    }

    const parseState = { buffer: '' }
    const reader = res.body?.getReader?.()
    if (!reader) {
      const fullText = typeof res.text === 'function' ? await res.text() : ''
      emitLines(fullText.endsWith('\n\n') ? fullText : `${fullText}\n\n`, parseState)
      return
    }

    const decoder = new TextDecoder()
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      if (value) emitLines(decoder.decode(value, { stream: true }), parseState)
    }
    const tail = decoder.decode()
    if (tail) emitLines(tail, parseState)
    if (parseState.buffer.trim()) emitLines('\n\n', parseState)
  },
}

export interface StorageCategory {
  id: string
  label: string
  description: string
  bytes: number
  file_count: number
  cleanable: boolean
  caution: boolean
  path: string
}

export interface StorageSummary {
  total_bytes: number
  categories: StorageCategory[]
}

export interface StorageCleanupResult {
  reclaimed_bytes: number
  removed_entries: number
  failed_entries: number
  summary: StorageSummary
}

export interface AgyGcPolicy {
  auto_enabled: boolean
  interval_hours: number
  l0_orphans_enabled: boolean
  l0_log_retention_days: number
  l1_redundant_enabled: boolean
  l1_grace_hours: number
  l1_steps_retention_days: number
  l1_steps_max_file_mb: number
  l1_scratch_retention_days: number
  l2_subagents_enabled: boolean
  l2_killed_grace_hours: number
  l2_idle_retention_days: number
  l2_keep_artifacts: boolean
  l3_cold_roots_enabled: boolean
  l3_cold_root_days: number
  l3_run_events_retention_days: number
}

export interface AgyGcPolicyStatus {
  policy: AgyGcPolicy
  last_run_at: string | null
  last_reclaimed_bytes: number
  last_removed_entries: number
  last_error: string | null
  pending_delete_count: number
}

export const storageApi = {
  summary: (signal?: AbortSignal) =>
    http<StorageSummary>('GET', '/api/storage/summary', undefined, { signal }),
  cleanup: (categories: string[]) =>
    http<StorageCleanupResult>('POST', '/api/storage/cleanup', { categories }),
  agyGcPolicy: (signal?: AbortSignal) =>
    http<AgyGcPolicyStatus>('GET', '/api/storage/agy-gc-policy', undefined, { signal }),
  updateAgyGcPolicy: (patch: Partial<AgyGcPolicy>) =>
    http<AgyGcPolicyStatus>('PATCH', '/api/storage/agy-gc-policy', patch),
}

export type NetworkGovernanceConfig = ApiComponents['schemas']['NetworkGovernanceResp']
export type NetworkGovernancePatch = ApiComponents['schemas']['NetworkGovernancePatchReq']
export type AgyProxyProbe = ApiComponents['schemas']['AgyProxyProbeResp']
export type NetworkChannelStatus = ApiComponents['schemas']['NetworkChannelStatus']

export const networkApi = {
  status: (signal?: AbortSignal) =>
    http<NetworkGovernanceConfig>('GET', '/api/network/proxy', undefined, { signal }),
  save: (patch: NetworkGovernancePatch) =>
    http<NetworkGovernanceConfig>('PUT', '/api/network/proxy', patch),
  probeAgy: () =>
    http<AgyProxyProbe>('POST', '/api/network/probe-agy', {}),
}
