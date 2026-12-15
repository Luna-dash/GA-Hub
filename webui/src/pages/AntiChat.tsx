import { useCallback, useMemo, useRef, useState } from 'react'
import { useInRouterContext } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'
import { ChatUtilityDock } from '@/components/ChatLayout'
import { AntiDaemonControl, useAntiDaemonStatus } from '@/components/AntiDaemonControl'
import { AntiAgyProfiles, useAgyProfiles } from '@/components/AntiAgyProfiles'
import { AntiAccountUsageButton } from '@/components/AntiAccountUsageButton'
import { AntiOrchestratorModal } from '@/components/AntiOrchestratorModal'
import { DEFAULT_FAMILY } from '@/components/AntiModelSelector'
import { AntiIcon } from '@/components/AntiMark'
import { PageShell } from '@/components/PageShell'
import { ProjectSelect } from '@/components/ProjectSelect'
import { SessionRail } from '@/components/SessionRail'
import { ModalOverlay } from '@/components/ModalOverlay'
import { AgyConversation } from '@/components/agy/AgyConversation'
import { AgyErrors, AgyRouteSessionSync } from '@/components/agy/AgyStatusWidgets'
import type { HubSession, SessionRuntime } from '@/api/types'
import { deletePageStateByPrefix, usePageState } from '@/utils/pageState'
import { extractErrorMessage, markErrorHandled } from '@/utils/errors'
import { antiSessionToRuntime, sessionActivity } from '@/utils/sessionUi'
import { markSessionRead } from '@/stores/sessionUnreadStore'
import { useDraftStore } from '@/stores/draftStore'
import { toast } from '@/stores/toastStore'
import { queryKeys } from '@/queries/queryKeys'
import { antiApi, api, type AntiPermissionMode } from '@/api/client'
import {
  sessionsKey,
  toAntiEffort,
  VALID_PERMISSION_MODES,
  type Session,
  type SessionPreferencePatch,
  type SessionPreferenceSnapshot,
} from '@/utils/agyChatModel'

