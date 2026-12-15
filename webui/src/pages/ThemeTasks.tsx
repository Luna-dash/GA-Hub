import { useCallback, useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import { api } from '@/api/client'
import type { HubSession } from '@/api/types'
import { CloseIconButton, Plus, Search, X } from '@/components/ActionIcons'
import { ModalOverlay } from '@/components/ModalOverlay'
import { PageShell } from '@/components/PageShell'
import { QueryLoadState } from '@/components/QueryLoadState'
import { elapsed, ThemeCard } from '@/components/ThemeCard'
import { ThemeTaskSettings } from '@/components/ThemeTaskSettingsModal'
import { queryKeys } from '@/queries/queryKeys'
import { hubEventClient } from '@/runtime/hubEventClient'
import { useUnreadThemeSessionIds } from '@/stores/themeCompletionStore'
import { extractErrorMessage } from '@/utils/errors'

export { elapsed, ThemeTaskSettings }

export default function ThemeTasks() {
  const client = useQueryClient()
  const sessionsQuery = useQuery({ queryKey: queryKeys.sessions, queryFn: api.sessions, refetchInterval: 10000 })
  const sessions = sessionsQuery.data?.items ?? []
  const [setting, setSetting] = useState<{ mode: 'create' } | { mode: 'edit'; session: HubSession } | null>(null)
  const [expandedId, setExpandedId] = useState<string | null>(null)
  const [picking, setPicking] = useState(false)
  const [search, setSearch] = useState('')
  const pickingSearchRef = useRef<HTMLInputElement>(null)
  const refresh = () => { void client.invalidateQueries({ queryKey: queryKeys.sessions }) }
  const tasks = sessions.filter((s) => s.theme_task)
  const unreadSessionIds = useUnreadThemeSessionIds()
  const unreadCount = tasks.filter((s) => unreadSessionIds.has(s.id)).length
  // Keep keys/instances stable so promoting a card never resets its draft.
  const orderedTasks = [
    ...tasks.filter((s) => s.id === expandedId),
    ...tasks.filter((s) => s.id !== expandedId && unreadSessionIds.has(s.id)),
    ...tasks.filter((s) => s.id !== expandedId && !unreadSessionIds.has(s.id)),
  ]
  const llms = useQuery({ queryKey: queryKeys.llms, queryFn: api.llms })
  const modelName = (key?: string | null) => (key ? llms.data?.llms.find((m) => m.key === key)?.name ?? key : '未绑定模型')
  const q = search.trim().toLowerCase()
  const pickable = sessions
    .filter((s) => !s.theme_task && `${s.title} ${s.project_name ?? ''}`.toLowerCase().includes(q))
    .sort((a, b) => (Date.parse(b.updated_at) || 0) - (Date.parse(a.updated_at) || 0))
  const [params, setParams] = useSearchParams()
  const openId = params.get('open')
  const clearOpen = useCallback(
    () => setParams((p) => { const next = new URLSearchParams(p); next.delete('open'); return next }, { replace: true }),
    [setParams],
  )

  useEffect(() => {
    const isThemeKey = (key: readonly unknown[]) => key[0] === 'theme-run' || key[0] === 'theme-runtime'
    const offRuntime = hubEventClient.subscribe('session:runtime', (event) => {
      if (event.topic !== 'session:runtime') return
      const id = (event.payload as { session_id?: unknown }).session_id
      if (typeof id !== 'string') return
      void client.invalidateQueries({ predicate: (query) => isThemeKey(query.queryKey) && query.queryKey[1] === id })
    })
    // Events missed while disconnected are recovered by one full refresh.
    let wasOpen: boolean | undefined
    const offState = hubEventClient.subscribeState((state) => {
      const open = state === 'open'
      if (open && wasOpen === false) void client.invalidateQueries({ predicate: (query) => isThemeKey(query.queryKey) })
      wasOpen = open
    })
    return () => { offRuntime(); offState() }
  }, [client])

  return (
    <PageShell
      title="主题任务"
      titleExtra={
        <div className="flex flex-wrap items-center gap-1.5 text-[11px] font-medium" aria-label="主题任务概览">
          <span className="inline-flex items-center gap-1.5 rounded-full border border-line/65 bg-bg-soft/90 px-2.5 py-0.5 tabular-nums text-ink-muted">
            <span>主题 {tasks.length} 项</span>
          </span>
          {unreadCount > 0 && (
            <span className="inline-flex items-center gap-1.5 rounded-full border border-status-danger-line bg-status-danger-soft px-2.5 py-0.5 tabular-nums text-status-danger">
              <span aria-hidden="true" className="h-1.5 w-1.5 rounded-full bg-status-danger animate-pulse" />
              <span>待查看 {unreadCount} 项</span>
            </span>
          )}
        </div>
      }
      actions={
        <div className="flex items-center gap-2">
          <button type="button" className="ga-btn-sm" onClick={() => setPicking(true)}>
            <span>从会话转入</span>
          </button>
          <button type="button" className="ga-btn-sm-primary" onClick={() => setSetting({ mode: 'create' })}>
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            <span>新建主题任务</span>
          </button>
        </div>
      }
    >
      <div className="ga-page-board">
        {!sessionsQuery.data && (sessionsQuery.isLoading || sessionsQuery.isError) ? (
          <QueryLoadState query={sessionsQuery} label="主题任务" showDetail />
        ) : (
          <>
            {sessionsQuery.isError && (
              <div role="alert" className="flex items-center justify-between gap-2 rounded-lg border border-status-danger-line bg-status-danger-soft px-3 py-2 text-xs text-status-danger">
                <span>主题任务刷新失败：{extractErrorMessage(sessionsQuery.error)}</span>
                <button
                  type="button"
                  className="ga-btn-xs shrink-0"
                  disabled={sessionsQuery.isFetching}
                  onClick={() => void sessionsQuery.refetch()}
                >
                  {sessionsQuery.isFetching ? '重试中…' : '重试'}
                </button>
              </div>
            )}
            {!sessionsQuery.isError && tasks.length === 0 ? (
              <div className="ga-paper-card border-dashed bg-bg-card/55 p-8 text-center">
                <p className="mb-4 text-sm text-ink-faint">暂无主题任务</p>
                <div className="flex flex-wrap items-center justify-center gap-2">
                  <button type="button" className="ga-btn-sm-primary" onClick={() => setSetting({ mode: 'create' })}>
                    <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>新建主题任务</span>
                  </button>
                  <button type="button" className="ga-btn-sm" onClick={() => setPicking(true)}>选择已有会话</button>
                </div>
              </div>
            ) : tasks.length > 0 ? (
              <div className="grid grid-cols-1 items-start gap-3 md:grid-cols-2 xl:grid-cols-3">
                {orderedTasks.map((s) => (
                  <ThemeCard
                    key={s.id}
                    expanded={expandedId === s.id}
                    onExpandedChange={setExpandedId}
                    session={s}
                    unread={unreadSessionIds.has(s.id)}
                    onSettings={() => setSetting({ mode: 'edit', session: s })}
                    refresh={refresh}
                    autoOpen={openId === s.id}
                    onAutoOpened={clearOpen}
                  />
                ))}
              </div>
            ) : null}
          </>
        )}
      </div>

      {picking && (
        <ModalOverlay
          onClose={() => { setPicking(false); setSearch('') }}
          labelledBy="theme-pick-title"
          panelClassName="w-[min(560px,94vw)] rounded-2xl border border-line bg-bg p-6"
        >
          <div className="mb-4 flex items-center justify-between gap-3">
            <h2 id="theme-pick-title" className="font-semibold">选择已有会话</h2>
            <CloseIconButton
              label="关闭选择会话"
              variant="ghost"
              iconSize={15}
              onClick={() => { setPicking(false); setSearch('') }}
              className="h-7 w-7 text-ink-muted hover:bg-bg-soft hover:text-ink"
            />
          </div>
          <div className="relative flex items-center">
            <Search size={14} strokeWidth={1.85} aria-hidden="true" className="pointer-events-none absolute left-2.5 text-ink-faint" />
            <input
              ref={pickingSearchRef}
              aria-label="搜索会话"
              className="ga-input pl-8 pr-7"
              placeholder="搜索名称或项目"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
            {search && (
              <button
                type="button"
                onClick={() => {
                  setSearch('')
                  pickingSearchRef.current?.focus()
                }}
                aria-label="清空搜索"
                title="清空搜索"
                className="absolute right-1.5 inline-flex h-5 w-5 items-center justify-center rounded text-ink-faint transition-colors hover:bg-ink/10 hover:text-ink"
              >
                <X size={12} strokeWidth={2} aria-hidden="true" />
              </button>
            )}
          </div>
          <div className="mt-3 max-h-96 space-y-2 overflow-auto">
            {pickable.length === 0 ? (
              <p className="py-8 text-center text-sm text-ink-muted">
                {search.trim() ? '没有匹配的会话' : '暂无可转入的普通会话'}
              </p>
            ) : (
              pickable.map((s) => (
                <button
                  key={s.id}
                  type="button"
                  className="block w-full rounded-lg border border-line p-3 text-left hover:bg-bg-soft"
                  onClick={() => {
                    setPicking(false)
                    setSearch('')
                    setSetting({ mode: 'edit', session: s })
                  }}
                >
                  <div className="text-sm">{s.title || '未命名会话'}</div>
                  <div className="mt-1 text-xs text-ink-faint">{s.project_name || '自由会话'} · {modelName(s.llm_key)}</div>
                </button>
              ))
            )}
          </div>
        </ModalOverlay>
      )}

      {setting && (
        <ThemeTaskSettings
          key={setting.mode === 'create' ? 'create' : setting.session.id}
          session={setting.mode === 'create' ? null : setting.session}
          onClose={() => setSetting(null)}
          onSaved={refresh}
        />
      )}
    </PageShell>
  )
}