export default function AntiChat() {
  const cache = useQueryClient()
  const inRouter = useInRouterContext()
  const [project, setProject] = useState<string | null>(null)
  const [sid, setSid] = usePageState('antiChat.currentSession', '')
  const syncUrlRef = useRef<((id: string, opts?: { replace?: boolean }) => void) | null>(null)
  const selectSession = useCallback((id: string, opts?: { replace?: boolean }) => {
    setSid(id)
    syncUrlRef.current?.(id, opts)
  }, [setSid])
  const [creating, setCreating] = useState(false)
  const [profilesOpen, setProfilesOpen] = useState(false)
  const [daemonDiagOpen, setDaemonDiagOpen] = useState(false)
  const [orchestratorOpen, setOrchestratorOpen] = useState(false)
  const [headerActions, setHeaderActions] = useState<HTMLDivElement | null>(null)
  const daemon = useAntiDaemonStatus()
  const profiles = useAgyProfiles()
  const projects = useQuery({ queryKey: queryKeys.projects, queryFn: api.projects })
  const sessions = useQuery({
    queryKey: sessionsKey,
    queryFn: ({ signal }) => antiApi.sessions(signal),
    gcTime: Infinity,
    refetchInterval: 15_000,
    refetchIntervalInBackground: false,
  })
  const updateList = async (update: (rows: Session[]) => Session[]) => {
    await cache.cancelQueries({ queryKey: sessionsKey, exact: true })
    cache.setQueryData<Session[]>(sessionsKey, old => update(old ?? []))
    void cache.invalidateQueries({ queryKey: sessionsKey, exact: true })
  }
  const activeSessionPrefsRef = useRef<{
    sid: string
    familyKey: string
    preferences: SessionPreferenceSnapshot
  } | null>(null)
  const [activeFamilyKey, setActiveFamilyKey] = useState<string>(DEFAULT_FAMILY)
  const handleActivePreferencesChange = useCallback((next: {
    sid: string
    familyKey: string
    preferences: SessionPreferenceSnapshot
  }) => {
    activeSessionPrefsRef.current = next
    setActiveFamilyKey(prev => (prev === next.familyKey ? prev : next.familyKey))
  }, [])
  const create = useMutation({
    mutationFn: ({ projectName, preferences }: { projectName: string; preferences?: SessionPreferencePatch }) =>
      antiApi.createSession(projectName, preferences),
    onSuccess: async (session, vars) => {
      const mergedSession: Session = {
        ...session,
        model: session.model ?? vars.preferences?.model,
        effort: session.effort ?? vars.preferences?.effort,
        mode: session.mode ?? vars.preferences?.mode,
        permission_mode: session.permission_mode ?? vars.preferences?.permission_mode,
      }
      await updateList(rows => [mergedSession, ...rows.filter(row => row.id !== mergedSession.id)])
      selectSession(mergedSession.id, { replace: true })
      setCreating(false)
    },
  })
  const rename = useMutation({
    mutationFn: ({ id, title }: { id: string; title: string }) =>
      antiApi.renameSession(id, title),
    onSuccess: session => updateList(rows => rows.map(row => row.id === session.id ? { ...row, ...session } : row)),
    onError: error => {
      markErrorHandled(error)
      toast.error(extractErrorMessage(error, '重命名会话失败'))
      rename.reset()
    },
  })
  const remove = useMutation({
    mutationFn: (id: string) => antiApi.deleteSession(id),
    onSuccess: async (_, id) => {
      markSessionRead('anti', id)
      await updateList(rows => rows.filter(row => row.id !== id))
      setSid(current => {
        if (current === id) {
          syncUrlRef.current?.('', { replace: true })
          return ''
        }
        return current
      })
      cache.removeQueries({ queryKey: ['anti-runs', id] })
      cache.removeQueries({ queryKey: ['anti-queue', id] })
      cache.removeQueries({ queryKey: ['anti-live', id] })
      cache.removeQueries({
        predicate: q => Array.isArray(q.queryKey) && q.queryKey[0] === 'anti-run-events' && String(q.queryKey[1] ?? '').startsWith(`${id}/`),
      })
      useDraftStore.getState().clearDraft(`antiChat:${id}`)
      deletePageStateByPrefix(`antiChat.session.${id}.`)
    },
    onError: error => {
      markErrorHandled(error)
      toast.error(extractErrorMessage(error, '删除会话失败'))
      remove.reset()
    },
  })
  const selected = sessions.data?.find(row => row.id === sid) ?? sessions.data?.[0]
  const available = useMemo(() => projects.data?.items.filter(item => !item.dangling) ?? [], [projects.data?.items])
  const selectedProject = available.find(item => item.name === project)
  const railSessions: HubSession[] = useMemo(
    () => (sessions.data ?? []).map(row => ({
      id: row.id, title: row.title, project_name: row.project, project_path: row.workspace,
      created_at: '', updated_at: row.updated_at ?? '', llm_index: null, archive_path: null,
    })),
    [sessions.data],
  )
  const railRuntimes: Record<string, SessionRuntime> = useMemo(
    () => Object.fromEntries(
      (sessions.data ?? []).map(row => [row.id, antiSessionToRuntime(row)]),
    ),
    [sessions.data],
  )
  const hasActiveAntiRun = (daemon.status.data?.active_count ?? 0) > 0
    || Object.values(railRuntimes).some(rt => sessionActivity(rt) === 'active')
  const openCreate = useCallback(() => {
    create.reset()
    setProject(available.some(item => item.name === selected?.project) ? selected?.project ?? null : null)
    setCreating(true)
  }, [available, create, selected?.project])
  const handleRailRename = useCallback(
    (id: string, title: string) => rename.mutateAsync({ id, title }).then(() => undefined),
    [rename],
  )
  const handleRailDelete = useCallback(
    (id: string) => remove.mutateAsync(id),
    [remove],
  )
  const handleOpenProfiles = useCallback(() => setProfilesOpen(true), [])
  const handleOpenOrchestratorSettings = useCallback(() => setOrchestratorOpen(true), [])
  const closeCreate = () => { if (!create.isPending) setCreating(false) }
  const selectedProfile = profiles.data?.profiles.find(item => item.id === profiles.data?.active)
  const cachedUsage = selectedProfile?.usage
  return <PageShell title="Agy 会话" wrapHeader scrollBody={false}
    titleExtra={<>{inRouter && <AgyRouteSessionSync sid={sid} onSession={setSid} syncUrlRef={syncUrlRef} />}<AntiDaemonControl {...daemon} diagnosticsOpen={daemonDiagOpen} onDiagnosticsOpenChange={setDaemonDiagOpen} /></>}
    actions={<>
      <div ref={setHeaderActions} className="empty:hidden flex min-w-0 max-w-full flex-wrap items-center justify-end gap-2" />
      <AntiAgyProfiles
        profiles={profiles}
        refresh={daemon.refresh}
        daemon={daemon}
        open={profilesOpen}
        onOpenChange={setProfilesOpen}
      />
      <AntiOrchestratorModal
        open={orchestratorOpen}
        onClose={() => setOrchestratorOpen(false)}
        profileId={profiles.data?.active || 'default'}
        activeFamilyKey={selected ? activeFamilyKey : null}
      />
      <AntiAccountUsageButton
        key={profiles.data?.active ?? 'default'}
        running={daemon.running}
        hasActiveRun={hasActiveAntiRun}
        profileName={selectedProfile?.name}
        cachedUsage={cachedUsage}
        onChecked={() => {
          daemon.refresh()
          void cache.invalidateQueries({ queryKey: ['agy-profiles'], exact: true })
        }}
      />
    </>}>
    <div className="flex h-full min-h-0 min-w-0 flex-col md:flex-row">
      <SessionRail storageScope="anti" projects={projects.data?.items} sessions={railSessions}
        runtimes={railRuntimes} currentId={selected?.id ?? null} creating={create.isPending} onSelect={selectSession} onCreate={openCreate}
        onRename={handleRailRename}
        onDelete={handleRailDelete}
        deleteDetail="将删除此会话及消息记录，不删除本地项目文件。" />
      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {daemon.state === 'stopped' && !daemon.busy && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line bg-bg-soft px-4 py-2 text-xs text-ink-muted">
            <span>Agy ACP 运行时当前已停止，需要启用后才能发送消息或检测额度。</span>
            <button type="button" className="ga-btn-primary shrink-0" onClick={() => daemon.start.mutate()}>
              启用 Agy
            </button>
          </div>
        )}
        {daemon.state === 'unavailable' && !daemon.busy && (
          <div role="alert" className="flex flex-wrap items-center justify-between gap-2 border-b border-status-danger-line bg-status-danger-soft px-4 py-2 text-xs text-status-danger">
            <span>{daemon.status.data?.detail || (daemon.status.error ? extractErrorMessage(daemon.status.error, '') : '') || 'Agy ACP 运行时当前不可用，请检查官方 agy CLI 安装。'}</span>
            <div className="flex shrink-0 items-center gap-1.5">
              {daemon.managed && (
                <button type="button" className="ga-btn shrink-0" onClick={() => daemon.restart.mutate(false)}>
                  重置运行时
                </button>
              )}
              <button type="button" className="ga-btn shrink-0" onClick={() => setDaemonDiagOpen(true)}>
                运行诊断
              </button>
            </div>
          </div>
        )}
        {daemon.running && daemon.status.data?.agy_available === false && (
          <div role="alert" className="flex flex-wrap items-center justify-between gap-2 border-b border-status-danger-line bg-status-danger-soft px-4 py-2 text-xs text-status-danger">
            <span>未找到官方 agy CLI。请安装 agy 并确保位于 PATH（或 ~/.gemini/bin）后重试。</span>
            <button type="button" className="ga-btn shrink-0" onClick={() => setDaemonDiagOpen(true)}>
              查看运行详情
            </button>
          </div>
        )}
        {daemon.running && daemon.status.data?.agy_available && daemon.status.data?.auth_state === 'login_required' && (
          <div role="status" className="flex flex-wrap items-center justify-between gap-2 border-b border-status-warning-line bg-status-warning-soft px-4 py-2 text-xs text-status-warning">
            <span>当前 Agy 账号尚未登录或凭据已过期，请先完成官方登录后再发起对话。</span>
            <button type="button" className="ga-btn shrink-0" onClick={() => setProfilesOpen(true)}>
              去登录账号
            </button>
          </div>
        )}
        <AgyErrors items={[sessions.error]} />
        {selected ? <AgyConversation key={selected.id} session={selected} headerActions={headerActions}
          profileId={profiles.data?.active}
          profilesData={profiles.data}
          supportsSteering={daemon.status.data?.supports_steering}
          onOpenProfiles={handleOpenProfiles}
          onOpenOrchestratorSettings={handleOpenOrchestratorSettings}
          onPreferencesChange={handleActivePreferencesChange} /> :
          <div className="relative flex flex-1 overflow-hidden">
            <ChatUtilityDock fileTransfer={{ canInsert: false, onInsert: () => { } }} />
            <div className="m-auto flex max-w-sm flex-col items-center gap-3 px-5 text-center text-sm text-ink-muted">
              <AntiIcon className="h-11 w-11 text-accent" />
              {sessions.isError ? (
                <>
                  <p>会话列表读取失败，请确认服务正常后重试。</p>
                  <button type="button" className="ga-btn-sm" onClick={() => void sessions.refetch()}>
                    <RefreshCw size={13} aria-hidden="true" />
                    <span>重新加载</span>
                  </button>
                </>
              ) : (
                <p>{sessions.isPending ? '正在加载 Agy 会话…' : '点击「新建会话」，选择该会话的项目。'}</p>
              )}
            </div>
          </div>}
      </div>
    </div>
    {creating && <ModalOverlay onClose={closeCreate} closeOnBackdrop={false} labelledBy="anti-create-session-title" panelClassName="w-[28rem] max-w-[92vw] p-5">
      <form className="space-y-4" onSubmit={event => {
        event.preventDefault()
        if (!selectedProject || create.isPending) return
        let inheritedPreferences: SessionPreferencePatch | undefined
        if (selected) {
          if (activeSessionPrefsRef.current?.sid === selected.id) {
            inheritedPreferences = { ...activeSessionPrefsRef.current.preferences }
          } else {
            const candidate: SessionPreferencePatch = {}
            if (selected.model) candidate.model = selected.model
            if (selected.effort) candidate.effort = toAntiEffort(selected.effort)
            if (selected.mode === 'plan' || selected.mode === 'accept-edits') candidate.mode = selected.mode
            if (selected.permission_mode && VALID_PERMISSION_MODES.has(selected.permission_mode as AntiPermissionMode)) {
              candidate.permission_mode = selected.permission_mode as AntiPermissionMode
            }
            if (Object.keys(candidate).length > 0) inheritedPreferences = candidate
          }
        }
        create.mutate({ projectName: selectedProject.name, preferences: inheritedPreferences })
      }}>
        <h2 id="anti-create-session-title" className="text-base font-semibold text-ink">新建会话</h2>
        <ProjectSelect standalone aria-label="项目目录" placeholder="选择项目目录" value={project ?? ''} onChange={setProject}
          options={available.map(item => ({ key: item.name, name: item.display_name ?? item.name }))} />
        {selectedProject && <p className="break-all text-xs text-ink-muted">{selectedProject.path}</p>}
        {!projects.isPending && !projects.error && !available.length && <p className="text-sm text-ink-muted">暂无可用项目，请先在项目页添加一个项目。</p>}
        <AgyErrors items={[projects.error, create.error]} />
        <div className="flex justify-end gap-2">
          <button type="button" className="ga-btn" onClick={closeCreate} disabled={create.isPending}>取消</button>
          <button type="submit" className="ga-btn-primary" disabled={!selectedProject || create.isPending}>{create.isPending ? '创建中…' : '创建会话'}</button>
        </div>
      </form>
    </ModalOverlay>}
  </PageShell>
}
