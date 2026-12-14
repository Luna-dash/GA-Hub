// @vitest-environment jsdom
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { focusManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { expect, it, vi, beforeEach } from 'vitest'
import AntiChat from './AntiChat'
import { AntiTaskProgress, type AntiEvent } from './AntiTaskProgress'
import { AntiAccountUsageButton } from '@/components/AntiAccountUsageButton'
import { resetPageState } from '@/utils/pageState'
import { dialog } from '@/stores/dialogStore'
import { useToastStore } from '@/stores/toastStore'

beforeEach(() => {
  localStorage.clear()
  resetPageState()
  useToastStore.setState({ items: [] })
})

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      projects: async () => ({
        items: [
          { name: 'demo', display_name: 'Demo project', path: 'D:/demo' },
          { name: 'other', display_name: 'Other project', path: 'D:/other' },
        ]
      }),
    },
  }
})
vi.mock('@/runtime/runtimeConfig', () => ({
  resolveApiUrl: (path: string) => path,
  getRuntimeConfig: () => ({ apiOrigin: '' }),
}))

it('starts Anti on demand from the page header without leaving the chat', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  let started = false
  let active = 'default'
  let rejectSwitch = true
  const profiles = [{ id: 'default', name: '系统默认' }, { id: 'work', name: '工作' }]
  const fetchMock = vi.fn(async (path: string, init?: RequestInit) => {
    const reply = (data: unknown) => ({ ok: true, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/anti/status') {
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('verify-anti-auth')
      return reply(started ? { state: 'ready', agy_available: true, auth_state: 'authenticated' } : { state: 'stopped' })
    }
    if (path === '/api/anti/profiles') return reply({ active, profiles })
    if (path === '/api/anti/profiles/work') {
      expect(init?.method).toBe('PATCH')
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('manage-agy-profiles')
      expect(JSON.parse(init?.body as string)).toEqual({ name: '主力' })
      profiles[1].name = '主力'
      return reply(profiles[1])
    }
    if (path === '/api/anti/profiles/work/switch') {
      expect(init?.method).toBe('POST')
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('manage-agy-profiles')
      if (rejectSwitch) return { ok: false, json: async () => ({ detail: '还有运行中的任务' }) }
      active = 'work'
      return reply({ active, profiles })
    }
    if (path === '/api/anti/start') {
      expect(init?.method).toBe('POST')
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('start-anti')
      started = true
      return reply({ state: 'starting' })
    }
    if (path === '/api/anti/account-usage') {
      expect(init?.method).toBe('POST')
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('check-anti-usage')
      return reply({
        state: 'authenticated', rows: [{
          model: 'Example Model', limit: 'Weekly Limit Remaining', remaining_pct: 42.5,
          resets_at: '2026-11-20T08:00:00Z',
        }]
      })
    }
    if (path === '/api/anti/quota') return reply([])
    if (path === '/api/anti/stats?today=true') {
      return reply({
        window_hours: 24, total_runs: 0, success_runs: 0, failed_runs: 0,
        rate_limited_runs: 0, total_tokens: 0, cache_hit_ratio: 0, estimated_cost_usd: 0,
      })
    }
    if (path === '/api/anti/sessions') return reply([])
    throw new Error(`Unexpected request: ${path}`)
  })
  vi.stubGlobal('fetch', fetchMock)
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  function CurrentPage() {
    return <output data-page={useLocation().pathname} />
  }
  const button = (label: string) => host.querySelector<HTMLButtonElement>(`header button[aria-label="${label}"]`)
  const wait = (check: () => void) => vi.waitFor(async () => {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
    check()
  })
  try {
    await act(async () => root.render(<QueryClientProvider client={cache}>
      <MemoryRouter initialEntries={['/anti']}><AntiChat /><CurrentPage /></MemoryRouter>
    </QueryClientProvider>))
    await wait(() => expect(button('启用 Agy')?.disabled).toBe(false))
    expect(button('启用 Agy')?.classList.contains('bg-[var(--c-solid-danger-bg)]')).toBe(true)
    expect(fetchMock.mock.calls.filter(([path]) => path === '/api/anti/start')).toHaveLength(0)
    const usageButton = button('检测反重力额度')!
    const usageRequests = () => fetchMock.mock.calls.filter(([path]) => path === '/api/anti/account-usage')
    const quotaDialog = () => document.body.querySelector('[role=dialog][aria-label="反重力剩余额度"]')
    await act(async () => usageButton.click())
    expect(quotaDialog()?.textContent).toContain('请先启用 Agy 运行时。')
    expect(usageRequests()).toHaveLength(0)
    await act(async () => usageButton.click())
    await act(async () => button('启用 Agy')!.click())
    await wait(() => expect(button('Agy 启动中')?.disabled).toBe(true))
    expect(fetchMock.mock.calls.filter(([path]) => path === '/api/anti/start')).toHaveLength(1)
    await act(async () => cache.refetchQueries({ queryKey: ['anti-daemon-status'] }))
    await wait(() => expect(button('Agy ACP 运行中')?.disabled).toBe(false))
    expect(button('Agy ACP 运行中')?.getAttribute('aria-haspopup')).toBe('dialog')
    expect(host.querySelector('[role=img][aria-label="agy 已验证登录"]')).not.toBeNull()
    expect(usageRequests()).toHaveLength(0)
    expect(usageButton.closest('header')).not.toBeNull()
    expect(host.querySelector('[role=group][aria-label="Anti 状态"]')?.contains(usageButton)).toBe(false)
    await act(async () => usageButton.dispatchEvent(new MouseEvent('mouseover', { bubbles: true })))
    expect(quotaDialog()?.textContent).toContain('点击刷新查询剩余额度。')
    expect(usageRequests()).toHaveLength(0)
    usageButton.focus()
    expect(document.activeElement).toBe(usageButton)
    await act(async () => usageButton.click())
    await wait(() => expect(quotaDialog()?.textContent).toContain('42.5%'))
    expect(usageButton.getAttribute('aria-expanded')).toBe('true')
    expect(quotaDialog()?.closest('header')).toBeNull()
    expect(usageRequests()).toHaveLength(1)
    expect(quotaDialog()?.textContent).toContain('Example Model')
    expect(quotaDialog()?.textContent).toContain('周')
    expect(quotaDialog()?.querySelector('[role="progressbar"]')?.getAttribute('aria-valuenow')).toBe('42.5')
    expect(quotaDialog()?.querySelector('time')?.dateTime).toBe('2026-11-20T08:00:00Z')
    expect(document.activeElement).toBe(quotaDialog())
    await act(async () => quotaDialog()?.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })))
    expect(quotaDialog()).toBeNull()
    expect(document.activeElement).toBe(usageButton)
    expect(usageRequests()).toHaveLength(1)
    expect(host.querySelector('output')?.dataset.page).toBe('/anti')
    const accountButton = () => [...host.querySelectorAll('header button')]
      .find(button => button.getAttribute('aria-label')?.startsWith('Agy 账号')) as HTMLButtonElement | undefined
    await wait(() => expect(accountButton()?.getAttribute('aria-label')).toBe('Agy 账号：系统默认'))
    expect(accountButton()?.textContent?.trim()).toBe('系统默认')
    await act(async () => accountButton()!.click())
    const dialog = document.querySelector('[role="dialog"][aria-labelledby="agy-accounts-title"]')
    expect(dialog?.parentElement?.parentElement).toBe(document.body)
    const switchButton = dialog?.querySelector<HTMLButtonElement>('button[aria-label="切换到工作"]')
    expect(switchButton).toBeDefined()
    await act(async () => switchButton!.click())
    await wait(() => expect(dialog?.querySelector('[role="alert"]')?.textContent).toBe('还有运行中的任务'))
    expect(accountButton()?.getAttribute('aria-label')).toBe('Agy 账号：系统默认')
    rejectSwitch = false
    await act(async () => switchButton!.click())
    await wait(() => expect(accountButton()?.getAttribute('aria-label')).toBe('Agy 账号：工作'))
    const workSettingsBtn = dialog?.querySelector<HTMLButtonElement>('button[aria-label="账号设置：工作"]')
    expect(workSettingsBtn).toBeTruthy()
    await act(async () => workSettingsBtn!.click())
    const nameField = dialog?.querySelector<HTMLInputElement>('#agy-edit-name')
    expect(nameField?.value).toBe('工作')
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(nameField, '  主力  ')
      nameField!.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const save = [...dialog!.querySelectorAll('button')].find(button => button.textContent === '保存备注')!
    expect(save.disabled).toBe(false)
    await act(async () => save.click())
    await wait(() => expect(accountButton()?.getAttribute('aria-label')).toBe('Agy 账号：主力'))
    await act(async () => dialog?.querySelector<HTMLButtonElement>('button[aria-label="返回账号列表"]')!.click())
    expect(dialog?.querySelector('#agy-edit-name')).toBeNull()
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it.each(['success', 'auth error'] as const)('creates a project session, sends with model and effort (%s), then renames and deletes it', async outcome => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const base = '/api/anti/sessions'
  const session = { id: 'one', title: '', project: 'demo', workspace: 'D:/demo' }
  const runs: Record<string, unknown>[] = []
  const posted: Record<string, unknown>[] = []
  let created = false
  let catalogUpdated = false
  const other = { id: 'two', title: 'Other session', project: 'other', workspace: 'D:/other' }
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const body = init?.body && JSON.parse(String(init.body))
    if (body && !path.endsWith('/preferences')) posted.push(body)
    const reply = (data: unknown) => ({ ok: true, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === base) {
      if (!body) return reply(created ? [session, other] : [other])
      created = true
      return reply(session)
    }
    if (path === `${base}/two/runs`) return reply([])
    if (path === `${base}/one/preferences` && init?.method === 'PATCH') {
      Object.assign(session, body)
      return reply(session)
    }
    if (path === `${base}/one` && init?.method === 'PATCH') { session.title = body.title; return reply(session) }
    if (path === `${base}/one` && init?.method === 'DELETE') { created = false; return { ok: true, status: 204 } }
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({
      items: [
        { id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' },
        { id: 'gemini-4-hydrogen-low', display_name: 'Gemini 4 Hydrogen (Low)' },
        { id: 'alternate-medium', display_name: 'Alternate (Medium)' },
        { id: 'alternate-low', display_name: 'Alternate (Low)' },
        ...(catalogUpdated ? [{ id: 'gemini-4-neon-xhigh', display_name: 'Gemini 4 Neon (XHigh)' }] : []),
      ]
    })
    if (path === '/api/file-transfer/reply') return { ok: true, status: 204 }
    if (path === `${base}/one/runs`) {
      if (!body) return reply([...runs])
      const run = outcome === 'success'
        ? { ...body, id: 'run', status: 'success', answer: 'Done', artifact: 'D:/legacy/old-archive.md' }
        : {
          ...body, id: 'run', status: 'cli_error', error: 'AUTH_ERROR',
          error_detail: '请先使用官方 Antigravity CLI 登录，再重试。'
        }
      runs.push(run)
      session.title = body.prompt
      return reply(run)
    }
    throw new Error(`Unexpected request: ${path}`)
  }))
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const wait = (check: () => void) => vi.waitFor(async () => {
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
    check()
  })
  const control = (label: string) => document.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`)!
  async function choose(label: string, name: string) {
    await act(async () => control(label).click())
    const item = document.querySelector<HTMLElement>(`[role="option"][title="${name}"]`)
    expect(item?.querySelector('.model-select-label')?.textContent).toContain(name)
    await act(async () => item!.click())
  }
  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await wait(() => expect(host.textContent).toContain('Other project'))
    expect(control('项目目录')).toBeNull()
    await act(async () => control('新建会话').click())
    const dialog = document.querySelector('[role="dialog"]')!
    const create = dialog.querySelector<HTMLButtonElement>('button[type="submit"]')!
    expect(control('项目目录').textContent).toContain('Other project')
    await choose('项目目录', 'Demo project')
    await act(async () => create.click())
    await wait(() => {
      expect(host.querySelector('.ga-page-header')?.textContent).not.toContain(session.workspace)
      expect(control('模型').querySelector(':scope > .model-select-label')?.textContent).toBe('Gemini 4 Hydrogen')
      expect(control('模型').querySelector('[data-anti-effort-badge]')?.textContent).toBe('High')
    })
    await wait(() => expect(cache.getQueryState(['anti-models', 'default'])?.status).toBe('success'))
    const header = host.querySelector('.ga-page-header')!
    expect(header.contains(control('模型'))).toBe(true)
    expect(control('模型').querySelector('svg[data-channel]')).toBeNull()
    expect(control('思考等级')).toBeNull()
    expect(header.contains(control('中转箱'))).toBe(false)
    const transcript = host.querySelector('[data-anti-chat-scroll]')!
    expect(transcript.parentElement?.contains(control('中转箱'))).toBe(true)
    expect(transcript.contains(control('中转箱'))).toBe(false)
    const policyTrigger = control('发送').previousElementSibling?.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')
    expect(policyTrigger?.getAttribute('data-anti-policy')).toBe('accept-edits:full-access')
    expect(policyTrigger?.title).toContain('Turbo')
    expect(policyTrigger?.textContent).toContain('Turbo')
    expect(policyTrigger?.className).toContain('h-10')
    expect(control('发送').previousElementSibling?.className).toContain('mb-0.5')
    expect(control('发送').className).toContain('mb-0.5')
    expect(host.querySelector('[data-file-composer] label[aria-label="添加文件"]')).not.toBeNull()
    expect(transcript.classList.contains('pr-[76px]')).toBe(true)
    expect(transcript.classList.contains('overflow-y-auto')).toBe(true)
    expect(transcript.contains(host.querySelector('[data-file-composer]'))).toBe(false)
    expect(host.querySelector('[data-file-composer] textarea')?.getAttribute('aria-label')).toBe('发给 Agy')
    expect(transcript.getAttribute('tabindex')).toBe('-1')
    async function chooseEffort(level: string) {
      await act(async () => control('模型').click())
      const radio = document.querySelector<HTMLButtonElement>(`[role="radiogroup"][aria-label="思考等级"] [role="radio"][data-anti-effort-option="${level}"]`)
      expect(radio).not.toBeNull()
      await act(async () => radio!.click())
    }
    await choose('模型', 'Alternate')
    expect(control('模型').querySelector('[data-anti-effort-badge]')?.textContent).toBe('Low')
    await chooseEffort('medium')
    if (outcome === 'success') {
      const modelsCallsBeforeFocus = vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes('/api/anti/models') && !String(url).includes('/config')).length
      await act(async () => {
        focusManager.setFocused(false)
        catalogUpdated = true
        cache.setQueryData(['anti-models', 'default'], cache.getQueryData(['anti-models', 'default']), { updatedAt: Date.now() - 61_000 })
        focusManager.setFocused(true)
      })
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })
      const modelsCallsAfterFocus = vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes('/api/anti/models') && !String(url).includes('/config')).length
      expect(modelsCallsAfterFocus).toBe(modelsCallsBeforeFocus)
      await act(async () => {
        await cache.refetchQueries({ queryKey: ['anti-models', 'default'] })
      })
      await wait(() => expect(cache.getQueryData(['anti-models', 'default'])).toMatchObject({
        items: expect.arrayContaining([expect.objectContaining({ id: 'gemini-4-neon-xhigh' })]),
      }))
      expect(control('模型').textContent).toContain('Alternate')
      expect(control('模型').querySelector('[data-anti-effort-badge]')?.textContent).toBe('Med')
      await choose('模型', 'Gemini 4 Neon')
      expect(control('模型').querySelector('[data-anti-effort-badge]')?.textContent).toBe('XHigh')
    }
    const input = host.querySelector('textarea')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, 'Read the project')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await wait(() => expect(control('发送').disabled).toBe(false))
    await act(async () => control('发送').click())
    await wait(() => {
      if (outcome === 'success') expect(host.textContent).toContain('Done')
      else {
        expect(host.textContent).toContain('AUTH_ERROR')
        expect(host.textContent).toContain('请先使用官方 Antigravity CLI 登录，再重试。')
      }
    })
    expect(posted).toEqual([
      {
        project: 'demo',
        model: 'gemini-4-hydrogen-high',
        effort: 'high',
        mode: 'accept-edits',
        permission_mode: 'full-access',
      },
      {
        prompt: 'Read the project',
        model: outcome === 'success' ? 'gemini-4-neon-xhigh' : 'alternate-medium',
        effort: outcome === 'success' ? 'xhigh' : 'medium',
        mode: 'accept-edits',
        permission_mode: 'full-access',
        operation: expect.any(String),
      },
    ])
    const toDocument = host.querySelector<HTMLButtonElement>('button[title="放入中转箱"]') ?? undefined
    const saved = () => vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith('/api/file-transfer/reply'))
    expect(saved()).toEqual([])
    expect(host.textContent).not.toContain('共享产物')
    expect(host.textContent).not.toContain('old-archive.md')
    if (outcome === 'success') {
      expect(host.querySelector('button[title="复制结论"]')?.textContent).toBe('')
      expect(toDocument?.textContent).toBe('')
      await act(async () => toDocument!.click())
      expect(saved()).toHaveLength(1)
      expect(JSON.parse(saved()[0][1]!.body as string)).toEqual({
        text: 'Done', engine: 'anti', session_id: 'one', project: 'demo',
      })
    } else expect(toDocument).toBeUndefined()
    const row = () => host.querySelector('[title="Read the project"]')
    await wait(() => expect(row()).not.toBeNull())
    expect(host.textContent).toContain('Demo project')
    expect(host.textContent).toContain('Other project')
    await act(async () => row()!.dispatchEvent(new MouseEvent('dblclick', { bubbles: true })))
    const title = host.querySelector<HTMLInputElement>('input[aria-label="重命名 Read the project"]')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(title, 'Renamed')
      title.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => title.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })))
    await wait(() => expect(host.textContent).toContain('Renamed'))
    const del = Array.from(host.querySelectorAll<HTMLButtonElement>('button[aria-label]')).find(button => button.getAttribute('aria-label')?.includes('删除 Renamed'))!
    await act(async () => del.click())
    expect(host.textContent).toContain('删除会话？')
    const confirm = host.querySelector<HTMLButtonElement>('[role="alertdialog"] button')!
    expect(confirm.textContent).toBe('确认')
    await act(async () => confirm.click())
    await wait(() => {
      expect(host.querySelector('[aria-current="page"]')?.textContent).toContain(other.title)
      expect(host.textContent).not.toContain('Renamed')
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    focusManager.setFocused(undefined)
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('reloads the final trace even when the first live request is still pending', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const cache = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
  const host = document.createElement('div')
  const root = createRoot(host)
  const events: AntiEvent[] = [
    { seq: 1, type: 'step.update', step: { index: 1, kind: 'tool_call', tool: 'view_file', state: 'ACTIVE' } },
    { seq: 2, type: 'step.update', step: { index: 1, kind: 'tool_call', state: 'DONE', duration_seconds: 1 } },
    { seq: 3, type: 'step.update', step: { index: 2, kind: 'planner_response', text_delta: '先读取文件' } },
    { seq: 4, type: 'message.delta', text: '正文' },
  ]
  const loadEvents = vi.fn<(signal: AbortSignal) => Promise<AntiEvent[]>>()
    .mockImplementationOnce(signal => new Promise((_, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true })
    }))
    .mockResolvedValue(events)
  const onEventsChanged = vi.fn()
  const render = (active: boolean, runKey: string) => act(async () => root.render(
    <QueryClientProvider client={cache}>
      <AntiTaskProgress key={runKey} runKey={runKey} active={active} loadEvents={loadEvents} onEventsChanged={onEventsChanged}>
        {partial => <div data-testid="answer">{partial}</div>}
      </AntiTaskProgress>
    </QueryClientProvider>,
  ))
  try {
    await render(true, 'live')
    expect(loadEvents).toHaveBeenCalledTimes(1)
    const liveSignal = loadEvents.mock.calls[0][0]
    await render(false, 'live')
    expect(loadEvents).toHaveBeenCalledTimes(2)
    expect(liveSignal.aborted).toBe(true)
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
    // Collapsed <details> does not mount hidden step DOM until expanded.
    expect(host.querySelectorAll('ol li')).toHaveLength(0)
    const liveDetails = host.querySelector('details')!
    await act(async () => {
      liveDetails.open = true
      liveDetails.dispatchEvent(new Event('toggle'))
    })
    const steps = host.querySelectorAll('ol li')
    expect(steps).toHaveLength(2)
    expect(steps[0].textContent).toContain('读取文件')
    expect(steps[0].textContent).toContain('已完成')
    expect(steps[1].textContent).toContain('先读取文件')
    expect(host.querySelector('[data-testid="answer"]')?.textContent).toBe('正文')
    await render(false, 'historical')
    expect(loadEvents).toHaveBeenCalledTimes(2)
    const details = host.querySelector('details')!
    await act(async () => {
      details.open = true
      details.dispatchEvent(new Event('toggle'))
    })
    expect(loadEvents).toHaveBeenCalledTimes(3)
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    vi.unstubAllGlobals()
  }
})

it('supports profile capture/delete, gateway stop/restart, quota pool reset, and SSE streaming', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  let gatewayState = 'ready'
  let profilesList: Array<Record<string, unknown>> = [
    {
      id: 'default',
      name: '系统默认',
      has_credentials: true,
      auth_state: 'authenticated',
      usage: {
        checked_at: '2026-11-20T08:00:00Z',
        min_remaining_pct: 65,
        rows: [
          { model: 'Gemini 4', limit: 'Five Hour Limit Remaining', remaining_pct: 80, resets_at: '2026-11-20T08:00:00Z' },
          { model: 'Gemini 4', limit: 'Weekly Limit Remaining', remaining_pct: 65, resets_at: '2026-11-20T08:00:00Z' },
        ],
      },
    },
    { id: 'work', name: '工作', has_credentials: false, auth_state: 'login_required' },
  ]
  let pools: Array<Record<string, unknown>> = [{
    model_group: 'gemini-4',
    display_name: 'Gemini 4',
    status: 'cooling_down',
    cooldown_remaining_seconds: 30,
    window_5h_pct: 64,
    window_7d_pct: 28,
  }]

  const fetchMock = vi.fn(async (path: string, init?: RequestInit) => {
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/anti/status') {
      return reply({ state: gatewayState, agy_available: true, auth_state: 'authenticated' })
    }
    if (path === '/api/anti/stop') {
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('stop-anti')
      gatewayState = 'stopped'
      return reply({ state: 'stopped' })
    }
    if (path === '/api/anti/restart') {
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('restart-anti')
      gatewayState = 'ready'
      return reply({ state: 'ready', agy_available: true, auth_state: 'authenticated' })
    }
    if (path === '/api/anti/account-usage') return reply(profilesList[0].usage)
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/profiles') {
      return reply({ active: 'default', profiles: profilesList })
    }
    if (path === '/api/anti/profiles/capture') {
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('manage-agy-profiles')
      const body = JSON.parse(String(init?.body))
      const created = { id: 'cloned', name: body.name, has_credentials: true, auth_state: 'authenticated' }
      profilesList = [...profilesList, created]
      return reply(created)
    }
    if (path === '/api/anti/profiles/work' && init?.method === 'DELETE') {
      profilesList = profilesList.filter(p => p.id !== 'work')
      return reply(undefined, 204)
    }
    if (path === '/api/anti/quota') {
      return reply(pools)
    }
    if (path === '/api/anti/stats?today=true') {
      return reply({
        window_hours: 24,
        total_runs: 5,
        success_runs: 4,
        failed_runs: 1,
        rate_limited_runs: 0,
        total_tokens: 12000,
        model_calls: 19,
        tokens_per_sec: 72.4,
        cache_hit_ratio: 0.4,
        estimated_cost_usd: 0.1,
      })
    }
    if (path === '/api/anti/logs?lines=80') {
      return reply({ lines: ['[INFO] AntiCLI ready'], log_path: 'C:/data/logs/anticli-daemon.log' })
    }
    if (path === '/api/anti/profiles/cloned/logout') {
      profilesList = profilesList.map(p => p.id === 'cloned' ? { id: 'cloned', name: '克隆号', has_credentials: false } : p)
      return reply({ id: 'cloned', name: '克隆号', has_credentials: false })
    }
    if (path === '/api/anti/breaker/reset') {
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('manage-anti-gateway')
      pools = [{ model_group: 'gemini-4', display_name: 'Gemini 4', status: 'normal', cooldown_remaining_seconds: 0, window_5h_pct: 64, window_7d_pct: 28 }]
      return reply(undefined, 204)
    }
    if (path === '/api/anti/sessions') return reply([])
    throw new Error(`Unexpected request: ${path}`)
  })
  vi.stubGlobal('fetch', fetchMock)

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 0)) })

  try {
    await act(async () => root.render(
      <MemoryRouter initialEntries={['/anti']}>
        <QueryClientProvider client={cache}>
          <AntiChat />
        </QueryClientProvider>
      </MemoryRouter>,
    ))
    await flush()

    // Gateway restart & stop buttons work directly from the header
    const restartBtn = host.querySelector('button[aria-label="重置 Agy 运行时"]') as HTMLButtonElement
    expect(restartBtn).toBeTruthy()
    await act(async () => { restartBtn.click() })
    await flush()

    // Quota button displays cached percentage, auto-loads usage stats, and surfaces 429 cooldown unlock only when cooling down
    const usageBtn = host.querySelector('button[aria-label="检测反重力额度"]') as HTMLButtonElement
    await act(async () => { usageBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(document.body.textContent).toContain('65%')
      expect(document.body.textContent).toContain('触发 429 冷却')
      expect(document.body.textContent).toContain('Gemini 4 30s')
      expect(document.body.textContent).toContain('今日对话 5 (成功 4) · 调用 19')
      expect(document.body.textContent).toContain('12k tok · 72.4 tok/s · 缓存 40%')
    })
    expect(document.body.textContent).not.toContain('查看本地配额池')
    expect(document.body.textContent).not.toContain('5h 窗口 64%')
    const unlockBtn = [...document.body.querySelectorAll('button')].find(b => b.textContent === '提前解锁') as HTMLButtonElement
    await act(async () => { unlockBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(document.body.querySelector('[data-anti-cooldown-alert]')).toBeNull()
      expect(document.body.textContent).toContain('今日对话 5 (成功 4) · 调用 19')
    })

    await act(async () => { usageBtn.click() })

    // Runtime diagnostics dropdown on top-left status badge hosts ACP 日志
    const diagBtn = host.querySelector<HTMLButtonElement>('button[aria-label="Agy ACP 运行中"]')!
    await act(async () => { diagBtn.click() })
    await flush()
    const logsBtn = [...document.body.querySelectorAll('button')].find(b => b.textContent === 'ACP 日志') as HTMLButtonElement
    await act(async () => { logsBtn.click() })
    await flush()
    expect(document.body.textContent).toContain('[INFO] AntiCLI ready')
    const closeDiagBtn = [...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === '关闭') as HTMLButtonElement
    await act(async () => { closeDiagBtn.click() })
    await flush()

    // Profile dropdown: layered account list (system default omitted) + top-right add view + per-account settings (logout & delete)
    const accountsBtn = [...host.querySelectorAll('button')].find(b => b.getAttribute('aria-label')?.startsWith('Agy 账号：')) as HTMLButtonElement
    await act(async () => { accountsBtn.click() })
    await flush()
    expect(document.body.querySelector('[role="tab"]')).toBeNull()
    expect(document.body.querySelector('[data-account-card="default"]')).toBeNull()
    expect(document.body.querySelector('[data-account-card="work"]')).not.toBeNull()
    expect(document.body.querySelector('button[aria-label="账号管理设置"]')).toBeNull()

    const addAccountBtn = document.body.querySelector<HTMLButtonElement>('button[aria-label="添加账号"]')!
    await act(async () => { addAccountBtn.click() })
    await flush()

    const nameInput = document.body.querySelector('#agy-profile-name') as HTMLInputElement
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    await act(async () => {
      setValue.call(nameInput, '克隆号')
      nameInput.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const captureBtn = [...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === '从当前登录另存') as HTMLButtonElement
    await act(async () => { captureBtn.click() })
    await flush()
    expect(profilesList.some(p => p.name === '克隆号')).toBe(true)

    const confirmProfileSpy = vi.spyOn(dialog, 'confirm').mockResolvedValue(true)
    try {
      await act(async () => {
        document.body.querySelector<HTMLButtonElement>('button[aria-label="账号设置：克隆号"]')!.click()
      })
      await flush()
      const logoutBtn = document.body.querySelector('button[aria-label="清除凭据：克隆号"]') as HTMLButtonElement
      await act(async () => { logoutBtn.click() })
      await flush()
      expect(confirmProfileSpy).toHaveBeenCalledWith(
        '清除账号凭据？',
        expect.stringContaining('克隆号'),
        expect.objectContaining({ tone: 'danger' }),
      )
      expect(profilesList.find(p => p.id === 'cloned')?.has_credentials).toBe(false)

      await act(async () => {
        document.body.querySelector<HTMLButtonElement>('button[aria-label="返回账号列表"]')!.click()
      })
      await flush()
      await act(async () => {
        document.body.querySelector<HTMLButtonElement>('button[aria-label="账号设置：工作"]')!.click()
      })
      await flush()
      const delBtn = document.body.querySelector('button[aria-label="删除账号：工作"]') as HTMLButtonElement
      await act(async () => { delBtn.click() })
      await flush()
      expect(confirmProfileSpy).toHaveBeenCalledWith(
        '删除账号？',
        expect.stringContaining('工作'),
        expect.objectContaining({ tone: 'danger' }),
      )
      expect(profilesList.some(p => p.id === 'work')).toBe(false)
    } finally {
      confirmProfileSpy.mockRestore()
    }

    // Close profile modal and stop gateway; offline cached quota remains available when opened
    const closeModalBtn = [...document.body.querySelectorAll('button')].find(b => b.textContent === '关闭') as HTMLButtonElement
    await act(async () => { closeModalBtn.click() })
    await flush()

    const stopBtn = host.querySelector('button[aria-label="停止 Agy 运行时"]') as HTMLButtonElement
    expect(stopBtn.closest('[data-anti-runtime-controls]')).not.toBeNull()
    expect(stopBtn.textContent?.trim()).toBe('')
    expect(stopBtn.querySelector('svg')).not.toBeNull()
    expect(stopBtn.className).toContain('ga-btn-icon-danger')
    await act(async () => { stopBtn.click() })
    await flush()
    expect(host.textContent).toContain('启用 Agy')
    await act(async () => { usageBtn.click() })
    await flush()
    expect(document.body.textContent).toContain('缓存 ')
    expect(document.body.textContent).toContain('65%')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('streams live events via EventSource when streamUrl is provided', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  let activeSource: {
    onopen: (() => void) | null
    onmessage: ((event: MessageEvent<string>) => void) | null
    close: ReturnType<typeof vi.fn>
  } | null = null
  class FakeEventSource {
    onopen: (() => void) | null = null
    onmessage: ((event: MessageEvent<string>) => void) | null = null
    onerror: (() => void) | null = null
    close = vi.fn()
    addEventListener = vi.fn()
    constructor(_url: string) {
      activeSource = this
    }
  }
  vi.stubGlobal('EventSource', FakeEventSource)

  const cache = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity } } })
  const host = document.createElement('div')
  const root = createRoot(host)
  const loadEvents = vi.fn<(signal: AbortSignal) => Promise<AntiEvent[]>>().mockResolvedValue([])
  const onEventsChanged = vi.fn()

  try {
    await act(async () => root.render(
      <QueryClientProvider client={cache}>
        <AntiTaskProgress
          runKey="sse-run"
          active
          loadEvents={loadEvents}
          streamUrl="/api/anti/sessions/s1/runs/r1/events/stream"
          onEventsChanged={onEventsChanged}
        >
          {partial => <div data-testid="sse-answer">{partial}</div>}
        </AntiTaskProgress>
      </QueryClientProvider>,
    ))
    expect(activeSource).not.toBeNull()
    await act(async () => {
      activeSource?.onopen?.()
      activeSource?.onmessage?.(new MessageEvent('message', {
        data: JSON.stringify({ seq: 1, type: 'message.delta', text: '流式回复片段' }),
      }))
    })
    expect(host.querySelector('[data-testid="sse-answer"]')?.textContent).toBe('流式回复片段')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    vi.unstubAllGlobals()
  }
})

it('uploads and submits attachments in AgyChat composer even without text', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const originalCreateObjectURL = URL.createObjectURL
  const originalRevokeObjectURL = URL.revokeObjectURL
  URL.createObjectURL = vi.fn(() => 'blob:shot')
  URL.revokeObjectURL = vi.fn()
  const session = { id: 'att-s1', title: '', project: 'demo', workspace: 'D:/demo' }
  const runs: Record<string, unknown>[] = []
  const posted: Record<string, unknown>[] = []
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/anti/status') return reply({ state: 'ready', agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs` && !init?.body) return reply([...runs])
    if (path === '/api/upload') {
      return reply({
        file_id: 'img-1',
        name: 'shot.png',
        path: 'C:/uploads/img-1.png',
        url: '/api/files/img-1.png',
        mime: 'image/png',
        size: 42,
      })
    }
    if (path === `/api/anti/sessions/${session.id}/runs` && init?.body) {
      const body = JSON.parse(String(init.body))
      posted.push(body)
      const run = { ...body, id: 'run-att', status: 'success', answer: '看到了截图' }
      runs.push(run)
      return reply(run)
    }
    throw new Error(`Unexpected request: ${path}`)
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 0)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await flush()

    const fileInput = host.querySelector<HTMLInputElement>('[data-file-composer] input[type="file"]')!
    expect(fileInput).toBeTruthy()
    const file = new File(['png-data'], 'shot.png', { type: 'image/png' })
    Object.defineProperty(fileInput, 'files', { value: [file], configurable: true })
    await act(async () => {
      fileInput.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await flush()

    expect(host.querySelector('[data-file-composer] [data-attachment-kind="image"] img')).toBeTruthy()
    const sendBtn = host.querySelector<HTMLButtonElement>('button[aria-label="发送"]')!
    expect(sendBtn.disabled).toBe(false)

    await act(async () => { sendBtn.click() })
    await flush()

    expect(posted).toHaveLength(1)
    expect(posted[0]).toMatchObject({
      prompt: '',
      attachments: [{
        path: 'C:/uploads/img-1.png',
        name: 'shot.png',
        source: 'managed_upload',
        size: 42,
      }],
    })
    expect(host.textContent).toContain('看到了截图')
    expect(host.querySelector('[data-anti-chat-scroll] img[alt="shot.png"]')).toBeTruthy()
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    URL.createObjectURL = originalCreateObjectURL
    URL.revokeObjectURL = originalRevokeObjectURL
    vi.unstubAllGlobals()
  }
})

it('shows external gateway lock and login_required / unavailable banners clearly', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  let statusPayload: Record<string, unknown> = {
    state: 'ready',
    agy_available: true,
    auth_state: 'login_required',
    managed: false,
    port: 8787,
    version: '0.2.0',
  }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/anti/status') return reply(statusPayload)
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/sessions') return reply([])
    throw new Error(`Unexpected request: ${path}`)
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 0)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await flush()

    expect(host.textContent).toContain('当前 Agy 账号尚未登录或凭据已过期')
    const stopBtn = host.querySelector<HTMLButtonElement>('button[aria-label="停止 Agy 运行时"]')!
    const restartBtn = host.querySelector<HTMLButtonElement>('button[aria-label="重置 Agy 运行时"]')!
    expect(stopBtn.textContent?.trim()).toBe('')
    expect(restartBtn.textContent?.trim()).toBe('')
    expect(stopBtn.disabled).toBe(true)
    expect(restartBtn.disabled).toBe(true)

    const loginBtn = [...host.querySelectorAll('button')].find(b => b.textContent === '去登录账号') as HTMLButtonElement
    await act(async () => { loginBtn.click() })
    await flush()
    expect(document.body.querySelector('[aria-labelledby="agy-accounts-title"]')).not.toBeNull()
    const closeAccBtn = [...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === '关闭') as HTMLButtonElement
    await act(async () => { closeAccBtn.click() })
    await flush()

    const extBadgeBtn = host.querySelector<HTMLButtonElement>('button[aria-label="外部 Agy 运行中"]')!
    await act(async () => { extBadgeBtn.click() })
    await flush()
    expect(document.body.querySelector('[role="dialog"][aria-label="Agy 运行时诊断"]')?.textContent).toContain('外部运行中')
    const closeBtn = [...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === '关闭') as HTMLButtonElement
    await act(async () => { closeBtn.click() })
    await flush()

    statusPayload = { state: 'unavailable', detail: '本机端口 8787 健康检查超时' }
    await act(async () => { await cache.refetchQueries({ queryKey: ['anti-daemon-status'] }) })
    await flush()
    expect(host.textContent).toContain('本机端口 8787 健康检查超时')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('supports Edit mode switching, permission policy selection, and interactive ACP approval', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 'acp-s1', title: 'Edit flow', project: 'demo', workspace: 'D:/demo' }
  const approvalId = 'b'.repeat(32)
  const runs: Record<string, unknown>[] = []
  const approvalCalls: Record<string, unknown>[] = []
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/anti/status') return reply({ state: 'ready', agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs` && !init?.body) return reply([...runs])
    if (path === `/api/anti/sessions/${session.id}/runs` && init?.body) {
      const body = JSON.parse(String(init.body))
      const run = {
        ...body,
        id: 'run-edit-1',
        status: 'running',
        approval: {
          id: approvalId,
          title: 'Run shell command',
          details: 'pytest tests/',
          prompt_type: 'approval',
          tool_kind: 'execute',
          allow_always: true,
          security_warning: 'Will run commands automatically in this session',
        },
      }
      runs.push(run)
      return reply(run)
    }
    if (path === `/api/anti/sessions/${session.id}/runs/run-edit-1` && !init?.body) {
      return reply(runs[0])
    }
    if (path === `/api/anti/sessions/${session.id}/runs/run-edit-1/events`) return reply([])
    if (path === `/api/anti/sessions/${session.id}/runs/run-edit-1/approval`) {
      const body = JSON.parse(String(init?.body))
      approvalCalls.push(body)
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('approve-agy')
      runs[0] = { ...runs[0], status: 'success', answer: '测试已全部通过', approval: null }
      return reply(runs[0])
    }
    if (path === '/api/anti/permissions/allowlist') return reply({ rules: [] })
    throw new Error(`Unexpected request: ${path}`)
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 0)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await flush()

    const policyBtn = host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')!
    expect(policyBtn.getAttribute('data-anti-policy')).toBe('accept-edits:full-access')
    expect(policyBtn.title).toContain('Turbo')
    await act(async () => { policyBtn.click() })
    await flush()

    const policyOptions = [...host.querySelectorAll<HTMLButtonElement>('[role="listbox"][aria-label="执行与审批模式选项"] [role="option"]')]
    expect(policyOptions).toHaveLength(2)
    expect(policyOptions.map(b => b.textContent)).toEqual([
      expect.stringContaining('Turbo'),
      expect.stringContaining('Auto'),
    ])
    const autoAcceptOpt = policyOptions.find(b => b.textContent?.includes('Auto'))!
    await act(async () => { autoAcceptOpt.click() })
    await flush()
    expect(policyBtn.getAttribute('data-anti-policy')).toBe('accept-edits:auto-accept-edits')

    const input = host.querySelector('textarea')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, 'Run tests')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const sendBtn = host.querySelector<HTMLButtonElement>('button[aria-label="发送"]')!
    await act(async () => { sendBtn.click() })
    await flush()

    expect(runs[0]).toMatchObject({ mode: 'accept-edits', permission_mode: 'auto-accept-edits' })
    const scrollArea = host.querySelector('[data-anti-chat-scroll]')!
    expect(scrollArea.querySelector('[data-anti-turn="0"] p[role="status"]')).toBeNull()
    const dock = host.querySelector('[data-anti-approval-dock]')!
    expect(dock).not.toBeNull()
    expect(scrollArea.contains(dock)).toBe(false)
    expect(scrollArea.querySelector('[data-anti-approval-inline-hint]')?.textContent).toContain('Run shell command')
    expect(dock.textContent).toContain('Run shell command')
    expect(dock.textContent).toContain('Will run commands automatically in this session')
    expect(host.querySelector('textarea')?.placeholder).toContain('等待上方审批确认')

    const toggleDetailBtn = dock.querySelector<HTMLButtonElement>('button[aria-label="收起审批详情"]')!
    await act(async () => { toggleDetailBtn.click() })
    await flush()
    expect(dock.textContent).not.toContain('Will run commands automatically in this session')
    expect(dock.querySelector('button[aria-label="展开审批详情"]')).not.toBeNull()

    const jumpDockBtn = [...scrollArea.querySelectorAll<HTMLButtonElement>('[data-anti-approval-inline-hint] button')]
      .find(b => b.textContent === '查看下方操作栏')!
    await act(async () => { jumpDockBtn.click() })
    await flush()
    expect(dock.textContent).toContain('Will run commands automatically in this session')

    const allowAlwaysBtn = [...dock.querySelectorAll('button')].find(b => b.textContent === '本会话始终允许') as HTMLButtonElement
    await act(async () => { allowAlwaysBtn.click() })
    await flush()

    expect(approvalCalls).toEqual([{ approval_id: approvalId, decision: 'allow_always' }])
    expect(host.querySelector('[data-anti-approval-dock]')).toBeNull()
    expect(host.textContent).toContain('测试已全部通过')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('wires slash commands, ACP session reset, run usage footer, quota calibration, interaction questions, and code login', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = {
    id: 'full-s1',
    title: 'Full ACP',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    acp_connected: true,
  }
  const qApprovalId = 'c'.repeat(32)
  const runs: Record<string, unknown>[] = [{
    id: 'run-hist',
    operation: 'op-hist',
    prompt: 'Earlier edit',
    status: 'success',
    answer: '已完成初始化修改',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    usage: { input_tokens: 120, output_tokens: 30, cache_read_tokens: 60, thinking_tokens: 0 },
  }]
  const eventsCalled: string[] = []
  let calibratedPct: number | null = null
  let codeSubmitted = ''
  let codeStatusCalls = 0
  let holdCodeStatus = false
  let releaseCodeStatus: (() => void) | null = null
  let commandItems = [
    { name: 'plan', description: '先生成方案', hint: '<goal>' },
    { name: 'teamwork', description: 'Coordinate multiple autonomous agents together' },
    { name: 'schedule', description: 'Run a scheduled prompt' },
  ]
  const approvalCalls: Record<string, unknown>[] = []
  let usageCalls = 0

  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/anti/status') return reply({ state: 'ready', agy_available: true, auth_state: 'authenticated', version: '1.5.14' })
    if (path === '/api/anti/profiles') return reply({
      active: 'work',
      profiles: [
        { id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' },
        { id: 'work', name: '工作', has_credentials: true, auth_state: 'authenticated' },
      ],
    })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/commands') return reply({ items: commandItems })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/account-usage') {
      usageCalls += 1
      if (usageCalls === 1) {
        return reply({
          state: 'authenticated',
          rows: [{ model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 100, resets_at: null }],
        })
      }
      return reply({
        state: 'unverified',
        rows: [],
        detail: '本地登录凭据已过期，请先发起一次对话或重新登录以续期。',
      })
    }
    if (path === `/api/anti/sessions/${session.id}/runs` && !init?.body) return reply([...runs])
    if (path === `/api/anti/sessions/${session.id}/runs` && init?.body) {
      const body = JSON.parse(String(init.body))
      const next = {
        ...body,
        id: 'run-q',
        status: 'running',
        approval: {
          id: qApprovalId,
          title: 'Agy 提问',
          details: '请选择目标分支',
          prompt_type: 'question',
          tool_kind: 'other',
          allow_always: false,
          question: {
            question: '请选择目标分支',
            options: [{ id: 'main', label: 'main 分支' }, { id: 'dev', label: 'dev 分支' }],
          },
        },
      }
      runs.push(next)
      return reply(next)
    }
    if (path === `/api/anti/sessions/${session.id}/runs/run-q` && !init?.body) return reply(runs[1])
    if (path.endsWith('/events')) {
      eventsCalled.push(path)
      return reply([])
    }
    if (path === `/api/anti/sessions/${session.id}/runs/run-q/approval`) {
      const body = JSON.parse(String(init?.body))
      approvalCalls.push(body)
      runs[1] = { ...runs[1], status: 'success', answer: '已按 dev 分支处理', approval: null }
      return reply(runs[1])
    }
    if (path === '/api/anti/quota') {
      return reply([{
        model_group: 'gemini-4',
        display_name: 'Gemini 4',
        status: 'normal',
        cooldown_remaining_seconds: 0,
        window_5h_pct: 40,
        window_7d_pct: 20,
        calibrated_remaining_pct: calibratedPct,
        estimated_cost_7d_usd: 0.42,
      }])
    }
    if (path === '/api/anti/stats?today=true') {
      return reply({
        window_hours: 24, total_runs: 2, success_runs: 2, failed_runs: 0,
        rate_limited_runs: 0, total_tokens: 150, cache_hit_ratio: 0.5, estimated_cost_usd: 0.12,
      })
    }
    if (path === '/api/anti/quota/calibrate') {
      const body = JSON.parse(String(init?.body))
      calibratedPct = body.remaining_pct
      return reply({
        model_group: 'gemini-4',
        display_name: 'Gemini 4',
        status: 'normal',
        cooldown_remaining_seconds: 0,
        calibrated_remaining_pct: calibratedPct,
      })
    }
    if (path === '/api/anti/profiles/work/login/start') {
      return reply({
        flow_id: 'flow-1',
        profile_id: 'work',
        phase: 'waiting_code',
        authorization_url: 'https://accounts.google.com/o/oauth2/auth?client_id=test',
        error: null,
      })
    }
    if (path === '/api/anti/profiles/login/submit/flow-1') {
      codeSubmitted = JSON.parse(String(init?.body)).code
      return reply({ flow_id: 'flow-1', profile_id: 'work', phase: 'completed', authorization_url: null, error: null })
    }
    if (path === '/api/anti/profiles/login/status/flow-1') {
      codeStatusCalls += 1
      if (holdCodeStatus) {
        await new Promise<void>(resolve => { releaseCodeStatus = resolve })
      }
      return reply({ flow_id: 'flow-1', profile_id: 'work', phase: 'waiting_code', authorization_url: 'https://accounts.google.com/o/oauth2/auth?client_id=test', error: null })
    }
    throw new Error(`Unexpected request: ${path}`)
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 0)) })
  const wait = (check: () => void) => vi.waitFor(async () => {
    await flush()
    check()
  })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await wait(() => expect(host.textContent).toContain('120 in · 30 out · 缓存 50%'))

    // 1. History run badge & token usage footer
    expect(host.textContent).toContain('Auto')

    // 2. Duplicate header buttons ("重连 ACP 会话", "压缩会话上下文", "同步上游模型") are removed from header
    expect(host.querySelector('button[aria-label="重连 ACP 会话"]')).toBeNull()
    expect(host.querySelector('button[aria-label="压缩会话上下文"]')).toBeNull()
    expect(host.querySelector('button[aria-label="同步上游模型"]')).toBeNull()

    // 3. Quota popover untouched reset display ("满额未消耗"), manual refresh button, detail diagnostic & compact 24h stats without cooldown alert
    const usageBtn = host.querySelector<HTMLButtonElement>('button[aria-label="检测反重力额度"]')!
    await act(async () => { usageBtn.click() })
    await flush()
    expect(document.body.textContent).toContain('满额未消耗')
    expect(document.body.textContent).toContain('今日对话 2 (成功 2)')
    expect(document.body.textContent).toContain('150 tok · 缓存 50%')
    expect(document.body.querySelector('[data-anti-cooldown-alert]')).toBeNull()
    expect(document.body.textContent).not.toContain('查看本地配额池')
    const refreshQuotaBtn = document.body.querySelector<HTMLButtonElement>('button[aria-label="刷新反重力额度"]')!
    expect(refreshQuotaBtn).not.toBeNull()
    await act(async () => { refreshQuotaBtn.click() })
    await flush()
    expect(usageCalls).toBe(2)
    expect(document.body.textContent).toContain('本地登录凭据已过期')

    // 4. Native slash command picker (typing '/' filters blocked/low-frequency items & Enter selects) & interaction_* question card
    expect(host.querySelector('button[aria-label="插入原生命令"]')).toBeNull()
    const textarea = host.querySelector('textarea')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '/')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await vi.waitFor(async () => {
      await flush()
      const menuText = host.querySelector('[role="listbox"][aria-label="Agy 原生命令"]')?.textContent ?? ''
      expect(menuText).toContain('/plan')
      expect(menuText).toContain('已折叠 1 个低频命令')
      expect(menuText).not.toContain('/schedule')
      expect(menuText).not.toContain('/teamwork')
    })

    for (const key of ['Enter', 'Tab']) {
      const combo = new KeyboardEvent('keydown', { key, shiftKey: true, bubbles: true, cancelable: true })
      await act(async () => { textarea.dispatchEvent(combo) })
      expect(combo.defaultPrevented).toBe(false)
      expect(textarea.value).toBe('/')
    }

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '/team')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await flush()
    expect(host.querySelector('[role="listbox"][aria-label="Agy 原生命令"]')?.textContent).toContain('/teamwork')
    expect(host.querySelector('[role="listbox"][aria-label="Agy 原生命令"]')?.textContent).toContain('多 Agent 协作拆解大型任务')

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '/pl')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await flush()
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    await flush()
    expect(textarea.value).toBe('/plan ')

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '/')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await flush()
    const planOption = [...host.querySelectorAll('[role="listbox"][aria-label="Agy 原生命令"] button')].find(b => b.textContent?.includes('/plan')) as HTMLButtonElement
    await act(async () => { planOption.click() })
    await flush()
    expect(textarea.value).toBe('/plan ')

    commandItems = []
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '/')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await vi.waitFor(async () => {
      await flush()
      const emptyMenu = host.querySelector('[role="listbox"][aria-label="Agy 原生命令"]')
      expect(emptyMenu?.textContent).toContain('当前没有可用的原生命令')
      expect(emptyMenu?.querySelector('[role="option"]')).toBeNull()
    })
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    })
    await flush()
    expect(host.querySelector('[role="listbox"][aria-label="Agy 原生命令"]')).toBeNull()

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '/plan ')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await flush()

    const sendBtn = host.querySelector<HTMLButtonElement>('button[aria-label="发送"]')!
    await act(async () => { sendBtn.click() })
    await flush()
    const qDock = host.querySelector('[data-anti-approval-dock]')!
    expect(host.querySelector('[data-anti-chat-scroll]')!.contains(qDock)).toBe(false)
    expect(qDock.textContent).toContain('请选择目标分支')
    const devChoice = [...qDock.querySelectorAll('button')].find(b => b.textContent === 'dev 分支') as HTMLButtonElement
    await act(async () => { devChoice.click() })
    await flush()
    expect(approvalCalls).toEqual([{ approval_id: qApprovalId, decision: 'allow', option_id: 'dev' }])
    expect(host.textContent).toContain('已按 dev 分支处理')

    // 5. In-app Google code login flow in AntiAgyProfiles
    const accBtn = [...host.querySelectorAll('button')].find(b => b.getAttribute('aria-label')?.startsWith('Agy 账号：')) as HTMLButtonElement
    await act(async () => { accBtn.click() })
    await flush()
    await act(async () => {
      document.body.querySelector<HTMLButtonElement>('button[aria-label="账号设置：工作"]')!.click()
    })
    await flush()
    const codeLoginBtn = document.body.querySelector<HTMLButtonElement>('button[aria-label="授权码登录：工作"]')!
    await act(async () => { codeLoginBtn.click() })
    await flush()
    expect(document.body.textContent).toContain('https://accounts.google.com/o/oauth2/auth?client_id=test')
    const refreshCodeBtn = document.body.querySelector<HTMLButtonElement>('button[aria-label="刷新授权状态"]')!
    const statusCallsBefore = codeStatusCalls
    holdCodeStatus = true
    await act(async () => {
      refreshCodeBtn.click()
      refreshCodeBtn.click()
    })
    expect(codeStatusCalls).toBe(statusCallsBefore + 1)
    expect(refreshCodeBtn.disabled).toBe(true)
    expect(refreshCodeBtn.textContent?.trim()).toBe('刷新中…')
    holdCodeStatus = false
    await act(async () => { releaseCodeStatus?.(); await Promise.resolve() })
    await flush()
    expect(refreshCodeBtn.disabled).toBe(false)
    expect(refreshCodeBtn.textContent?.trim()).toBe('刷新')
    const codeInput = document.body.querySelector<HTMLInputElement>('input[aria-label="Google 授权码"]')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(codeInput, 'auth-code-xyz')
      codeInput.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const submitCodeBtn = [...document.body.querySelectorAll('button')].find(b => b.textContent === '提交授权码') as HTMLButtonElement
    await act(async () => { submitCodeBtn.click() })
    await flush()
    expect(codeSubmitted).toBe('auth-code-xyz')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('shows cooldown badge on profiles and offers account switch CTA when submit hits 429', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's-429', title: 'Cooldown test', project: 'demo', workspace: 'D:/demo' }
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const reply = (data: unknown, status = 200) =>
      ({ ok: status < 400, status, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({
      active: 'default',
      profiles: [
        { id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated', cooldown_seconds: 45 },
        { id: 'backup', name: '备用账号', has_credentials: true, auth_state: 'authenticated' },
      ],
    })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-429/runs' && !init?.body) return reply([])
    if (path === '/api/anti/sessions/s-429/runs' && init?.method === 'POST') {
      return reply({ detail: '当前账号处于风控冷却期（剩余 45 秒）' }, 429)
    }
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })
  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await flush()
    const textarea = host.querySelector('textarea')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, 'hello')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const sendBtn = host.querySelector<HTMLButtonElement>('button[aria-label="发送"]')!
    await act(async () => { sendBtn.click() })
    await flush()
    expect(host.textContent).toContain('切换可用账号')
    const switchCta = [...host.querySelectorAll('button')].find(b => b.textContent === '切换可用账号') as HTMLButtonElement
    await act(async () => { switchCta.click() })
    await flush()
    expect(document.body.textContent).toContain('风控冷却 45s')
    expect(document.body.textContent).toContain('备用账号')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('shows iconic right-side transcript navigation dock in AntiChat when scrolled away from bottom', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's-nav', title: 'Nav test', project: 'demo', workspace: 'D:/demo' }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-nav/runs') {
      return reply([
        { id: 'r1', operation: 'op1', prompt: 'First turn', status: 'success', answer: 'First answer', mode: 'plan', permission_mode: 'approval-required' },
        { id: 'r2', operation: 'op2', prompt: 'Second turn', status: 'success', answer: 'Second answer', mode: 'plan', permission_mode: 'approval-required' },
      ])
    }
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })
  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.textContent).toContain('Second turn')
    })
    expect(host.querySelector('[aria-label="对话位置导航"]')).toBeNull()
    expect(host.querySelector('[aria-label="多轮会话选择器"]')).not.toBeNull()
    expect(host.querySelectorAll('[aria-label="多轮会话选择器"] button')).toHaveLength(2)
    const scroller = host.querySelector('[data-anti-chat-scroll]') as HTMLDivElement
    Object.defineProperties(scroller, {
      scrollHeight: { configurable: true, value: 2000 },
      clientHeight: { configurable: true, value: 500 },
      scrollTop: { configurable: true, writable: true, value: 100 },
    })
    await act(async () => { scroller.dispatchEvent(new Event('scroll')) })
    await vi.waitFor(() => {
      expect(host.querySelector('[aria-label="对话位置导航"]')).not.toBeNull()
    })
    expect(host.querySelector('button[aria-label="跳到底部"]')?.textContent?.trim()).toBe('')
    expect(host.querySelector('button[aria-label="上一节"]')?.textContent?.trim()).toBe('')
    expect(host.querySelector('button[aria-label="下一节"]')?.textContent?.trim()).toBe('')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('renders chat-aligned bubble chrome, external metadata, floating slash popover, and persistent session drafts', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const sessions = [
    { id: 's-1', title: 'Session One', project: 'demo', workspace: 'D:/demo' },
    { id: 's-2', title: 'Session Two', project: 'demo', workspace: 'D:/demo' },
  ]
  const postedRuns: Record<string, unknown>[] = []
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/commands') return reply({ items: [{ name: 'plan', description: '先生成方案', hint: '<goal>' }] })
    if (path === '/api/anti/sessions') return reply(sessions)
    if (path === '/api/anti/sessions/s-1/runs' && !init?.body) {
      return reply([{
        id: 'r-done',
        operation: 'op-done',
        prompt: 'Inspect layout',
        status: 'success',
        answer: 'Aligned result',
        mode: 'plan',
        permission_mode: 'approval-required',
        started_at: '2026-11-24T09:00:00Z',
        finished_at: '2026-11-24T09:00:12Z',
        usage: { input_tokens: 120, output_tokens: 30, cache_read_tokens: 60, thinking_tokens: 0 },
      }])
    }
    if (path === '/api/anti/sessions/s-2/runs' && !init?.body) return reply([])
    if (path === '/api/anti/sessions/s-2/runs' && init?.body) {
      const body = JSON.parse(String(init.body))
      postedRuns.push(body)
      return reply({ ...body, id: 'r-2', status: 'success', answer: 'Received ref', started_at: '2026-11-24T09:05:00Z', finished_at: '2026-11-24T09:05:03Z' })
    }
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) {
      return reply([{ id: 7, name: 'spec.md', path: 'D:/demo/spec.md', size: 128, engine: 'anti', project: 'demo', available: true }])
    }
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.textContent).toContain('Aligned result')
    })

    const article = host.querySelector('[data-anti-turn="0"]')!
    expect(article.textContent).toContain('Agy Agent')
    expect(article.textContent).toContain('用时 0:12')
    expect(article.textContent).toContain('120 in · 30 out · 缓存 50%')
    const assistantBubble = article.querySelector('.group\\/msg')!
    expect(assistantBubble.textContent).not.toContain('120 in')
    expect(assistantBubble.querySelector('button[title="复制结论"]')).not.toBeNull()

    const textarea = host.querySelector('textarea')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '/')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await flush()
    const slashMenu = host.querySelector('#slash-command-menu[role="listbox"][aria-label="Agy 原生命令"]')
    expect(slashMenu).not.toBeNull()
    expect(slashMenu?.className).toContain('bottom-[calc(100%+0.5rem)]')

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, 'Draft for s1')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const switchBtn = [...host.querySelectorAll('aside[aria-label="会话工作区"] button')].find(b => b.textContent?.includes('Session Two')) as HTMLButtonElement
    await act(async () => { switchBtn.click() })
    await flush()
    expect(host.querySelector('textarea')?.value).toBe('')

    const transferBtn = host.querySelector<HTMLButtonElement>('button[aria-label="中转箱"]')!
    await act(async () => { transferBtn.click() })
    await flush()
    const insertBtn = [...host.querySelectorAll('button')].find(b => b.textContent?.includes('插入') || b.getAttribute('title')?.includes('spec.md')) as HTMLButtonElement | undefined
    if (insertBtn) {
      await act(async () => { insertBtn.click() })
      await flush()
      expect(host.querySelector('[data-file-composer] [data-attachment-kind="file"]')?.textContent).toContain('spec.md')
    }

    const backBtn = [...host.querySelectorAll('aside[aria-label="会话工作区"] button')].find(b => b.textContent?.includes('Session One')) as HTMLButtonElement
    await act(async () => { backBtn.click() })
    await flush()
    expect(host.querySelector('textarea')?.value).toBe('Draft for s1')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('reveals a single conversation collapse control when process details expand and collapses all open processes', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's-collapse', title: 'Collapse test', project: 'demo', workspace: 'D:/demo' }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-collapse/runs') {
      return reply([
        { id: 'r1', operation: 'op1', prompt: 'First turn', status: 'success', answer: 'First answer', mode: 'plan', permission_mode: 'approval-required' },
        { id: 'r2', operation: 'op2', prompt: 'Second turn', status: 'success', answer: 'Second answer', mode: 'plan', permission_mode: 'approval-required' },
      ])
    }
    if (path.endsWith('/events')) {
      return reply([{ seq: 1, type: 'step.update', step: { index: 1, kind: 'thought', state: 'DONE', text_delta: '思考内容' } }])
    }
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.textContent).toContain('Second answer')
    })

    expect(host.querySelector('[data-conversation-collapse]')).toBeNull()
    expect(host.querySelector('[data-collapse-to-latest]')).toBeNull()

    const scroller = host.querySelector('[data-anti-chat-scroll]') as HTMLDivElement
    Object.defineProperties(scroller, {
      scrollHeight: { configurable: true, value: 2000 },
      clientHeight: { configurable: true, value: 500 },
      scrollTop: { configurable: true, writable: true, value: 100 },
    })

    expect(host.querySelector('[data-anti-turn] details')).toBeNull()
    const processToggles = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-turn] [data-anti-process-toggle]')]
    expect(processToggles).toHaveLength(2)
    expect(processToggles[0].textContent).toContain('执行记录')

    await act(async () => {
      processToggles[0].click()
      processToggles[1].click()
    })
    expect(host.querySelectorAll('[data-anti-process-panel]')).toHaveLength(2)
    expect(host.querySelectorAll('[data-conversation-collapse]')).toHaveLength(1)
    expect(host.querySelectorAll('[data-collapse-to-latest]')).toHaveLength(1)

    await act(async () => {
      processToggles[0].click()
    })
    expect(host.querySelectorAll('[data-anti-process-panel]')).toHaveLength(1)
    expect(host.querySelectorAll('[data-collapse-to-latest]')).toHaveLength(1)

    await act(async () => {
      processToggles[1].click()
    })
    expect(host.querySelectorAll('[data-anti-process-panel]')).toHaveLength(0)
    expect(host.querySelector('[data-collapse-to-latest]')).toBeNull()

    await act(async () => {
      processToggles[0].click()
      processToggles[1].click()
    })
    const collapseBtn = host.querySelector<HTMLButtonElement>('[data-collapse-to-latest]')!
    expect(collapseBtn).not.toBeNull()

    await act(async () => { collapseBtn.click() })
    expect(processToggles[0].getAttribute('aria-expanded')).toBe('false')
    expect(processToggles[1].getAttribute('aria-expanded')).toBe('false')
    expect(host.querySelectorAll('[data-anti-process-panel]')).toHaveLength(0)
    expect(host.querySelector('[data-collapse-to-latest]')).toBeNull()
    expect(scroller.scrollTop).toBe(2000)
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('renders framed unnumbered progress outputs separately from the final conclusion', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's-split', title: 'Split test', project: 'demo', workspace: 'D:/demo' }
  const savedBodies: Record<string, unknown>[] = []
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-split/runs') {
      return reply([
        {
          id: 'r1',
          operation: 'op1',
          prompt: 'Multi-step question',
          status: 'success',
          progress_messages: ['阶段一：检查结构', '阶段二：跑完测试'],
          answer: '最终已完成修改',
          mode: 'plan',
          permission_mode: 'approval-required',
        },
        {
          id: 'r2',
          operation: 'op2',
          prompt: 'Simple question',
          status: 'success',
          progress_messages: [],
          answer: '单段直接回复',
          mode: 'plan',
          permission_mode: 'approval-required',
        },
      ])
    }
    if (path === '/api/file-transfer/reply' && init?.body) {
      savedBodies.push(JSON.parse(String(init.body)))
      return { ok: true, status: 204 }
    }
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.textContent).toContain('单段直接回复')
    })

    const turn0 = host.querySelector('[data-anti-turn="0"]')!
    // Completed turns collapse both 执行记录 and 过程输出 into Agy Agent header pills and omit the conclusion divider while collapsed.
    expect(turn0.querySelector('details')).toBeNull()
    expect(turn0.querySelector('section[data-anti-progress-outputs]')).toBeNull()
    expect(turn0.querySelector('[data-final-conclusion-divider]')).toBeNull()
    const turn0Header = turn0.querySelector('[data-chat-box-chrome]')!
    const turn0ProcessPill = turn0Header.querySelector<HTMLButtonElement>('[data-anti-process-toggle]')!
    const turn0ProgressPill = turn0Header.querySelector<HTMLButtonElement>('[data-anti-progress-toggle]')!
    expect(turn0ProcessPill.textContent).toContain('执行记录')
    expect(turn0ProgressPill.textContent).toContain('过程输出')
    expect(turn0ProgressPill.textContent).toContain('2')

    await act(async () => { turn0ProgressPill.click() })
    await flush()

    const progressBox = turn0.querySelector('section[data-anti-progress-outputs]')!
    expect(progressBox).not.toBeNull()
    expect(progressBox.querySelector('ol')).toBeNull()
    const list = progressBox.querySelector('ul')!
    expect(list.className).toContain('list-disc')
    const progressItems = [...list.querySelectorAll(':scope > li')].map(li => li.textContent?.trim())
    expect(progressItems).toEqual(['阶段一：检查结构', '阶段二：跑完测试'])

    const finalBox = turn0.querySelector('[data-anti-final-answer]')!
    expect(finalBox.querySelector('[data-final-conclusion-divider]')?.textContent).toContain('最终结论')
    expect(finalBox.textContent).toContain('最终已完成修改')
    expect(finalBox.textContent).not.toContain('阶段一：检查结构')

    const saveBtn = turn0.querySelector<HTMLButtonElement>('button[title="放入中转箱"]')!
    await act(async () => { saveBtn.click() })
    await flush()
    expect(savedBodies).toEqual([{ text: '最终已完成修改', engine: 'anti', session_id: 's-split', project: 'demo' }])

    const turn1 = host.querySelector('[data-anti-turn="1"]')!
    expect(turn1.querySelector('section[data-anti-progress-outputs]')).toBeNull()
    expect(turn1.querySelector('[data-anti-progress-toggle]')).toBeNull()
    const turn1Final = turn1.querySelector('[data-anti-final-answer]')!
    expect(turn1Final.textContent).toContain('单段直接回复')
    expect(turn1Final.querySelector('[data-final-conclusion-divider]')).toBeNull()
    // Expanding 执行记录 reveals the process panel and restores the final conclusion divider.
    const turn1ProcessPill = turn1.querySelector<HTMLButtonElement>('[data-anti-process-toggle]')!
    await act(async () => { turn1ProcessPill.click() })
    await flush()
    expect(turn1.querySelector('[data-anti-process-panel]')).not.toBeNull()
    expect(turn1Final.querySelector('[data-final-conclusion-divider]')?.textContent).toContain('最终结论')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('streams active Agy segments in process outputs without premature final conclusion, then settles on completion', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  let activeSource: {
    onopen: (() => void) | null
    onerror: (() => void) | null
    listeners: Map<string, EventListener[]>
    emit: (type: string, payload: unknown) => void
  } | null = null
  class FakeEventSource {
    onopen: (() => void) | null = null
    onmessage: ((event: MessageEvent<string>) => void) | null = null
    onerror: (() => void) | null = null
    listeners = new Map<string, EventListener[]>()
    close = vi.fn()
    addEventListener(type: string, listener: EventListener) {
      const list = this.listeners.get(type) ?? []
      list.push(listener)
      this.listeners.set(type, list)
    }
    emit(type: string, payload: unknown) {
      const event = new MessageEvent(type, { data: JSON.stringify(payload) })
      for (const listener of this.listeners.get(type) ?? []) listener(event)
    }
    constructor() {
      activeSource = this
    }
  }
  vi.stubGlobal('EventSource', FakeEventSource)

  const session = { id: 's-live-progress', title: 'Live progress test', project: 'demo', workspace: 'D:/demo' }
  let liveRun: Record<string, unknown> = {
    id: 'r-live',
    operation: 'op-live',
    prompt: 'Run live task',
    status: 'running',
    mode: 'plan',
    permission_mode: 'approval-required',
  }
  const cancelledRun: Record<string, unknown> = {
    id: 'r-cancelled',
    operation: 'op-cancelled',
    prompt: 'Stopped task',
    status: 'cancelled',
    answer: '中断前的半截输出',
    progress_messages: [],
    mode: 'plan',
    permission_mode: 'approval-required',
  }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-live-progress/runs') return reply([cancelledRun, liveRun])
    if (path === '/api/anti/sessions/s-live-progress/runs/r-live') return reply(liveRun)
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-turn="0"]')).not.toBeNull()
      expect(host.querySelector('[data-anti-turn="1"]')).not.toBeNull()
      expect(activeSource).not.toBeNull()
    })

    // Cancelled run renders its partial body without a "最终结论" divider.
    const cancelledTurn = host.querySelector('[data-anti-turn="0"]')!
    expect(cancelledTurn.textContent).toContain('中断前的半截输出')
    expect(cancelledTurn.textContent).toContain('任务中止')
    expect(cancelledTurn.querySelector('[data-final-conclusion-divider]')).toBeNull()

    const liveTurn = host.querySelector('[data-anti-turn="1"]')!
    expect(liveTurn.querySelector('details')?.className).not.toContain('border-b')

    // Emit segment 1 while active -> stays inside process outputs, never rendered as final answer.
    await act(async () => {
      activeSource!.onopen?.()
      activeSource!.emit('message.delta', { seq: 1, type: 'message.delta', text: '阶段一说明', step: { index: 0, kind: 'agent_response', state: 'ACTIVE' } })
    })
    await vi.waitFor(() => {
      const box = liveTurn.querySelector('section[data-anti-progress-outputs]')
      expect(box?.textContent).toContain('阶段一说明')
      expect(box?.textContent).toContain('实时输出')
      expect(box?.querySelector('[data-anti-progress-live="true"]')?.textContent).toContain('阶段一说明')
      expect(liveTurn.querySelector('[data-anti-final-answer]')).toBeNull()
      expect(liveTurn.querySelector('[data-final-conclusion-divider]')).toBeNull()
    })

    // Follow with tool_call and segment 2 -> both remain in the same process stream; segment 2 becomes live.
    await act(async () => {
      activeSource!.emit('step.update', { seq: 2, type: 'step.update', step: { index: 1, kind: 'tool_call', tool: 'view_file', state: 'DONE' } })
      activeSource!.emit('message.delta', { seq: 3, type: 'message.delta', text: '阶段二跟进', step: { index: 2, kind: 'agent_response', state: 'ACTIVE' } })
    })
    await vi.waitFor(() => {
      const items = [...liveTurn.querySelectorAll('section[data-anti-progress-outputs] ul > li')]
      expect(items.map(el => el.textContent?.trim())).toEqual(['阶段一说明', '阶段二跟进'])
      expect(items[0].getAttribute('data-anti-progress-live')).toBeNull()
      expect(items[1].getAttribute('data-anti-progress-live')).toBe('true')
      expect(liveTurn.querySelector('[data-anti-final-answer]')).toBeNull()
      expect(liveTurn.querySelector('[data-final-conclusion-divider]')).toBeNull()
    })

    // Once completed cleanly, progress box stays expanded and final conclusion settles once below divider.
    liveRun = {
      ...liveRun,
      status: 'success',
      progress_messages: ['阶段一说明'],
      answer: '最终总结正文',
    }
    await act(async () => {
      activeSource!.onerror?.()
    })
    await vi.waitFor(async () => {
      await flush()
      const progressPill = liveTurn.querySelector<HTMLButtonElement>('[data-chat-box-chrome] [data-anti-progress-toggle]')
      expect(progressPill).not.toBeNull()
      expect(progressPill?.getAttribute('aria-expanded')).toBe('false')
      expect(progressPill?.textContent).toContain('过程输出')
      expect(progressPill?.textContent).toContain('1')
      expect(liveTurn.querySelector('section[data-anti-progress-outputs]')).toBeNull()
      const finalBox = liveTurn.querySelector('[data-anti-final-answer]')
      expect(finalBox?.querySelector('[data-final-conclusion-divider]')).toBeNull()
      expect(finalBox?.textContent).toContain('最终总结正文')
    })
    const settledProgressPill = liveTurn.querySelector<HTMLButtonElement>('[data-chat-box-chrome] [data-anti-progress-toggle]')!
    const assistantBoxes = liveTurn.querySelectorAll<HTMLElement>('[data-chat-box]')
    const assistantBox = assistantBoxes[assistantBoxes.length - 1]!
    expect(assistantBox.className).toContain('w-full')
    expect(assistantBox.parentElement?.className).toContain('w-full')
    await act(async () => { settledProgressPill.click() })
    await flush()
    const settledProgressBox = liveTurn.querySelector('section[data-anti-progress-outputs]')
    expect(settledProgressBox?.textContent).toContain('阶段一说明')
    expect(settledProgressBox?.querySelector('[data-anti-progress-live]')).toBeNull()
    expect(liveTurn.querySelector('[data-anti-final-answer] [data-final-conclusion-divider]')?.textContent).toContain('最终结论')
    expect(assistantBox.className).toContain('w-full')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('escalates unresponsive soft stop into force stop recovery bar and supports force ACP reset', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's-force-ui', title: 'Force UI', project: 'demo', workspace: 'D:/demo', has_conversation: true }
  let activeRun: Record<string, unknown> = {
    id: 'r-stuck',
    operation: 'op-stuck',
    prompt: 'Do long task',
    status: 'running',
    mode: 'plan',
    permission_mode: 'approval-required',
  }
  const calledPaths: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    calledPaths.push(path)
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs`) return reply([activeRun])
    if (path === `/api/anti/sessions/${session.id}/runs/${activeRun.id}`) return reply(activeRun)
    if (path === `/api/anti/sessions/${session.id}/runs/${activeRun.id}/cancel`) return reply(activeRun)
    if (path === `/api/anti/sessions/${session.id}/runs/${activeRun.id}/cancel?force=true`) {
      activeRun = { ...activeRun, status: 'cancelled' }
      return reply(activeRun)
    }
    if (path === `/api/anti/sessions/${session.id}/reset?force=true`) {
      activeRun = { ...activeRun, status: 'cancelled' }
      return reply({ ...session, acp_connected: false })
    }
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="停止"]')).not.toBeNull()
    })
    expect(host.querySelector('[data-anti-force-stop-bar]')).toBeNull()

    // Soft stop returns still-running -> escalates immediately to top recovery bar (above textarea, never bottom-lifting)
    const stopBtn = host.querySelector<HTMLButtonElement>('button[aria-label="停止"]')!
    await act(async () => { stopBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-force-stop-bar]')).not.toBeNull()
    })
    expect(calledPaths).toContain(`/api/anti/sessions/${session.id}/runs/${activeRun.id}/cancel`)
    const escalatedStopBtn = host.querySelector<HTMLButtonElement>('button[aria-label="停止"]')!
    expect(escalatedStopBtn.title).toBe('强制终止当前任务并重置 ACP 进程')
    expect(escalatedStopBtn.getAttribute('data-stop-state')).toBe('force')
    const recoveryBar = host.querySelector<HTMLElement>('[data-anti-force-stop-bar]')!
    const composerTextarea = host.querySelector<HTMLTextAreaElement>('textarea')!
    expect(Boolean(recoveryBar.compareDocumentPosition(composerTextarea) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
    const recoveryForceResetBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-force-stop-bar] button')].find(
      b => b.textContent?.includes('强制重连 ACP'),
    )!
    expect(recoveryForceResetBtn?.disabled).toBe(false)

    // Clicking "强制终止" sends ?force=true and converges the turn to cancelled
    const forceStopBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-force-stop-bar] button')].find(
      b => b.textContent?.includes('强制终止'),
    )!
    await act(async () => { forceStopBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.textContent).toContain('任务中止')
    })
    expect(calledPaths).toContain(`/api/anti/sessions/${session.id}/runs/r-stuck/cancel?force=true`)
    expect(host.querySelector('[data-anti-force-stop-bar]')).toBeNull()

    // Second active run: recovery bar can be dismissed and "强制重连 ACP" calls /reset?force=true
    activeRun = {
      id: 'r-stuck-2',
      operation: 'op-stuck-2',
      prompt: 'Do another long task',
      status: 'running',
      mode: 'plan',
      permission_mode: 'approval-required',
    }
    await act(async () => { await cache.invalidateQueries({ queryKey: ['anti-runs', session.id] }) })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="停止"]')).not.toBeNull()
    })
    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="停止"]')!.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-force-stop-bar]')).not.toBeNull()
    })
    const dismissBtn = host.querySelector<HTMLButtonElement>('[data-anti-force-stop-bar] button[aria-label="关闭提示"]')!
    expect(dismissBtn).not.toBeNull()
    await act(async () => { dismissBtn.click() })
    expect(host.querySelector('[data-anti-force-stop-bar]')).toBeNull()

    // Re-trigger via Stop button -> still escalates to force cancel or let's reset via a third run for force-reset check
    activeRun = {
      id: 'r-stuck-3',
      operation: 'op-stuck-3',
      prompt: 'Do third long task',
      status: 'running',
      mode: 'plan',
      permission_mode: 'approval-required',
    }
    await act(async () => { await cache.invalidateQueries({ queryKey: ['anti-runs', session.id] }) })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="停止"]')).not.toBeNull()
    })
    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="停止"]')!.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-force-stop-bar]')).not.toBeNull()
    })
    const forceResetBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-force-stop-bar] button')].find(
      b => b.textContent?.includes('强制重连 ACP'),
    )!
    await act(async () => { forceResetBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(calledPaths).toContain(`/api/anti/sessions/${session.id}/reset?force=true`)
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('cancels an in-flight submit when Stop is clicked during pending and routes cancel failures to toast', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's-early-stop', title: 'Early Stop', project: 'demo', workspace: 'D:/demo', acp_connected: true }
  const called: { method: string; path: string }[] = []
  let runsList: Record<string, unknown>[] = []
  let resolveSubmit!: () => void
  let failSoftCancel = false

  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    const parsed = new URL(url, 'http://localhost')
    const path = `${parsed.pathname}${parsed.search}`
    const method = (init?.method ?? 'GET').toUpperCase()
    called.push({ method, path })
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      headers: new Headers({ 'content-type': 'application/json' }),
      text: async () => JSON.stringify(data),
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs` && method === 'GET') return reply(runsList)
    if (path === `/api/anti/sessions/${session.id}/runs` && method === 'POST') {
      const body = JSON.parse(String(init?.body ?? '{}'))
      await new Promise<void>(resolve => { resolveSubmit = resolve })
      const created = {
        id: 'r-early',
        operation: body.operation,
        prompt: body.prompt,
        status: 'running',
        mode: 'plan',
        permission_mode: 'approval-required',
      }
      runsList = [created]
      return reply(created)
    }
    if (path === `/api/anti/sessions/${session.id}/runs/r-early/cancel`) {
      if (failSoftCancel) {
        return reply({ detail: '停止通道暂时不可用' }, 500)
      }
      runsList = runsList.map(r => (r.id === 'r-early' ? { ...r, status: 'cancelled' } : r))
      return reply(runsList[0])
    }
    if (path === `/api/anti/sessions/${session.id}/runs/r-early`) return reply(runsList[0] ?? {})
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('textarea')).not.toBeNull()
    })

    const textarea = host.querySelector<HTMLTextAreaElement>('textarea')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, 'Oops wrong prompt')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })

    // While POST /runs is still in-flight, Stop button is already shown and clickable
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="停止"]')).not.toBeNull()
    })
    const pendingStopBtn = host.querySelector<HTMLButtonElement>('button[aria-label="停止"]')!
    await act(async () => { pendingStopBtn.click() })
    expect(host.querySelector<HTMLButtonElement>('button[aria-label="停止"]')?.getAttribute('data-stop-state')).toBe('stopping')

    // Once POST /runs resolves, frontend automatically fires /cancel for r-early
    await act(async () => { resolveSubmit() })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.method === 'POST' && c.path === `/api/anti/sessions/${session.id}/runs/r-early/cancel`)).toBe(true)
      expect(host.textContent).toContain('任务中止')
    })

    // Transient cancel error routes to toast.error instead of pinning a sticky <p role="alert"> block
    failSoftCancel = true
    runsList = [{
      id: 'r-early',
      operation: 'op-err',
      prompt: 'Another run',
      status: 'running',
      mode: 'plan',
      permission_mode: 'approval-required',
    }]
    await act(async () => { await cache.invalidateQueries({ queryKey: ['anti-runs', session.id] }) })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="停止"]')).not.toBeNull()
    })
    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="停止"]')!.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(useToastStore.getState().items.some(item => item.kind === 'error' && item.message.includes('停止通道暂时不可用'))).toBe(true)
    })
    expect(host.querySelector('p[role="alert"]')).toBeNull()
    expect(host.querySelector<HTMLButtonElement>('button[aria-label="停止"]')?.getAttribute('data-stop-state')).toBe('force')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('escalates daemon 409 conflicts to force confirm, shows active workers, and supports queue-first composer, persistent QueueDock, Ctrl+Enter steer, and draft-safe edit', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's-steer-ui', title: 'Steer UI', project: 'demo', workspace: 'D:/demo', acp_connected: true }
  let supportsSteering = true
  let activeRun: Record<string, unknown> | null = {
    id: 'r-active-1',
    operation: 'op-active-1',
    prompt: 'Initial long run',
    status: 'running',
    mode: 'plan',
    permission_mode: 'approval-required',
  }
  let queueItems: Array<Record<string, unknown>> = []
  let queuePauseReason: string | null = null
  let qSeq = 0
  const queueStatePayload = () => {
    const hasActive = Boolean(activeRun && ['submitting', 'queued', 'running', 'unknown'].includes(String(activeRun.status)))
    const paused = queueItems.length > 0 && !hasActive
    return {
      items: queueItems,
      paused,
      pause_reason: paused ? (queuePauseReason ?? '上一轮任务已中止，已暂停自动发送排队消息') : null,
    }
  }
  const called: Array<{ path: string; method?: string; body?: unknown }> = []

  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : undefined
    const method = init?.method ?? 'GET'
    called.push({ path, method, body })
    const reply = (data: unknown, status = 200) =>
      ({ ok: status < 400, status, json: async () => JSON.parse(JSON.stringify(data)) })

    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated', version: '1.5.14', active_count: activeRun ? 1 : 0, supports_steering: supportsSteering })
    if (path === '/api/anti/profiles') return reply({
      active: 'work',
      profiles: [
        { id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' },
        { id: 'work', name: '工作', has_credentials: true, auth_state: 'authenticated' },
      ],
    })
    if (path === '/api/anti/workers') {
      return reply({
        items: [{
          profile_id: 'default', profile_name: '系统默认', session_id: session.id, session_title: 'Steer UI',
          project: 'demo', workspace: 'D:/demo', pid: 4321, alive: true, busy: true, state: 'running',
          active_run_id: 'r-active-1', idle_seconds: 0, idle_ttl: 1800, dirty: false, retired: false, exit_pending: false,
        }],
      })
    }
    if (path === '/api/anti/restart') return reply({ detail: '当前有正在运行的 Anti 任务' }, 409)
    if (path === '/api/anti/restart?force=true') {
      activeRun = null
      return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated', version: '1.5.14', active_count: 0, supports_steering: supportsSteering })
    }
    if (path === `/api/anti/sessions/${session.id}/reset?force=true`) {
      return reply({ ...session, acp_connected: false })
    }
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([{ ...session, queued_count: queueItems.length }])
    if (path === `/api/anti/sessions/${session.id}/runs` && method === 'POST') {
      const next = { id: 'r-queued-1', operation: body.operation, prompt: body.prompt, status: 'success', answer: 'queued ok', mode: 'plan', permission_mode: 'approval-required' }
      activeRun = next
      return reply(next)
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return reply(activeRun ? [activeRun] : [])
    }
    if (path === `/api/anti/sessions/${session.id}/runs/r-active-1`) {
      return reply(activeRun)
    }
    if (path === `/api/anti/sessions/${session.id}/runs/r-active-1/steer`) {
      return reply(activeRun)
    }
    if (path === `/api/anti/sessions/${session.id}/queue` && method === 'GET') {
      return reply(queueStatePayload())
    }
    if (path === `/api/anti/sessions/${session.id}/queue` && method === 'POST') {
      qSeq += 1
      queueItems.push({
        id: `q-${qSeq}`,
        session_id: session.id,
        position: queueItems.length + 1,
        prompt: body.prompt ?? '',
        model: body.model ?? null,
        effort: body.effort ?? null,
        references: body.references ?? [],
        attachments: body.attachments ?? [],
        mode: body.mode ?? 'plan',
        permission_mode: body.permission_mode ?? 'approval-required',
        created_at: new Date().toISOString(),
      })
      return reply(queueStatePayload())
    }
    if (path === `/api/anti/sessions/${session.id}/queue` && method === 'DELETE') {
      queueItems = []
      queuePauseReason = null
      return reply(queueStatePayload())
    }
    if (path === `/api/anti/sessions/${session.id}/queue/dispatch` && method === 'POST') {
      const head = queueItems.shift()!
      const dispatched = { id: 'r-dispatched-1', operation: `q-${head.id}`, prompt: head.prompt, status: 'running', mode: head.mode, permission_mode: head.permission_mode }
      activeRun = dispatched
      queuePauseReason = null
      return reply({ run: dispatched, queue: queueStatePayload() })
    }
    const moveMatch = path.match(new RegExp(`^/api/anti/sessions/${session.id}/queue/([^/]+)/move$`))
    if (moveMatch && method === 'POST') {
      const qid = moveMatch[1]
      const idx = queueItems.findIndex(item => item.id === qid)
      if (idx > 0 && body?.direction === 'up') {
        ;[queueItems[idx - 1], queueItems[idx]] = [queueItems[idx], queueItems[idx - 1]]
      }
      return reply(queueStatePayload())
    }
    const steerQueuedMatch = path.match(new RegExp(`^/api/anti/sessions/${session.id}/queue/([^/]+)/steer$`))
    if (steerQueuedMatch && method === 'POST') {
      const qid = steerQueuedMatch[1]
      queueItems = queueItems.filter(item => item.id !== qid)
      return reply({ run: activeRun, queue: queueStatePayload() })
    }
    const delMatch = path.match(new RegExp(`^/api/anti/sessions/${session.id}/queue/([^/]+)$`))
    if (delMatch && method === 'DELETE') {
      const qid = delMatch[1]
      queueItems = queueItems.filter(item => item.id !== qid)
      if (!queueItems.length) queuePauseReason = null
      return reply(queueStatePayload())
    }
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="停止"]')).not.toBeNull()
    })

    // 1. Default Enter enqueues into QueueDock above composer without rendering a queue button or calling /steer
    expect(host.querySelector('button[aria-label="加入排队"]')).toBeNull()
    expect(host.querySelector('button[aria-label="选择发送或排队方式"]')).toBeNull()
    const textarea = host.querySelector('textarea')!
    expect(textarea.placeholder).toContain('Enter 加入排队')
    expect(textarea.placeholder).toContain('Ctrl+Enter 插话纠偏')

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '排队第1条')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-queued-dock]')?.textContent).toContain('排队第1条')
      expect(host.querySelector('[data-anti-queued-dock]')?.textContent).toContain('下一条')
    })
    expect(called.some(c => c.path === `/api/anti/sessions/${session.id}/runs/r-active-1/steer`)).toBe(false)

    // Enter enqueues a 2nd item, showing multi-item FIFO dock & allowing reorder/immediate steer
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '排队第2条')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    await vi.waitFor(async () => {
      await flush()
      const dock = host.querySelector('[data-anti-queued-dock]')
      expect(dock?.textContent).toContain('2 条')
      expect(dock?.textContent).toContain('排队第2条')
    })

    // Move item #2 up -> becomes "下一条"
    const moveUpBtn = host.querySelector<HTMLButtonElement>('[data-anti-queued-item="q-2"] button[aria-label="上移排队消息"]')!
    await act(async () => { moveUpBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-queued-item="q-2"]')?.textContent).toContain('下一条')
    })

    // Promote queued item to immediate steer
    const promoteBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-queued-item="q-2"] button')]
      .find(b => b.textContent?.trim() === '立即插话')!
    await act(async () => { promoteBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.path === `/api/anti/sessions/${session.id}/queue/q-2/steer`)).toBe(true)
      expect(host.querySelector('[data-anti-queued-item="q-2"]')).toBeNull()
    })

    // Plan B edit flow:
    // 1a. Non-empty composer -> clicking 编辑 shows conflict resolution bar
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '新写草稿')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    const editQ1Btn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-queued-item="q-1"] button')]
      .find(b => b.textContent?.trim() === '编辑')!
    await act(async () => { editQ1Btn.click() })
    expect(host.querySelector('[data-anti-queue-edit-conflict]')).not.toBeNull()

    // Cancel keeps draft untouched & item still queued
    const cancelConflictBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-queue-edit-conflict] button')]
      .find(b => b.textContent?.trim() === '取消')!
    await act(async () => { cancelConflictBtn.click() })
    expect(host.querySelector('[data-anti-queue-edit-conflict]')).toBeNull()
    expect(textarea.value).toBe('新写草稿')

    // Choose "草稿先入队再编辑" -> stashes '新写草稿' as q-3 and refills '排队第1条' into composer
    await act(async () => { editQ1Btn.click() })
    const stashBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-queue-edit-conflict] button')]
      .find(b => b.textContent?.trim() === '草稿先入队再编辑')!
    await act(async () => { stashBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(textarea.value).toBe('排队第1条')
      expect(host.querySelector('[data-anti-queued-dock]')?.textContent).toContain('新写草稿')
    })

    // Choose "覆盖当前草稿" -> replaces '排队第1条' in composer with q-3 ('新写草稿') directly
    const editQ3Btn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-queued-item="q-3"] button')]
      .find(b => b.textContent?.trim() === '编辑')!
    await act(async () => { editQ3Btn.click() })
    const overwriteBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-queue-edit-conflict] button')]
      .find(b => b.textContent?.trim() === '覆盖当前草稿')!
    await act(async () => { overwriteBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(textarea.value).toBe('新写草稿')
      expect(host.querySelector('[data-anti-queued-dock]')).toBeNull()
    })

    // Empty composer direct edit refill
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-queued-item="q-4"]')).not.toBeNull()
      expect(textarea.value).toBe('')
    })
    const directEditBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-queued-item="q-4"] button')]
      .find(b => b.textContent?.trim() === '编辑')!
    await act(async () => { directEditBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(textarea.value).toBe('新写草稿')
      expect(host.querySelector('[data-anti-queued-dock]')).toBeNull()
    })

    // Ctrl+Enter -> immediate /steer without split menu
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '先跑单测')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', ctrlKey: true, bubbles: true }))
    })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.path === `/api/anti/sessions/${session.id}/runs/r-active-1/steer` && (c.body as { prompt?: string })?.prompt === '先跑单测')).toBe(true)
    })

    // 2. When supports_steering is false, Ctrl+Enter hint disappears; Enter still enqueues without a queue button and paused dock offers "继续发送" -> /queue/dispatch.
    supportsSteering = false
    await act(async () => { await cache.invalidateQueries({ queryKey: ['anti-daemon-status'] }) })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="加入排队"]')).toBeNull()
      expect(host.querySelector('button[aria-label="选择发送或排队方式"]')).toBeNull()
      expect(textarea.placeholder).not.toContain('Ctrl+Enter 插话纠偏')
    })
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '排队补充总结')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-queued-dock]')?.textContent).toContain('排队补充总结')
    })

    // Non-success stop leaves queue paused with reason and "继续发送" button
    activeRun = { ...activeRun, status: 'cancelled' }
    await act(async () => {
      await cache.invalidateQueries({ queryKey: ['anti-live', session.id, 'r-active-1'] })
      await cache.invalidateQueries({ queryKey: ['anti-runs', session.id] })
      await cache.invalidateQueries({ queryKey: ['anti-queue', session.id] })
    })
    await vi.waitFor(async () => {
      await flush()
      const dock = host.querySelector('[data-anti-queued-dock]')
      expect(dock?.textContent).toContain('上一轮任务已中止')
      expect([...(dock?.querySelectorAll('button') ?? [])].some(b => b.textContent?.trim() === '继续发送')).toBe(true)
    })
    const resumeBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-queued-dock] button')]
      .find(b => b.textContent?.trim() === '继续发送')!
    await act(async () => { resumeBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.path === `/api/anti/sessions/${session.id}/queue/dispatch`)).toBe(true)
    })

    // 3. Header restart returning 409 shows inline force confirm; Active Workers panel resets stuck session.
    activeRun = { id: 'r-active-1', operation: 'op-active-1', prompt: 'Initial long run', status: 'running', mode: 'plan', permission_mode: 'approval-required' }
    await act(async () => { await cache.invalidateQueries({ queryKey: ['anti-daemon-status'] }) })
    await flush()
    await act(async () => { host.querySelector<HTMLButtonElement>('button[aria-label="重置 Agy 运行时"]')!.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-daemon-force-confirm]')).not.toBeNull()
    })

    const diagBtn = host.querySelector<HTMLButtonElement>('button[aria-label="Agy ACP 运行中"]')!
    await act(async () => { diagBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(document.body.querySelector('[data-anti-modal-force-bar]')).not.toBeNull()
    })
    const workersToggle = [...document.body.querySelectorAll('button')].find(b => b.textContent?.includes('活跃进程')) as HTMLButtonElement
    await act(async () => { workersToggle.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(document.body.querySelector('[data-anti-workers-panel]')?.textContent).toContain('PID 4321')
    })
    // Toggling ACP 日志 closes 活跃进程 drawer (mutually exclusive)
    const logsToggle = [...document.body.querySelectorAll('button')].find(b => b.textContent === 'ACP 日志') as HTMLButtonElement
    await act(async () => { logsToggle.click() })
    await flush()
    expect(document.body.querySelector('[data-anti-workers-panel]')).toBeNull()
    const workersReopen = [...document.body.querySelectorAll('button')].find(b => b.textContent?.includes('活跃进程')) as HTMLButtonElement
    await act(async () => { workersReopen.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(document.body.querySelector('[data-anti-workers-panel]')?.textContent).toContain('PID 4321')
    })
    const forceWorkerBtn = [...document.body.querySelectorAll<HTMLButtonElement>('[data-anti-workers-panel] button')].find(
      b => b.textContent?.includes('强制重连'),
    )!
    await act(async () => { forceWorkerBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.path === `/api/anti/sessions/${session.id}/reset?force=true`)).toBe(true)
    })

    const forceModalRestartBtn = [...document.body.querySelectorAll<HTMLButtonElement>('[data-anti-modal-force-bar] button')].find(
      b => b.textContent?.includes('强制重置运行时'),
    )!
    await act(async () => { forceModalRestartBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.path === '/api/anti/restart?force=true')).toBe(true)
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('converges UI to single-account mode with account pill, backup quota refresh, grant revocation, /compact action, and 429 switch+retry', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  let session = {
    id: 's-p3',
    title: 'Phase 3 Session',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    profile_id: null as string | null,
    grants: ['edit', 'execute'],
  }
  let activeProfile = 'default'
  const called: Array<{ method: string; path: string; body?: unknown }> = []
  let failOnceWith429 = true

  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    called.push({ method, path, body })
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })

    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') {
      return reply({
        active: activeProfile,
        profiles: [
          {
            id: 'default',
            name: '系统默认',
            has_credentials: true,
            auth_state: 'authenticated',
            usage: {
              state: 'authenticated',
              checked_at: '2026-11-25T08:00:00Z',
              min_remaining_pct: 5,
              rows: [
                { model: 'Gemini 4', limit: 'Five Hour Limit Remaining', remaining_pct: 12 },
                { model: 'Gemini 4', limit: 'Weekly Limit Remaining', remaining_pct: 5 },
              ],
            },
          },
          {
            id: 'backup',
            name: '备用账号',
            has_credentials: true,
            auth_state: 'authenticated',
            usage: {
              state: 'authenticated',
              checked_at: '2026-11-25T08:00:00Z',
              min_remaining_pct: 85,
              rows: [
                { model: 'Gemini 4', limit: 'Five Hour Limit Remaining', remaining_pct: 92 },
                { model: 'Gemini 4', limit: 'Weekly Limit Remaining', remaining_pct: 85 },
              ],
            },
          },
        ],
      })
    }
    if (path === '/api/anti/account-usage?profile_id=backup' && method === 'POST') {
      return reply({
        state: 'authenticated',
        rows: [
          { model: 'Gemini 4', limit: 'Five Hour Limit Remaining', remaining_pct: 94 },
          { model: 'Gemini 4', limit: 'Weekly Limit Remaining', remaining_pct: 88 },
        ],
      })
    }
    if (path === '/api/anti/profiles/backup/switch' && method === 'POST') {
      activeProfile = 'backup'
      return reply({
        active: 'backup',
        profiles: [
          {
            id: 'default',
            name: '系统默认',
            has_credentials: true,
            auth_state: 'authenticated',
            usage: {
              state: 'authenticated',
              checked_at: '2026-11-25T08:00:00Z',
              min_remaining_pct: 5,
              rows: [
                { model: 'Gemini 4', limit: 'Five Hour Limit Remaining', remaining_pct: 12 },
                { model: 'Gemini 4', limit: 'Weekly Limit Remaining', remaining_pct: 5 },
              ],
            },
          },
          {
            id: 'backup',
            name: '备用账号',
            has_credentials: true,
            auth_state: 'authenticated',
            usage: {
              state: 'authenticated',
              checked_at: '2026-11-25T08:00:00Z',
              min_remaining_pct: 88,
              rows: [
                { model: 'Gemini 4', limit: 'Five Hour Limit Remaining', remaining_pct: 94 },
                { model: 'Gemini 4', limit: 'Weekly Limit Remaining', remaining_pct: 88 },
              ],
            },
          },
        ],
      })
    }
    if (path.startsWith('/api/anti/models')) return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path.startsWith('/api/anti/commands')) return reply({ items: [{ name: 'compact', description: '压缩上下文', hint: null }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/grants` && method === 'DELETE') {
      session = { ...session, grants: [] }
      return reply(session)
    }
    if (path === `/api/anti/sessions/${session.id}/compact` && method === 'POST') {
      return reply({
        id: 'r-compact',
        operation: 'op-compact',
        prompt: '/compact',
        status: 'success',
        answer: '上下文已压缩',
        mode: 'plan',
        permission_mode: 'approval-required',
      })
    }
    if (path === `/api/anti/sessions/${session.id}/runs` && method === 'GET') return reply([])
    if (path === `/api/anti/sessions/${session.id}/runs` && method === 'POST') {
      if (failOnceWith429) {
        failOnceWith429 = false
        return reply({ detail: '当前账号触发风控冷却（约 60 秒后自动恢复），请切换可用账号。' }, 429)
      }
      return reply({
        id: 'r-retry-ok',
        operation: 'op-retry',
        prompt: (body as { prompt: string }).prompt,
        status: 'success',
        answer: '切换后重试成功',
        mode: 'plan',
        permission_mode: 'approval-required',
      })
    }
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-grants-badge]')).not.toBeNull()
    })
    // Grants no longer sit above composer bar; they live inside the policy popover
    expect(host.querySelector('[data-anti-session-grants]')).toBeNull()

    // 0. Composer has NO per-session account selector or isolated account label; top bar shows IDE account pill
    expect(host.querySelector('select[aria-label="本会话 Agy 账号"]')).toBeNull()
    expect(host.textContent).not.toContain('当前隔离账号')
    const accountPill = host.querySelector<HTMLButtonElement>('[data-anti-account-pill]')!
    expect(accountPill.textContent).toContain('系统默认')
    expect(accountPill.textContent).toContain('12%')
    expect(accountPill.textContent).not.toContain('5%')

    // Backup account quota refresh works from card list, and per-account settings avoids duplicate quota/switch/add controls
    await act(async () => { accountPill.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(document.body.querySelector('button[aria-label="查询额度：备用账号"]')).not.toBeNull()
    })
    await act(async () => {
      document.body.querySelector<HTMLButtonElement>('button[aria-label="查询额度：备用账号"]')!.click()
    })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.method === 'POST' && c.path === '/api/anti/account-usage?profile_id=backup')).toBe(true)
    })
    await act(async () => {
      document.body.querySelector<HTMLButtonElement>('button[aria-label="账号设置：备用账号"]')!.click()
    })
    await flush()
    const backupSettingsView = document.body.querySelector('[data-account-settings-view="backup"]')!
    expect(backupSettingsView).not.toBeNull()
    expect(backupSettingsView.querySelector('button[aria-label="查询额度：备用账号"]')).toBeNull()
    expect(backupSettingsView.querySelector('button[aria-label="切换到备用账号"]')).toBeNull()
    expect(backupSettingsView.querySelector('[role="progressbar"]')).toBeNull()
    expect(backupSettingsView.querySelector('#agy-profile-name')).toBeNull()
    const closeModalBtn = [...document.body.querySelectorAll<HTMLButtonElement>('button')].find(b => b.textContent?.trim() === '关闭')!
    await act(async () => { closeModalBtn.click() })
    await flush()

    // 1. Open policy popover and revoke all session grants via [data-anti-session-grants]
    const policyBtn = host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')!
    await act(async () => { policyBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-session-grants]')).not.toBeNull()
    })
    const revokeAllBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-session-grants] button')].find(
      b => b.textContent?.includes('全部收回'),
    )!
    await act(async () => { revokeAllBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.method === 'DELETE' && c.path === `/api/anti/sessions/${session.id}/grants`)).toBe(true)
    })

    // 2. Compact action stays available via typing '/' without cluttering header or input bar
    expect(host.querySelector('button[aria-label="压缩会话上下文"]')).toBeNull()
    expect(host.querySelector('button[aria-label="插入原生命令"]')).toBeNull()
    const textarea = host.querySelector('textarea')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '/')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[role="listbox"][aria-label="Agy 原生命令"]')?.textContent).toContain('/compact')
    })

    // 3. Submit triggers 429 -> one-click failover switches active account via /switch & retries run in same session
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, 'Retry after 429')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-rate-limit-switch]')?.textContent).toContain('切换可用账号')
      expect(host.querySelector('[data-anti-rate-limit-switch]')?.textContent).toContain('备用账号')
    })

    const oneClickBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-rate-limit-switch] button')].find(
      b => b.textContent?.includes('备用账号'),
    )!
    await act(async () => { oneClickBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.method === 'POST' && c.path === '/api/anti/profiles/backup/switch')).toBe(true)
      expect(called.some(c => c.method === 'PATCH' && c.path.includes('/profile'))).toBe(false)
      expect(called.filter(c => c.method === 'POST' && c.path === `/api/anti/sessions/${session.id}/runs`).length).toBe(2)
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('supports 2-preset Orchestrator config, model visibility filter, and backend role alignment on run submit', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = {
    id: 's-orch-ui',
    title: 'Orch Session',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    profile_id: null as string | null,
    grants: [],
  }
  const initialModels = [
    { id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', efforts: ['low', 'medium', 'high', 'xhigh'], is_default: true },
    { id: 'gemini-4-neon', display_name: 'Gemini 4 Neon', efforts: ['low', 'medium', 'high', 'xhigh'] },
    { id: 'gemini-4-carbon', display_name: 'Gemini 4 Carbon', efforts: ['low', 'medium', 'high'] },
    { id: 'gpt-oss-120b-medium', display_name: 'GPT-OSS 120B (Medium)' },
    { id: 'gemini-pro-orchestrator-neon', display_name: 'Orchestrator (Neon)', is_orchestrator: true },
  ]
  const syncedModels = [
    ...initialModels,
    { id: 'gemini-pro-orchestrator', display_name: 'Orchestrator (Carbon)', is_orchestrator: true },
  ]
  let modelsPayload = initialModels
  let orchestratorState: { profile_id: string; planner: string | null; executor: string | null } = {
    profile_id: 'default',
    planner: null,
    executor: null,
  }
  let modelsConfigState: {
    config_path: string
    auto_sync: boolean
    schedule_hours: number[]
    default_model: string
    default_effort: string
    allow_auto_fallback: boolean
    aliases: Record<string, string>
    quota_rules: Array<{ pattern: string; group: string }>
    orchestrator_presets: Array<{ id: string; name: string; planner: string | null; executor: string | null }>
    hidden_models: string[]
  } = {
    config_path: 'agy_models.json',
    auto_sync: true,
    schedule_hours: [0, 6, 12, 18],
    default_model: 'gemini-4-hydrogen-high',
    default_effort: 'high',
    allow_auto_fallback: true,
    aliases: {},
    quota_rules: [],
    orchestrator_presets: [
      { id: 'preset-1', name: 'Neon', planner: 'gemini-4-neon-high', executor: 'gemini-4-hydrogen-high' },
      { id: 'preset-2', name: 'Carbon', planner: 'gemini-4-carbon-high', executor: 'gemini-4-hydrogen-high' },
    ],
    hidden_models: [],
  }
  const called: Array<{ method: string; path: string; body?: unknown }> = []

  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    called.push({ method, path, body })
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })

    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: modelsPayload, synced_at: '2026-11-25T06:00:00+08:00' })
    if (path === '/api/anti/models/sync' && method === 'POST') {
      modelsPayload = syncedModels
      return reply({ items: syncedModels, synced_at: '2026-11-25T09:30:00+08:00' })
    }
    if (path === '/api/anti/models/config' && method === 'GET') return reply(modelsConfigState)
    if (path === '/api/anti/models/config' && method === 'PATCH') {
      modelsConfigState = {
        ...modelsConfigState,
        ...(body as Record<string, unknown>),
      }
      return reply(modelsConfigState)
    }
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/profiles/default/orchestrator' && method === 'GET') return reply(orchestratorState)
    if (path === '/api/anti/profiles/default/orchestrator' && method === 'PATCH') {
      orchestratorState = { profile_id: 'default', ...(body as { planner: string | null; executor: string | null }) }
      return reply(orchestratorState)
    }
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs` && method === 'POST') {
      return reply({
        id: 'r-orch-submit',
        operation: (body as { operation: string }).operation,
        prompt: (body as { prompt: string }).prompt,
        status: 'running',
        model: (body as { model: string }).model,
        effort: (body as { effort: string }).effort,
        mode: 'plan',
        permission_mode: 'approval-required',
      })
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return reply([
        {
          id: 'r-fb-ui',
          operation: 'op-fb-ui',
          prompt: 'Run hybrid',
          status: 'success',
          model: 'old-hybrid',
          effective_model: 'gemini-4-hydrogen-high',
          fallback_notice: '当前账号不支持模型「old-hybrid」，已自动回退至「gemini-4-hydrogen-high」执行',
          answer: '完成',
          mode: 'plan',
          permission_mode: 'approval-required',
        },
      ])
    }
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-fallback-notice]')?.textContent).toContain('old-hybrid')
    })

    // 1. Header is clean: no standalone sync button, no standalone effort select, no standalone Orch trigger button
    expect(host.querySelector('button[aria-label="同步上游模型"]')).toBeNull()
    expect(host.querySelector('button[aria-label="思考等级"]')).toBeNull()
    expect(host.querySelector('button[aria-label="Orchestrator 角色设置"]')).toBeNull()
    const modelBtn = host.querySelector<HTMLButtonElement>('button[aria-label="模型"]')!
    expect(modelBtn.querySelector('[data-anti-effort-badge]')?.textContent).toBe('High')

    // 2. Open model selector and click Orch · Neon -> closes immediately, hides effort badge, aligns backend
    await act(async () => { modelBtn.click() })
    const orchOption = [...document.body.querySelectorAll<HTMLElement>('[role="option"]')].find(
      el => el.textContent?.includes('Orch · Neon'),
    )!
    await act(async () => { orchOption.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(modelBtn.getAttribute('aria-expanded')).toBe('false')
      expect(modelBtn.querySelector('[data-anti-effort-badge]')).toBeNull()
      expect(modelBtn.textContent).toContain('Orch · Neon')
      expect(called.some(c => c.method === 'PATCH' && c.path === '/api/anti/profiles/default/orchestrator')).toBe(true)
    })

    // 3. Re-open dropdown and click "模型筛选与 Orch 预设" -> opens standalone Orchestrator modal
    await act(async () => { modelBtn.click() })
    const openSettingsBtn = document.body.querySelector<HTMLButtonElement>('[data-anti-open-model-settings]')!
    await act(async () => { openSettingsBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(document.body.querySelector('[aria-labelledby="agy-orchestrator-title"]')).not.toBeNull()
      expect(document.body.querySelector('[data-anti-orchestrator-section]')).not.toBeNull()
      expect(document.body.querySelector('[data-anti-model-visibility-section]')).not.toBeNull()
    })

    // Sync upstream models inside modal
    const syncBtn = document.body.querySelector<HTMLButtonElement>('[data-anti-models-orch-section] button[aria-label="同步上游模型"]')!
    await act(async () => { syncBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.method === 'POST' && c.path === '/api/anti/models/sync')).toBe(true)
    })

    // 4. Planner candidates strictly align with official roles (no GPT-OSS 120B); Carbon omits XHigh effort
    const planner1Select = document.body.querySelector<HTMLSelectElement>('select[aria-label="预设 1 Planner 模型"]')!
    const planner1Options = [...planner1Select.options].map(o => o.value)
    expect(planner1Options).not.toContain('gpt-oss-120b')
    expect(planner1Options).toContain('gemini-4-neon')
    expect(planner1Options).toContain('gemini-4-carbon')

    const preset2EffortGroup = document.body.querySelector<HTMLElement>('[role="radiogroup"][aria-label="预设 2 Planner 思考等级"]')!
    expect(preset2EffortGroup.textContent).not.toContain('XHigh')

    // Customize Preset 1 name + planner xhigh + executor medium + hide GPT-OSS 120B, then click 保存设置
    const preset1NameInput = document.body.querySelector<HTMLInputElement>('input[aria-label="预设 1 名称"]')!
    const preset1PlannerXHigh = document.body.querySelector<HTMLButtonElement>(
      '[role="radiogroup"][aria-label="预设 1 Planner 思考等级"] button[aria-label="xhigh"]',
    )!
    const preset1ExecMedium = document.body.querySelector<HTMLButtonElement>(
      '[role="radiogroup"][aria-label="预设 1 Executor 思考等级"] button[aria-label="medium"]',
    )!
    const hideGptCheckbox = document.body.querySelector<HTMLInputElement>('input[aria-label="显示模型 GPT-OSS 120B"]')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(preset1NameInput, '主力架构')
      preset1NameInput.dispatchEvent(new Event('input', { bubbles: true }))
      preset1NameInput.dispatchEvent(new Event('change', { bubbles: true }))
      preset1PlannerXHigh.click()
      preset1ExecMedium.click()
      hideGptCheckbox.click()
    })

    const saveBtn = [...document.body.querySelectorAll<HTMLButtonElement>('[aria-labelledby="agy-orchestrator-title"] button')].find(
      b => b.textContent?.trim() === '保存设置',
    )!
    await act(async () => { saveBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(
        c => c.method === 'PATCH'
          && c.path === '/api/anti/models/config'
          && JSON.stringify((c.body as { hidden_models?: string[] })?.hidden_models) === JSON.stringify(['gpt-oss-120b']),
      )).toBe(true)
      expect(modelBtn.textContent).toContain('Orch · 主力架构')
    })

    // Close modal, confirm dropdown hides GPT-OSS 120B and shows renamed preset, then submit a run with role alignment fields
    const closeOrchBtn = [...document.body.querySelectorAll<HTMLButtonElement>('[aria-labelledby="agy-orchestrator-title"] button')].find(
      b => b.textContent?.trim() === '关闭',
    )!
    await act(async () => { closeOrchBtn.click() })
    await flush()

    await act(async () => { modelBtn.click() })
    const dropdownText = [...document.body.querySelectorAll<HTMLElement>('[role="option"]')].map(el => el.textContent).join(' | ')
    expect(dropdownText).not.toContain('GPT-OSS 120B')
    expect(dropdownText).toContain('Orch · 主力架构')
    await act(async () => { modelBtn.click() })

    const textarea = host.querySelector<HTMLTextAreaElement>('textarea')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, 'Run aligned preset')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    await vi.waitFor(async () => {
      await flush()
      const submitCall = called.find(c => c.method === 'POST' && c.path === `/api/anti/sessions/${session.id}/runs`)
      expect(submitCall).toBeDefined()
      expect(submitCall?.body).toMatchObject({
        model: 'gemini-pro-orchestrator-neon',
        orchestrator_planner: 'gemini-4-neon-xhigh',
        orchestrator_executor: 'gemini-4-hydrogen-medium',
      })
    })

    // Account management modal stays strictly account-focused (no model settings tab or subtitle)
    await act(async () => { host.querySelector<HTMLButtonElement>('[data-anti-account-pill]')!.click() })
    await vi.waitFor(async () => {
      await flush()
      const accDialog = document.body.querySelector('[aria-labelledby="agy-accounts-title"]')
      expect(accDialog).not.toBeNull()
      expect(accDialog?.querySelector('[data-anti-models-orch-section]')).toBeNull()
      expect(accDialog?.querySelector('[role="tab"]')).toBeNull()
      expect(accDialog?.textContent).not.toContain('所有会话共用上下文与配置')
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('displays compact k/M usage units with exact breakdown tooltip and repairs legacy >100% cache ratio', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's-compact-usage', title: 'Compact usage', project: 'demo', workspace: 'D:/demo' }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-pro-orchestrator-neon', display_name: 'Orchestrator (Neon)', is_orchestrator: true }] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return reply([{
        id: 'r-high-cache',
        operation: 'op-high-cache',
        prompt: 'Analyze repo',
        status: 'success',
        answer: 'Done',
        model: 'gemini-pro-orchestrator-neon',
        mode: 'accept-edits',
        permission_mode: 'full-access',
        usage: {
          input_tokens: 778_033,
          output_tokens: 90_537,
          cache_read_tokens: 4_683_759,
          cache_write_tokens: 0,
          thinking_tokens: 29_726,
          model_calls: 3,
          avg_ttft_ms: 850,
          ttft_samples: 3,
        },
      }])
    }
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-run-usage]')?.textContent).toContain('5.46M in')
    })

    const usageEl = host.querySelector<HTMLElement>('[data-anti-run-usage]')!
    expect(usageEl.textContent).toBe('5.46M in · 90.5k out · 缓存 86% · 3 次调用 · 首字均值 850ms')
    expect(usageEl.textContent).not.toContain('think')
    expect(usageEl.getAttribute('title')).toBe(
      '总输入 5,461,792（新输入 778,033 + 缓存命中 4,683,759） · 输出 90,537 · 缓存命中率 85.8% · 模型调用 3 次 · 首字平均时间 850ms（3 次调用平均）',
    )
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('never auto-refreshes usage on a timer and only queries on explicit manual click', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-11-25T10:00:00Z'))

  let usageCalls = 0
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path === '/api/anti/account-usage') {
      usageCalls += 1
      return {
        ok: true,
        status: 200,
        json: async () => ({
          state: 'authenticated',
          rows: [{ model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 90, resets_at: '2026-11-30T08:00:00Z' }],
        }),
      }
    }
    if (path === '/api/anti/quota') return { ok: true, status: 200, json: async () => [] }
    if (path === '/api/anti/stats?today=true') {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          window_hours: 24, total_runs: 0, success_runs: 0, failed_runs: 0,
          rate_limited_runs: 0, total_tokens: 0, cache_hit_ratio: 0, estimated_cost_usd: 0,
        }),
      }
    }
    throw new Error(`Unexpected request: ${path}`)
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)

  try {
    await act(async () => root.render(
      <QueryClientProvider client={cache}>
        <AntiAccountUsageButton running onChecked={() => {}} />
      </QueryClientProvider>,
    ))

    // Even after 30 minutes of visible dwell, 0 automatic quota probes are fired
    await act(async () => { await vi.advanceTimersByTimeAsync(30 * 60 * 1000) })
    expect(usageCalls).toBe(0)

    // Manual click on button triggers exactly 1 probe
    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[aria-label="检测反重力额度"]')!.click()
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(usageCalls).toBe(1)

    // Another 30 minutes later -> still no automatic re-query
    await act(async () => { await vi.advanceTimersByTimeAsync(30 * 60 * 1000) })
    expect(usageCalls).toBe(1)

    // Manual click on popover "刷新" button triggers call #2
    await act(async () => {
      document.body.querySelector<HTMLButtonElement>('button[aria-label="刷新反重力额度"]')!.click()
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(usageCalls).toBe(2)
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  }
})

it('renders layered account cards with Gemini 5h/weekly bars, single card settings entry, expandable details, and no bulk refresh-all', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const freshAt = new Date(Date.now() - 60_000).toISOString()
  const staleAt = new Date(Date.now() - 2 * 3_600_000).toISOString()
  const refreshCalls: string[] = []
  const tierPatches: Array<{ path: string; body: Record<string, unknown> }> = []
  let profilesPayload: {
    active: string
    profiles: Array<{
      id: string
      name: string
      has_credentials: boolean
      auth_state: string
      account_tier?: string
      account_tier_name?: string
      usage?: {
        checked_at: string
        min_remaining_pct: number
        rows: Array<{ model: string; limit: string; remaining_pct: number; resets_at: string | null }>
      }
    }>
  } = {
    active: 'main',
    profiles: [
      {
        id: 'default',
        name: '系统默认',
        has_credentials: true,
        auth_state: 'authenticated',
      },
      {
        id: 'main',
        name: '主账号',
        has_credentials: true,
        auth_state: 'authenticated',
        account_tier: 'ultra',
        account_tier_name: 'Google AI Ultra',
        usage: {
          checked_at: staleAt,
          min_remaining_pct: 40,
          rows: [
            { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 82, resets_at: '2026-11-26T12:00:00Z' },
            { model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 64.5, resets_at: '2026-12-01T00:00:00Z' },
            { model: 'Claude & GPT (shared)', limit: 'Five Hour Limit Remaining', remaining_pct: 40, resets_at: '2026-11-26T12:00:00Z' },
            { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 100, resets_at: null },
          ],
        },
      },
      {
        id: 'backup',
        name: '备用账号',
        has_credentials: true,
        auth_state: 'authenticated',
        account_tier: 'pro',
        account_tier_name: 'Google AI Pro',
        usage: {
          checked_at: freshAt,
          min_remaining_pct: 18,
          rows: [
            { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 18, resets_at: '2026-11-26T12:00:00Z' },
            { model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 55, resets_at: '2026-12-01T00:00:00Z' },
          ],
        },
      },
    ],
  }

  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply(profilesPayload)
    if (path.startsWith('/api/anti/profiles/') && init?.method === 'PATCH') {
      const body = JSON.parse(String(init.body || '{}')) as Record<string, unknown>
      tierPatches.push({ path, body })
      const targetId = path.split('/').pop()
      profilesPayload = {
        ...profilesPayload,
        profiles: profilesPayload.profiles.map(p => (
          p.id === targetId
            ? {
                ...p,
                account_tier: (body.account_tier as string) || undefined,
                account_tier_name: body.account_tier === 'pro' ? 'Google AI Pro' : undefined,
              }
            : p
        )),
      }
      return reply(profilesPayload)
    }
    if (path === '/api/projects') return reply({ items: [] })
    if (path.startsWith('/api/file-transfer')) return reply([])
    if (path === '/api/anti/sessions') return reply([])
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path.startsWith('/api/anti/account-usage') && init?.method === 'POST') {
      refreshCalls.push(path)
      return reply({ state: 'authenticated', rows: profilesPayload.profiles[1].usage!.rows })
    }
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-account-pill]')).not.toBeNull()
    })

    // Outer pill keeps cached visible 5h percentage (ignoring hidden Claude 5h) & tier visual effect without tier text label
    const outerPill = host.querySelector<HTMLButtonElement>('[data-anti-account-pill]')!
    expect(outerPill.dataset.accountTier).toBe('ultra')
    expect(outerPill.className).toContain('ga-account-pill--ultra')
    expect(outerPill.getAttribute('title')).toContain('Google AI Ultra')
    expect(outerPill.textContent).toContain('82%')
    expect(outerPill.textContent).not.toContain('40%')
    expect(outerPill.textContent).not.toMatch(/ultra/i)

    // Open Account Management modal -> NO automatic refresh-all or quota probe, and 'default' is excluded from cards
    await act(async () => { outerPill.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(document.body.querySelector('[data-account-card="main"]')).not.toBeNull()
    })
    expect(refreshCalls).toEqual([])

    const dialog = document.body.querySelector('[role="dialog"][aria-labelledby="agy-accounts-title"]')!
    const listWidth = dialog.parentElement!.style.width
    expect(dialog.querySelector('h2')?.textContent).toBe('账号管理')
    expect(dialog.querySelector('[role="tab"]')).toBeNull()
    expect(dialog.querySelector('[data-account-card="default"]')).toBeNull()
    expect(dialog.textContent).not.toContain('所有会话共用上下文与配置')
    expect(dialog.querySelector('button[aria-label="刷新全部额度"]')).toBeNull()
    expect(dialog.querySelector('button[aria-label="添加账号"]')).not.toBeNull()
    expect(dialog.querySelector('button[aria-label="账号管理设置"]')).toBeNull()

    // Top-right button switches to compact add-account view with identical width
    await act(async () => { dialog.querySelector<HTMLButtonElement>('button[aria-label="添加账号"]')!.click() })
    await flush()
    expect(dialog.querySelector('[data-account-add-view]')).not.toBeNull()
    expect(dialog.parentElement!.style.width).toBe(listWidth)
    await act(async () => { dialog.querySelector<HTMLButtonElement>('button[aria-label="返回账号列表"]')!.click() })
    await flush()

    // Account cards show clean identity + tier badge without proactive quota bars
    const mainCard = dialog.querySelector('[data-account-card="main"]')!
    const backupCard = dialog.querySelector('[data-account-card="backup"]')!
    expect(mainCard.querySelector('[data-account-tier-badge="ultra"]')?.textContent).toContain('Ultra')
    expect(backupCard.querySelector('[data-account-tier-badge="pro"]')?.textContent).toContain('Pro')
    expect(mainCard.querySelector('[role="progressbar"]')).toBeNull()
    expect(mainCard.querySelector('[data-account-quota-details="main"]')).toBeNull()
    expect(mainCard.querySelector('button[aria-label="查询额度：主账号"]')).not.toBeNull()
    expect(mainCard.querySelector('button[aria-label="账号设置：主账号"]')).not.toBeNull()
    expect(backupCard.querySelector('button[aria-label="切换到备用账号"]')).not.toBeNull()

    // Click "查询额度" on card -> probes backend and expands shared quota progress bars (with '(shared)' stripped)
    const queryBtn = mainCard.querySelector<HTMLButtonElement>('button[aria-label="查询额度：主账号"]')!
    await act(async () => { queryBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(refreshCalls).toEqual(['/api/anti/account-usage?profile_id=main'])
      expect(mainCard.querySelector('[data-account-quota-details="main"]')).not.toBeNull()
    })
    const details = mainCard.querySelector('[data-account-quota-details="main"]')!
    expect(details.querySelector('[data-anti-quota-bars]')).not.toBeNull()
    expect(details.textContent).toContain('Claude & GPT')
    expect(details.textContent).not.toContain('(shared)')
    expect(details.textContent).not.toContain('40%')
    expect(details.textContent).toContain('100%')
    expect(details.querySelectorAll('[role="progressbar"]')).toHaveLength(3)

    // Navigate into account settings -> uniform width, no duplicated quota/add blocks, manual tier tagging works cleanly via PATCH
    await act(async () => {
      mainCard.querySelector<HTMLButtonElement>('button[aria-label="账号设置：主账号"]')!.click()
    })
    await flush()
    expect(dialog.parentElement!.style.width).toBe(listWidth)
    expect(dialog.querySelector('[data-account-settings-tier="ultra"]')?.textContent).toContain('Google AI Ultra')
    const proTierBtn = dialog.querySelector<HTMLButtonElement>('[data-account-tier-option="pro"]')!
    await act(async () => { proTierBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(tierPatches).toEqual([{ path: '/api/anti/profiles/main', body: { account_tier: 'pro' } }])
    })
    await act(async () => { dialog.querySelector<HTMLButtonElement>('button[aria-label="返回账号列表"]')!.click() })
    await flush()

    // Escape closes the dropdown and returns focus to trigger pill; outside pointerdown also dismisses it
    await act(async () => {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    })
    await flush()
    expect(document.body.querySelector('[role="dialog"][aria-labelledby="agy-accounts-title"]')).toBeNull()
    expect(document.activeElement).toBe(outerPill)
    await act(async () => { outerPill.click() })
    await flush()
    expect(document.body.querySelector('[role="dialog"][aria-labelledby="agy-accounts-title"]')).not.toBeNull()
    await act(async () => {
      document.body.dispatchEvent(new Event('pointerdown', { bubbles: true }))
    })
    await flush()
    expect(document.body.querySelector('[role="dialog"][aria-labelledby="agy-accounts-title"]')).toBeNull()

    // Alert state suppresses tier shimmer class on outer pill so warning/login-required remains dominant
    profilesPayload = {
      ...profilesPayload,
      profiles: profilesPayload.profiles.map(p => (
        p.id === 'main' ? { ...p, auth_state: 'login_required' } : p
      )),
    }
    await act(async () => { await cache.refetchQueries({ queryKey: ['agy-profiles'] }) })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector<HTMLButtonElement>('[data-anti-account-pill]')?.className).not.toContain('ga-account-pill--pro')
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('previews cached quota popover on hover without network refresh, keeps open onto panel, and pins on click', async () => {
  vi.useFakeTimers()
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  let usageCalls = 0
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/anti/account-usage') {
      usageCalls += 1
      return reply({
        state: 'authenticated',
        rows: [
          { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 77, resets_at: '2026-11-26T12:00:00Z' },
        ],
      })
    }
    if (path === '/api/anti/quota') return reply([])
    if (path === '/api/anti/stats?today=true') {
      return reply({
        window_hours: 24, total_runs: 1, success_runs: 1, failed_runs: 0,
        rate_limited_runs: 0, total_tokens: 100, cache_hit_ratio: 0.5, estimated_cost_usd: 0.01,
      })
    }
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const dialog = () => document.body.querySelector<HTMLElement>('[role=dialog][aria-label="反重力剩余额度"]')

  try {
    await act(async () => root.render(
      <QueryClientProvider client={cache}>
        <AntiAccountUsageButton
          running
          profileName="系统默认"
          cachedUsage={{
            checked_at: new Date(Date.now() - 3_600_000).toISOString(),
            min_remaining_pct: 64.5,
            rows: [
              { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 82, resets_at: '2026-11-26T12:00:00Z' },
              { model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 64.5, resets_at: '2026-12-01T00:00:00Z' },
            ],
          }}
          onChecked={() => {}}
        />
      </QueryClientProvider>,
    ))

    const btn = host.querySelector<HTMLButtonElement>('button[aria-label="检测反重力额度"]')!
    await act(async () => {
      btn.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }))
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(usageCalls).toBe(0)
    expect(dialog()?.textContent).toContain('缓存 ')
    expect(dialog()?.textContent).toContain('82%')
    expect(dialog()?.textContent).toContain('64.5%')

    // Moving pointer from trigger button onto the portal popover wrapper preserves hover preview
    const panelWrapper = dialog()!.parentElement!
    await act(async () => {
      btn.dispatchEvent(new MouseEvent('mouseout', { bubbles: true, relatedTarget: panelWrapper }))
      panelWrapper.dispatchEvent(new MouseEvent('mouseover', { bubbles: true, relatedTarget: btn }))
      await vi.advanceTimersByTimeAsync(200)
    })
    expect(dialog()).not.toBeNull()
    expect(usageCalls).toBe(0)

    // Leaving panel dismisses after short grace delay
    await act(async () => {
      panelWrapper.dispatchEvent(new MouseEvent('mouseout', { bubbles: true, relatedTarget: document.body }))
      await vi.advanceTimersByTimeAsync(200)
    })
    expect(dialog()).toBeNull()
    expect(usageCalls).toBe(0)

    // Hover then click trigger button -> pins panel and triggers live refresh
    await act(async () => {
      btn.dispatchEvent(new MouseEvent('mouseover', { bubbles: true }))
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(dialog()).not.toBeNull()
    expect(usageCalls).toBe(0)
    await act(async () => {
      btn.click()
      await vi.advanceTimersByTimeAsync(0)
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(usageCalls).toBe(1)
    expect(dialog()?.textContent).toContain('77%')

    // Leaving pinned popover keeps it open until explicitly dismissed by clicking button again
    await act(async () => {
      btn.dispatchEvent(new MouseEvent('mouseout', { bubbles: true, relatedTarget: document.body }))
      await vi.advanceTimersByTimeAsync(200)
    })
    expect(dialog()).not.toBeNull()

    await act(async () => {
      btn.click()
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(dialog()).toBeNull()
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  }
})

it('selects the session from ?session= query param and highlights unread completed runs from /api/anti/sessions', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const sessionsPayload = [
    {
      id: 'anti-1',
      project: 'demo',
      title: '最近空闲',
      workspace: 'D:/demo',
      updated_at: '2026-11-26T10:00:00Z',
      active_run_id: null,
      completed_run_id: null,
      last_outcome: null,
      last_error: null,
      has_conversation: true,
      acp_connected: false,
      profile_id: null,
      grants: [],
      engine: 'anti',
    },
    {
      id: 'anti-2',
      project: 'demo',
      title: '后台已完成',
      workspace: 'D:/demo',
      updated_at: '2026-11-26T09:00:00Z',
      active_run_id: null,
      completed_run_id: 'run-done-2',
      last_outcome: 'completed',
      last_error: null,
      has_conversation: true,
      acp_connected: false,
      profile_id: null,
      grants: [],
      engine: 'anti',
    },
  ]
  const fetchMock = vi.fn(async (path: string) => {
    const reply = (data: unknown) => ({ ok: true, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/anti/status') return reply({ state: 'ready', agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/sessions') return reply(sessionsPayload)
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen' }] })
    if (path === '/api/anti/models/config') return reply({ config_path: '', orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/sessions/anti-1/runs' || path === '/api/anti/sessions/anti-2/runs') return reply([])
    if (path === '/api/anti/quota') return reply([])
    if (path === '/api/anti/stats?today=true') {
      return reply({ window_hours: 24, total_runs: 0, success_runs: 0, failed_runs: 0, rate_limited_runs: 0, total_tokens: 0, cache_hit_ratio: 0, estimated_cost_usd: 0 })
    }
    throw new Error(`Unexpected request: ${path}`)
  })
  vi.stubGlobal('fetch', fetchMock)
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  function LocationProbe() {
    const loc = useLocation()
    return <output data-loc={`${loc.pathname}${loc.search}`} />
  }
  try {
    await act(async () => root.render(
      <QueryClientProvider client={cache}>
        <MemoryRouter initialEntries={['/anti?session=anti-2']}>
          <AntiChat />
          <LocationProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    ))
    await vi.waitFor(async () => {
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)) })
      const completedRow = host.querySelector('[data-session-id="anti-2"]')
      expect(completedRow?.getAttribute('data-activity')).toBe('completed')
      expect(completedRow?.querySelector('[aria-current="page"]')).not.toBeNull()
      // Deep link ?session= is preserved in URL and selecting another session updates ?session=
      expect(host.querySelector('output')?.getAttribute('data-loc')).toBe('/anti?session=anti-2')
    })

    const firstRowBtn = host.querySelector<HTMLButtonElement>('[data-session-id="anti-1"] button')!
    await act(async () => firstRowBtn.click())
    expect(host.querySelector('output')?.getAttribute('data-loc')).toBe('/anti?session=anti-1')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('keeps cached quota rows and layout stable while pending or failing, then syncs profile cache on refresh', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const initialCheckedAt = new Date(Date.now() - 120_000).toISOString()
  let resolveProbe: ((res: unknown) => void) | null = null
  const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })

  vi.stubGlobal('fetch', vi.fn((path: string) => {
    if (path === '/api/anti/account-usage') {
      return new Promise(resolve => {
        resolveProbe = resolve
      })
    }
    if (path === '/api/anti/quota') return Promise.resolve(reply([]))
    if (path === '/api/anti/stats?today=true') {
      return Promise.resolve(reply({
        window_hours: 24, total_runs: 1, success_runs: 1, failed_runs: 0,
        rate_limited_runs: 0, total_tokens: 100, cache_hit_ratio: 0.5, estimated_cost_usd: 0.01,
      }))
    }
    return Promise.resolve(reply({}))
  }))

  const initialRows = [
    { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 70, resets_at: '2026-12-01T00:00:00Z' },
    { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 80, resets_at: '2026-11-26T15:00:00Z' },
  ]
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  cache.setQueryData(['agy-profiles'], {
    active: 'default',
    profiles: [{
      id: 'default',
      name: '系统默认',
      has_credentials: true,
      auth_state: 'authenticated',
      usage: { checked_at: initialCheckedAt, min_remaining_pct: 70, rows: initialRows },
    }],
  })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const dialog = () => document.body.querySelector<HTMLElement>('[role=dialog][aria-label="反重力剩余额度"]')
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 10)) })

  try {
    await act(async () => root.render(
      <QueryClientProvider client={cache}>
        <AntiAccountUsageButton
          running
          profileName="系统默认"
          cachedUsage={{ checked_at: initialCheckedAt, min_remaining_pct: 70, rows: initialRows }}
          onChecked={() => {}}
        />
      </QueryClientProvider>,
    ))

    // Trigger click -> opens dialog & starts refresh (in flight)
    const triggerBtn = host.querySelector<HTMLButtonElement>('button[aria-label="检测反重力额度"]')!
    await act(async () => { triggerBtn.click() })
    await flush()

    const refreshBtn = dialog()!.querySelector<HTMLButtonElement>('button[aria-label="刷新反重力额度"]')!
    expect(refreshBtn.className).toContain('w-[4.25rem]')
    expect(refreshBtn.textContent).toBe('检测中')
    // Status line & sorted cached progress bars stay intact while refreshing (no hide/pop jump, '(shared)' stripped)
    expect(dialog()!.querySelector('[data-anti-usage-status]')?.textContent).toContain('缓存 ')
    expect(dialog()!.querySelectorAll('[role="progressbar"]')).toHaveLength(2)
    const pendingModels = [...dialog()!.querySelectorAll('[data-anti-quota-bars] > li')].map(li => li.querySelector('span')?.textContent)
    expect(pendingModels).toEqual(['Gemini', 'Claude & GPT'])
    expect(dialog()!.textContent).not.toContain('(shared)')

    // Empty probe failure keeps existing rows and shows detail message below
    await act(async () => {
      resolveProbe!(reply({ state: 'unverified', rows: [], detail: '网络超时，请稍后再试' }))
    })
    await flush()
    expect(dialog()!.textContent).toContain('80%')
    expect(dialog()!.textContent).toContain('70%')
    expect(dialog()!.textContent).toContain('网络超时，请稍后再试')

    // Second refresh succeeds with Reported Quota fallback -> sorts deterministically, translates label, updates profiles cache
    resolveProbe = null
    await act(async () => { refreshBtn.click() })
    await flush()
    await act(async () => {
      resolveProbe!(reply({
        state: 'authenticated',
        rows: [
          { model: 'Claude', limit: 'Reported Quota', remaining_pct: 35, resets_at: '2026-11-26T16:00:00Z' },
          { model: 'Gemini', limit: 'Reported Quota', remaining_pct: 76, resets_at: null },
        ],
      }))
    })
    await flush()
    expect(dialog()!.querySelector('[data-anti-usage-status]')?.textContent).toContain('更新于')
    expect(dialog()!.textContent).toContain('当前额度')
    const settledModels = [...dialog()!.querySelectorAll('ul > li')].map(li => li.querySelector('span')?.textContent)
    expect(settledModels).toEqual(['Gemini', 'Claude'])
    const cachedProfiles = cache.getQueryData<{ profiles: Array<{ id: string; usage?: { min_remaining_pct?: number; rows: Array<{ model: string }> } }> }>(['agy-profiles'])
    expect(cachedProfiles?.profiles[0].usage?.min_remaining_pct).toBe(35)
    expect(cachedProfiles?.profiles[0].usage?.rows.map(r => r.model)).toEqual(['Gemini', 'Claude'])
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})




it('renders per-model cost breakdown in AntiAccountUsageButton stats footer', async () => {
  const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
  vi.stubGlobal('fetch', vi.fn((path: string) => {
    if (path === '/api/anti/account-usage') {
      return Promise.resolve(reply({
        state: 'authenticated',
        rows: [{ model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 90, resets_at: null }],
      }))
    }
    if (path === '/api/anti/quota') return Promise.resolve(reply([]))
    if (path.startsWith('/api/anti/stats')) {
      return Promise.resolve(reply({
        window_hours: 0,
        total_runs: 1,
        success_runs: 1,
        failed_runs: 0,
        rate_limited_runs: 0,
        total_tokens: 155_000,
        cache_hit_ratio: 0.5,
        estimated_cost_usd: 0.0042,
        by_model: [
          {
            model: 'gemini-4-neon',
            display_name: 'Gemini 4 Neon',
            runs: 1,
            calls: 1,
            roles: ['planner'],
            input_tokens: 50_000,
            output_tokens: 2_000,
            cache_read_tokens: 0,
            cache_write_tokens: 0,
            thinking_tokens: 0,
            estimated_cost_usd: 0.003,
          },
          {
            model: 'claude-sonnet-5-5',
            display_name: 'Claude Sonnet 5.5',
            runs: 1,
            calls: 2,
            roles: ['executor'],
            input_tokens: 100_000,
            output_tokens: 3_000,
            cache_read_tokens: 77_500,
            cache_write_tokens: 0,
            thinking_tokens: 0,
            estimated_cost_usd: 0.0012,
          },
        ],
      }))
    }
    return Promise.resolve(reply({}))
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const dialog = () => document.body.querySelector<HTMLElement>('[role=dialog][aria-label="反重力剩余额度"]')
  const flush = () => act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })

  try {
    await act(async () => root.render(
      <QueryClientProvider client={cache}>
        <AntiAccountUsageButton running profileName="系统默认" onChecked={() => {}} />
      </QueryClientProvider>,
    ))
    const btn = host.querySelector<HTMLButtonElement>('button[aria-label="检测反重力额度"]')!
    await act(async () => { btn.click() })
    await flush()
    await flush()

    // Per-model breakdown is collapsed by default behind the "明细" button, and strips (规划)/(执行) suffixes
    expect(dialog()?.querySelector('[data-anti-usage-by-model]')).toBeNull()
    const toggleBtn = dialog()?.querySelector<HTMLButtonElement>('[data-anti-usage-breakdown-toggle]')
    expect(toggleBtn).not.toBeNull()
    expect(toggleBtn!.textContent).toContain('明细')
    await act(async () => { toggleBtn!.click() })
    await flush()

    const byModelEl = dialog()?.querySelector('[data-anti-usage-by-model]')
    expect(byModelEl).not.toBeNull()
    expect(byModelEl!.textContent).toContain('Gemini 4 Neon')
    expect(byModelEl!.textContent).toContain('Claude Sonnet 5.5')
    expect(byModelEl!.textContent).not.toContain('(规划)')
    expect(byModelEl!.textContent).not.toContain('(执行)')
    expect(byModelEl!.textContent).toContain('~$0.003')
    expect(byModelEl!.textContent).toContain('~$0.0012')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('enforces closeOnBackdrop=false on AntiChat creating modal, guards dirty AntiAgyProfiles close, and ignores stale codeLoginStatus after cancel', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
  let resolveStatus!: (res: Response) => void
  const statusPending = new Promise<Response>((resolve) => { resolveStatus = resolve })
  const profilesPayload = {
    active: 'work',
    login_profile: null,
    profiles: [
      { id: 'work', name: '工作', auth_state: 'authenticated', has_credentials: true, path: 'C:/work' },
    ],
  }
  vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path === '/api/anti/status' || path === '/api/anti/daemon/status') return Promise.resolve(reply({ state: 'ready', managed: true, active_count: 0, agy_available: true, auth_state: 'authenticated' }))
    if (path === '/api/file-transfer') return Promise.resolve(reply([]))
    if (path === '/api/anti/profiles') return Promise.resolve(reply(profilesPayload))
    if (path === '/api/anti/sessions') return Promise.resolve(reply([]))
    if (path === '/api/anti/models') return Promise.resolve(reply({ items: [] }))
    if (path === '/api/anti/models/config') return Promise.resolve(reply({ orchestrator_presets: [], hidden_models: [] }))
    if (path === '/api/anti/profiles/work/login/start' && init?.method === 'POST') {
      return Promise.resolve(reply({ flow_id: 'flow-stale', profile_id: 'work', phase: 'waiting_code', authorization_url: 'https://accounts.google.com/auth' }))
    }
    if (path === '/api/anti/profiles/login/status/flow-stale' && (!init?.method || init.method === 'GET')) {
      return statusPending
    }
    if (path === '/api/anti/profiles/login/cancel/flow-stale' && init?.method === 'POST') {
      return Promise.resolve(reply({ ok: true }))
    }
    return Promise.resolve(reply({}))
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })
  const confirmSpy = vi.spyOn(dialog, 'confirm').mockResolvedValueOnce(false).mockResolvedValueOnce(true)

  try {
    await act(async () => root.render(
      <QueryClientProvider client={cache}>
        <MemoryRouter>
          <AntiChat />
        </MemoryRouter>
      </QueryClientProvider>,
    ))
    await flush()

    // 1. creating modal ignores backdrop clicks
    const createBtn = host.querySelector<HTMLButtonElement>('[data-testid="create-session-empty"]')!
    await act(async () => { createBtn.click() })
    await flush()
    const createDialog = document.body.querySelector('[aria-labelledby="anti-create-session-title"]')!
    expect(createDialog).not.toBeNull()
    await act(async () => {
      createDialog.parentElement!.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    })
    expect(document.body.querySelector('[aria-labelledby="anti-create-session-title"]')).not.toBeNull()
    await act(async () => {
      const cancelBtn = [...createDialog.querySelectorAll('button')].find(b => b.textContent?.trim() === '取消')!
      cancelBtn.click()
    })
    expect(document.body.querySelector('[aria-labelledby="anti-create-session-title"]')).toBeNull()

    // 2. AntiAgyProfiles dirty add-form confirms before discarding on close
    const accountsBtn = [...host.querySelectorAll('button')].find(b => b.getAttribute('aria-label')?.startsWith('Agy 账号：'))!
    await act(async () => { accountsBtn.click() })
    await flush()
    await act(async () => { document.body.querySelector<HTMLButtonElement>('button[aria-label="添加账号"]')!.click() })
    await flush()
    const nameInput = document.body.querySelector('#agy-profile-name') as HTMLInputElement
    const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    await act(async () => {
      setValue.call(nameInput, '草稿账号')
      nameInput.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      document.body.querySelector<HTMLButtonElement>('[aria-labelledby="agy-accounts-title"] button[aria-label="关闭"]')!.click()
      await Promise.resolve()
    })
    expect(confirmSpy).toHaveBeenCalledTimes(1)
    expect(document.body.querySelector('[aria-labelledby="agy-accounts-title"]')).not.toBeNull()
    await act(async () => {
      document.body.querySelector<HTMLButtonElement>('[aria-labelledby="agy-accounts-title"] button[aria-label="关闭"]')!.click()
      await Promise.resolve()
    })
    expect(confirmSpy).toHaveBeenCalledTimes(2)
    expect(document.body.querySelector('[aria-labelledby="agy-accounts-title"]')).toBeNull()

    // 3. Stale codeLoginStatus response after cancelling must not resurrect codeLogin form
    await act(async () => { accountsBtn.click() })
    await flush()
    await act(async () => { document.body.querySelector<HTMLButtonElement>('button[aria-label="账号设置：工作"]')!.click() })
    await flush()
    await act(async () => { document.body.querySelector<HTMLButtonElement>('button[aria-label="授权码登录：工作"]')!.click() })
    await flush()
    expect(document.body.textContent).toContain('Google 授权码登录')

    // Trigger in-flight status refresh, then cancel before status resolves
    await act(async () => { document.body.querySelector<HTMLButtonElement>('button[aria-label="刷新授权状态"]')!.click() })
    await act(async () => {
      const cancelLoginBtn = [...document.body.querySelectorAll('button')].find(b => b.textContent?.trim() === '取消')!
      cancelLoginBtn.click()
    })
    expect(document.body.textContent).not.toContain('Google 授权码登录')

    await act(async () => {
      resolveStatus(reply({ flow_id: 'flow-stale', profile_id: 'work', phase: 'waiting_code', authorization_url: 'https://accounts.google.com/auth' }))
      await Promise.resolve()
    })
    expect(document.body.textContent).not.toContain('Google 授权码登录')
  } finally {
    confirmSpy.mockRestore()
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('confirms via dialog.confirm before clearing AntiQueuedDock items', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
  const session = {
    id: 's-q-clear',
    title: 'Queue Clear Session',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: false,
    queued_count: 1,
  }
  let queueItems = [{ id: 'q-1', prompt: '待清空消息', mode: 'plan', permission_mode: 'approval-required' }]
  let deleteCalls = 0
  vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
    const path = new URL(url, 'http://localhost').pathname
    const method = init?.method ?? 'GET'
    if (path === '/api/anti/status') return Promise.resolve(reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' }))
    if (path === '/api/anti/profiles') return Promise.resolve(reply({ active: 'default', profiles: [] }))
    if (path === '/api/anti/sessions') return Promise.resolve(reply([{ ...session, queued_count: queueItems.length }]))
    if (path === `/api/anti/sessions/${session.id}/runs`) return Promise.resolve(reply([]))
    if (path === `/api/anti/sessions/${session.id}/queue` && method === 'GET') return Promise.resolve(reply({ items: queueItems, pause_reason: null }))
    if (path === `/api/anti/sessions/${session.id}/queue` && method === 'DELETE') {
      deleteCalls += 1
      queueItems = []
      return Promise.resolve(reply({ items: [], pause_reason: null }))
    }
    if (path.startsWith('/api/anti/models')) return Promise.resolve(reply({ items: [] }))
    if (path.startsWith('/api/file-transfer')) return Promise.resolve(reply([]))
    return Promise.resolve(reply({}))
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })
  const confirmSpy = vi.spyOn(dialog, 'confirm').mockResolvedValueOnce(false).mockResolvedValueOnce(true)

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-queued-dock]')).not.toBeNull()
    })

    const clearBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-queued-dock] button')]
      .find(b => b.textContent?.trim() === '清空')!
    await act(async () => { clearBtn.click(); await Promise.resolve() })
    expect(confirmSpy).toHaveBeenCalledTimes(1)
    expect(confirmSpy).toHaveBeenCalledWith(
      '清空待发队列？',
      expect.stringContaining('1 条'),
      expect.objectContaining({ tone: 'danger' }),
    )
    expect(deleteCalls).toBe(0)
    expect(host.querySelector('[data-anti-queued-dock]')).not.toBeNull()

    await act(async () => { clearBtn.click(); await Promise.resolve() })
    await vi.waitFor(async () => {
      await flush()
      expect(deleteCalls).toBe(1)
      expect(host.querySelector('[data-anti-queued-dock]')).toBeNull()
    })
  } finally {
    confirmSpy.mockRestore()
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('routes session rename failures to toast without sticky alert and surfaces orchestrator preset persistence errors', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  for (const item of useToastStore.getState().items) {
    useToastStore.getState().dismiss(item.id)
  }
  const reply = (data: unknown, status = 200) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'content-type': 'application/json' }),
    text: async () => JSON.stringify(data),
    json: async () => JSON.parse(JSON.stringify(data)),
  })
  const session = { id: 's-toast-1', title: '初始标题', project: 'demo', workspace: 'D:/demo', has_conversation: false }
  vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
    const path = new URL(url, 'http://localhost').pathname
    const method = init?.method ?? 'GET'
    if (path === '/api/anti/status') return Promise.resolve(reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' }))
    if (path === '/api/anti/profiles') return Promise.resolve(reply({ active: 'p-1', profiles: [{ id: 'p-1', name: '主力', has_credentials: true, auth_state: 'authenticated' }] }))
    if (path === '/api/anti/sessions') return Promise.resolve(reply([session]))
    if (path === `/api/anti/sessions/${session.id}` && method === 'PATCH') {
      return Promise.resolve(reply({ detail: { message: '会话标题包含非法字符' } }, 400))
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) return Promise.resolve(reply([]))
    if (path === `/api/anti/sessions/${session.id}/queue`) return Promise.resolve(reply({ items: [], pause_reason: null }))
    if (path === '/api/anti/models') return Promise.resolve(reply({
      items: [
        { id: 'claude-sonnet-4', name: 'Claude Sonnet 4', family: 'claude' },
        { id: 'claude-orchestrator', name: 'Claude Orchestrator', is_orchestrator: true },
      ],
    }))
    if (path === '/api/anti/models/config') return Promise.resolve(reply({ orchestrator_presets: [], hidden_models: [] }))
    if (path === '/api/anti/profiles/p-1/orchestrator' && method === 'PATCH') {
      return Promise.resolve(reply({ detail: '预设同步失败' }, 500))
    }
    if (path.startsWith('/api/file-transfer')) return Promise.resolve(reply([]))
    return Promise.resolve(reply({}))
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('aside')?.textContent).toContain('初始标题')
    })

    const rowBtn = Array.from(host.querySelectorAll('aside button')).find(b => b.textContent?.includes('初始标题')) as HTMLButtonElement
    await act(async () => { rowBtn.dispatchEvent(new MouseEvent('dblclick', { bubbles: true })) })
    const input = host.querySelector<HTMLInputElement>('input[aria-label="重命名 初始标题"]')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '新标题')
      input.dispatchEvent(new Event('input', { bubbles: true }))
      input.blur()
    })

    await vi.waitFor(async () => {
      await flush()
      expect(useToastStore.getState().items.some(t => t.kind === 'error' && t.message.includes('会话标题包含非法字符'))).toBe(true)
    })
    expect(host.querySelector('p[role="alert"]')).toBeNull()

    // Select an orchestrator preset whose persistence fails -> toast.error fires
    const modelBtn = host.querySelector<HTMLButtonElement>('button[aria-label="模型"]')!
    await act(async () => { modelBtn.click() })
    await vi.waitFor(() => {
      const candidate = [...document.body.querySelectorAll<HTMLElement>('[role="option"]')].find(el => el.textContent?.includes('Orch'))
      expect(candidate).toBeDefined()
    })
    const orchOption = [...document.body.querySelectorAll<HTMLElement>('[role="option"]')].find(el => el.textContent?.includes('Orch'))!
    await act(async () => { orchOption.click() })

    await vi.waitFor(async () => {
      await flush()
      expect(useToastStore.getState().items.some(t => t.kind === 'error' && t.message.includes('预设同步失败'))).toBe(true)
    })
  } finally {
    await act(async () => root.unmount())
    for (const item of useToastStore.getState().items) {
      useToastStore.getState().dismiss(item.id)
    }
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('renders live wait banner inside the formal conversation bubble outside collapsed process details and hides it when wait clears', async () => {
  const reply = (data: unknown, status = 200) => ({
    ok: status < 400,
    status,
    json: async () => JSON.parse(JSON.stringify(data)),
  })
  const session = { id: 's-wait-ui', title: '长等待会话', project: 'demo', workspace: 'D:/demo', has_conversation: false }
  const activeRun = {
    id: 'run-wait-ui',
    prompt: '等待后台任务完成后汇报',
    status: 'running',
    started_at: new Date().toISOString(),
    model: 'claude-sonnet-4',
    mode: 'accept-edits',
    permission_mode: 'auto',
  }
  let waitActive: 'only_wait' | 'after_progress' | 'done' = 'only_wait'
  let runStatus: 'running' | 'success' = 'running'

  vi.stubGlobal('fetch', vi.fn((url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path === '/api/anti/status') return Promise.resolve(reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' }))
    if (path === '/api/anti/profiles') return Promise.resolve(reply({ active: 'p-1', profiles: [{ id: 'p-1', name: '主力', has_credentials: true, auth_state: 'authenticated' }] }))
    if (path === '/api/anti/sessions') return Promise.resolve(reply([session]))
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return Promise.resolve(reply([{ ...activeRun, status: runStatus, answer: runStatus === 'success' ? '长任务已经结束。' : null }]))
    }
    if (path === `/api/anti/sessions/${session.id}/runs/${activeRun.id}`) {
      return Promise.resolve(reply({ ...activeRun, status: runStatus, answer: runStatus === 'success' ? '长任务已经结束。' : null }))
    }
    if (path === `/api/anti/sessions/${session.id}/runs/${activeRun.id}/events`) {
      if (waitActive === 'only_wait') {
        return Promise.resolve(reply([
          {
            seq: 1,
            type: 'step.update',
            step: {
              index: 0,
              kind: 'tool_call',
              tool: 'agy_wait',
              state: 'ACTIVE',
              wait_kind: 'task',
              detail: '后台任务运行中（2 项，已静默 18s）',
            },
          },
        ]))
      }
      if (waitActive === 'after_progress') {
        return Promise.resolve(reply([
          {
            seq: 1,
            type: 'message.delta',
            text: '已派发 2 个后台任务，稍后汇总结果。',
            step: { index: 0, kind: 'agent_response', state: 'DONE' },
          },
          {
            seq: 2,
            type: 'step.update',
            step: { index: 1, kind: 'tool_call', tool: 'invoke_subagent', state: 'DONE' },
          },
          {
            seq: 3,
            type: 'step.update',
            step: {
              index: 2,
              kind: 'tool_call',
              tool: 'agy_wait',
              state: 'ACTIVE',
              wait_kind: 'task',
              detail: '后台任务运行中（2 项，已静默 18s）',
            },
          },
        ]))
      }
      return Promise.resolve(reply([
        {
          seq: 4,
          type: 'step.update',
          step: { index: 2, kind: 'tool_call', tool: 'agy_wait', state: 'DONE', detail: '继续执行' },
        },
        {
          seq: 5,
          type: 'message.delta',
          text: '长任务已经结束。',
          step: { index: 3, kind: 'agent_response', state: 'ACTIVE' },
        },
      ]))
    }
    if (path === `/api/anti/sessions/${session.id}/queue`) return Promise.resolve(reply({ items: [], pause_reason: null }))
    if (path === '/api/anti/models') return Promise.resolve(reply({ items: [{ id: 'claude-sonnet-4', name: 'Claude Sonnet 4', family: 'claude' }] }))
    if (path === '/api/anti/models/config') return Promise.resolve(reply({ orchestrator_presets: [], hidden_models: [] }))
    if (path.startsWith('/api/file-transfer')) return Promise.resolve(reply([]))
    return Promise.resolve(reply({}))
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const banner = host.querySelector<HTMLElement>('[data-anti-live-wait-banner="task"]')
      const details = host.querySelector<HTMLElement>('[data-anti-turn="0"] details')
      expect(banner).not.toBeNull()
      expect(details).not.toBeNull()
      expect(banner?.textContent).toContain('后台任务等待')
      expect(banner?.textContent).toContain('后台任务运行中（2 项，已静默 18s）')
      // Banner must live inside formal assistant message box, strictly OUTSIDE <details>.
      expect(banner?.closest('details')).toBeNull()
      expect(banner?.closest('[data-chat-box]')).not.toBeNull()
      // With zero visible steps or progress outputs, banner precedes the empty process fold box.
      expect(Boolean(banner!.compareDocumentPosition(details!) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
    })

    // Once visible steps & progress outputs exist, wait banner moves below 过程输出 at the bubble tail.
    waitActive = 'after_progress'
    await act(async () => {
      await cache.invalidateQueries({ queryKey: ['anti-run-events', `${session.id}/${activeRun.id}`] })
    })
    await vi.waitFor(async () => {
      await flush()
      const banner = host.querySelector<HTMLElement>('[data-anti-live-wait-banner="task"]')
      const details = host.querySelector<HTMLElement>('[data-anti-turn="0"] details')
      const progressBox = host.querySelector<HTMLElement>('[data-anti-progress-outputs]')
      expect(banner).not.toBeNull()
      expect(details).not.toBeNull()
      expect(progressBox).not.toBeNull()
      expect(Boolean(details!.compareDocumentPosition(progressBox!) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
      expect(Boolean(progressBox!.compareDocumentPosition(banner!) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
    })

    // Once waiting clears, invalidate queries to simulate completion -> banner vanishes cleanly.
    waitActive = 'done'
    runStatus = 'success'
    await act(async () => {
      await cache.invalidateQueries({ queryKey: ['anti-runs', session.id] })
      await cache.invalidateQueries({ queryKey: ['anti-live', session.id, activeRun.id] })
      await cache.invalidateQueries({ queryKey: ['anti-run-events', `${session.id}/${activeRun.id}`] })
    })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-live-wait-banner]')).toBeNull()
      expect(host.textContent).toContain('长任务已经结束。')
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('keeps model, effort, and execution policy isolated per Agy session and inherits active preferences on create', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const sessionsState = [
    {
      id: 's-iso-1',
      title: '规划会话',
      project: 'demo',
      workspace: 'D:/demo',
      updated_at: '2026-11-30T08:00:00Z',
      model: 'claude-sonnet-5-5-medium',
      effort: 'medium',
      mode: 'plan',
      permission_mode: 'approval-required',
      engine: 'anti',
    },
    {
      id: 's-iso-2',
      title: '开发会话',
      project: 'demo',
      workspace: 'D:/demo',
      updated_at: '2026-11-30T07:00:00Z',
      model: 'gemini-4-hydrogen-high',
      effort: 'high',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      engine: 'anti',
    },
  ]
  const called: Array<{ method: string; path: string; body?: unknown }> = []
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const body = init?.body ? JSON.parse(String(init.body)) as Record<string, unknown> : undefined
    called.push({ method, path, body })
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })

    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') {
      return reply({
        items: [
          { id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', efforts: ['low', 'medium', 'high'], default_effort: 'high' },
          { id: 'gemini-4-hydrogen-low', display_name: 'Gemini 4 Hydrogen (Low)', efforts: ['low', 'medium', 'high'], default_effort: 'high' },
          { id: 'claude-sonnet-5-5-medium', display_name: 'Claude Sonnet 5.5 (Medium)', efforts: ['medium', 'high'], default_effort: 'high' },
          { id: 'claude-sonnet-5-5-high', display_name: 'Claude Sonnet 5.5 (High)', efforts: ['medium', 'high'], default_effort: 'high' },
        ],
      })
    }
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions' && method === 'GET') return reply(sessionsState)
    if (path === '/api/anti/sessions' && method === 'POST') {
      const created = {
        id: 's-iso-3',
        title: '',
        project: String(body?.project ?? 'demo'),
        workspace: 'D:/demo',
        updated_at: '2026-11-30T08:10:00Z',
        model: String(body?.model ?? 'gemini-4-hydrogen-high'),
        effort: String(body?.effort ?? 'high'),
        mode: String(body?.mode ?? 'accept-edits'),
        permission_mode: String(body?.permission_mode ?? 'auto-accept-edits'),
        engine: 'anti',
      }
      sessionsState.unshift(created)
      return reply(created, 201)
    }
    const prefMatch = path.match(/^\/api\/anti\/sessions\/([^/]+)\/preferences$/)
    if (prefMatch && method === 'PATCH') {
      const target = sessionsState.find(s => s.id === prefMatch[1])
      if (target && body) Object.assign(target, body)
      return reply(target ?? {})
    }
    if (path.endsWith('/runs')) return reply([])
    if (path.endsWith('/queue')) return reply({ items: [], pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="模型"]')?.textContent).toContain('Claude Sonnet 5.5')
      expect(host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')?.getAttribute('data-anti-policy')).toBe('plan')
    })

    expect(host.querySelector('button[aria-label="模型"]')?.querySelector('[data-anti-effort-badge]')?.textContent).toBe('Med')

    // Switch to session 2 -> reflects s-iso-2's Gemini + High + Edit · Auto
    const s2Btn = host.querySelector<HTMLButtonElement>('[data-session-id="s-iso-2"] button')!
    await act(async () => { s2Btn.click() })
    await vi.waitFor(async () => {
      await flush()
      const modelBtn = host.querySelector('button[aria-label="模型"]')
      const policyBtn = host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')
      expect(modelBtn?.textContent).toContain('Gemini 4 Hydrogen')
      expect(modelBtn?.querySelector('[data-anti-effort-badge]')?.textContent).toBe('High')
      expect(policyBtn?.getAttribute('data-anti-policy')).toBe('accept-edits:auto-accept-edits')
    })

    // Change session 2 to Claude Sonnet 5.5 + Turbo
    const modelBtn2 = host.querySelector<HTMLButtonElement>('button[aria-label="模型"]')!
    await act(async () => { modelBtn2.click() })
    const claudeOpt = [...document.body.querySelectorAll<HTMLElement>('[role="option"]')].find(
      el => el.textContent?.includes('Claude Sonnet 5.5'),
    )!
    await act(async () => { claudeOpt.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(called.some(c => c.method === 'PATCH' && c.path === '/api/anti/sessions/s-iso-2/preferences')).toBe(true)
    })

    const policyBtn2 = host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')!
    await act(async () => { policyBtn2.click() })
    const turboOpt = [...document.body.querySelectorAll<HTMLElement>('[role="option"]')].find(
      el => el.textContent?.includes('Turbo'),
    )!
    await act(async () => { turboOpt.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')?.getAttribute('data-anti-policy')).toBe('accept-edits:full-access')
      expect(called.some(c =>
        c.method === 'PATCH'
        && c.path === '/api/anti/sessions/s-iso-2/preferences'
        && (c.body as { permission_mode?: string })?.permission_mode === 'full-access',
      )).toBe(true)
    })

    // Switch back to s-iso-1 -> s-iso-1 remains Claude Med + Plan (unaffected by s-iso-2 edits)
    const s1Btn = host.querySelector<HTMLButtonElement>('[data-session-id="s-iso-1"] button')!
    await act(async () => { s1Btn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="模型"]')?.textContent).toContain('Claude Sonnet 5.5')
      expect(host.querySelector('button[aria-label="模型"]')?.querySelector('[data-anti-effort-badge]')?.textContent).toBe('Med')
      expect(host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')?.getAttribute('data-anti-policy')).toBe('plan')
    })

    // Create a new session while s-iso-1 is active -> inherits s-iso-1's model, effort, and Plan policy
    const newBtn = host.querySelector<HTMLButtonElement>('button[aria-label="新建会话"], button[title="新建会话"]')
      ?? [...host.querySelectorAll<HTMLButtonElement>('button')].find(b => b.textContent?.includes('新建会话'))!
    await act(async () => { newBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(document.body.querySelector('#anti-create-session-title')).not.toBeNull()
    })
    const submitCreate = [...document.body.querySelectorAll<HTMLButtonElement>('button[type="submit"]')].find(
      b => b.textContent?.includes('创建会话'),
    )!
    await act(async () => { submitCreate.click() })
    await vi.waitFor(async () => {
      await flush()
      const createCall = called.find(c => c.method === 'POST' && c.path === '/api/anti/sessions')
      expect(createCall).toBeDefined()
      expect(createCall?.body).toMatchObject({
        project: 'demo',
        model: 'claude-sonnet-5-5-medium',
        effort: 'medium',
        mode: 'plan',
        permission_mode: 'approval-required',
      })
      expect(host.querySelector('[data-session-id="s-iso-3"] [aria-current="page"]')).not.toBeNull()
      expect(host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')?.getAttribute('data-anti-policy')).toBe('plan')
    })

    // Mutating newly created s-iso-3 policy does not change s-iso-1 (and popover shows Plan exit notice)
    const policyBtn3 = host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')!
    await act(async () => { policyBtn3.click() })
    expect(document.body.querySelector('[data-anti-plan-notice]')).not.toBeNull()
    const fullAccessOpt = [...document.body.querySelectorAll<HTMLElement>('[role="option"]')].find(
      el => el.textContent?.includes('Turbo'),
    )!
    await act(async () => { fullAccessOpt.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')?.getAttribute('data-anti-policy')).toBe('accept-edits:full-access')
    })
    await act(async () => {
      host.querySelector<HTMLButtonElement>('[data-session-id="s-iso-1"] button')!.click()
    })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')?.getAttribute('data-anti-policy')).toBe('plan')
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('renders call and TTFT usage stats on cancelled Agy runs', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = {
    id: 's-cancelled-usage',
    title: '中断统计验证',
    project: 'demo',
    workspace: 'D:/demo',
    updated_at: '2026-11-30T10:00:00Z',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto',
    engine: 'anti',
  }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return reply([{
        id: 'r-cancelled-1',
        operation: 'op-cancelled-1',
        prompt: 'Stop mid-way',
        status: 'cancelled',
        answer: null,
        error: '已强制终止任务',
        model: 'gemini-4-hydrogen-high',
        mode: 'accept-edits',
        permission_mode: 'auto',
        usage: {
          input_tokens: 24_000,
          output_tokens: 600,
          cache_read_tokens: 18_000,
          model_calls: 2,
          avg_ttft_ms: 920,
          ttft_samples: 2,
          estimated_cost_usd: 0.0015,
        },
      }])
    }
    if (path.endsWith('/events')) return reply([])
    if (path.endsWith('/queue')) return reply({ items: [], pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const usageEl = host.querySelector<HTMLElement>('[data-anti-run-usage]')
      expect(usageEl).not.toBeNull()
      expect(usageEl?.textContent).toBe('24k in · 600 out · 缓存 75% · 2 次调用 · 首字均值 920ms · ~$0.0015')
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('suppresses wait banners for fresh starts and short commands, surfaces queued immediately, and promotes slow starts at 20s', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (data: unknown, status = 200) => ({
    ok: status < 400,
    status,
    json: async () => JSON.parse(JSON.stringify(data)),
  })
  const session = { id: 's-wait-tier', title: '分级等待会话', project: 'demo', workspace: 'D:/demo', has_conversation: false }
  let activeRun: Record<string, unknown> = {
    id: 'run-tier-1',
    prompt: '执行短命令',
    status: 'running',
    started_at: new Date().toISOString(),
    model: 'claude-sonnet-4',
    mode: 'accept-edits',
    permission_mode: 'auto',
  }
  let runEvents: AntiEvent[] = [
    {
      seq: 1,
      type: 'step.update',
      step: { index: 0, kind: 'tool_call', tool: 'run_command', state: 'ACTIVE', command: 'git status' },
    },
  ]

  vi.stubGlobal('fetch', vi.fn((url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path === '/api/anti/status') return Promise.resolve(reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' }))
    if (path === '/api/anti/profiles') return Promise.resolve(reply({ active: 'p-1', profiles: [{ id: 'p-1', name: '主力', has_credentials: true, auth_state: 'authenticated' }] }))
    if (path === '/api/anti/sessions') return Promise.resolve(reply([session]))
    if (path === `/api/anti/sessions/${session.id}/runs`) return Promise.resolve(reply([activeRun]))
    if (path === `/api/anti/sessions/${session.id}/runs/${activeRun.id}`) return Promise.resolve(reply(activeRun))
    if (path === `/api/anti/sessions/${session.id}/runs/${activeRun.id}/events`) return Promise.resolve(reply(runEvents))
    if (path === `/api/anti/sessions/${session.id}/queue`) return Promise.resolve(reply({ items: [], pause_reason: null }))
    if (path === '/api/anti/models') return Promise.resolve(reply({ items: [{ id: 'claude-sonnet-4', name: 'Claude Sonnet 4', family: 'claude' }] }))
    if (path === '/api/anti/models/config') return Promise.resolve(reply({ orchestrator_presets: [], hidden_models: [] }))
    if (path.startsWith('/api/file-transfer')) return Promise.resolve(reply([]))
    return Promise.resolve(reply({}))
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))

    // 1. Fresh running run with active short command -> summary visible, foreground banner suppressed.
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-turn="0"] summary')?.textContent).toContain('运行命令')
    })
    expect(host.querySelector('[data-anti-live-wait-banner]')).toBeNull()

    // 2. Queued run -> foreground banner renders immediately.
    activeRun = { ...activeRun, status: 'queued' }
    runEvents = []
    await act(async () => {
      await cache.invalidateQueries({ queryKey: ['anti-runs', session.id] })
      await cache.invalidateQueries({ queryKey: ['anti-live', session.id, activeRun.id] })
      await cache.invalidateQueries({ queryKey: ['anti-run-events', `${session.id}/${activeRun.id}`] })
    })
    await vi.waitFor(async () => {
      await flush()
      const banner = host.querySelector('[data-anti-live-wait-banner="queued"]')
      const details = host.querySelector('[data-anti-turn="0"] details')
      expect(banner?.textContent).toContain('排队等待执行')
      expect(details).not.toBeNull()
      expect(Boolean(banner!.compareDocumentPosition(details!) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
    })

    // 3. Fresh submitting run (<20s) -> foreground banner suppressed.
    activeRun = { ...activeRun, status: 'submitting', started_at: new Date().toISOString() }
    await act(async () => {
      await cache.invalidateQueries({ queryKey: ['anti-runs', session.id] })
      await cache.invalidateQueries({ queryKey: ['anti-live', session.id, activeRun.id] })
    })
    await flush()
    expect(host.querySelector('[data-anti-live-wait-banner]')).toBeNull()

    // 4. Submitting elapsed >= 20s (e.g. reload) -> promotes to slow-start banner immediately.
    activeRun = { ...activeRun, status: 'submitting', started_at: new Date(Date.now() - 25_000).toISOString() }
    await act(async () => {
      await cache.invalidateQueries({ queryKey: ['anti-runs', session.id] })
      await cache.invalidateQueries({ queryKey: ['anti-live', session.id, activeRun.id] })
    })
    await vi.waitFor(async () => {
      await flush()
      const banner = host.querySelector('[data-anti-live-wait-banner="queued"]')
      expect(banner?.textContent).toContain('任务启动偏慢')
    })

    // 5. Running with zero events and elapsed >= 20s -> promotes to response slow-start banner.
    activeRun = { ...activeRun, status: 'running', started_at: new Date(Date.now() - 25_000).toISOString() }
    await act(async () => {
      await cache.invalidateQueries({ queryKey: ['anti-runs', session.id] })
      await cache.invalidateQueries({ queryKey: ['anti-live', session.id, activeRun.id] })
    })
    await vi.waitFor(async () => {
      await flush()
      const banner = host.querySelector('[data-anti-live-wait-banner="queued"]')
      expect(banner?.textContent).toContain('响应启动偏慢')
    })

    // 6. As soon as first model step/text arrives -> slow-start banner clears immediately.
    runEvents = [{ seq: 1, type: 'message.delta', text: '首字到达', step: { index: 0, kind: 'agent_response', state: 'ACTIVE' } }]
    await act(async () => {
      await cache.invalidateQueries({ queryKey: ['anti-run-events', `${session.id}/${activeRun.id}`] })
    })
    await vi.waitFor(async () => {
      await flush()
      expect(host.textContent).toContain('首字到达')
      expect(host.querySelector('[data-anti-live-wait-banner]')).toBeNull()
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('renders 进行中 N, bypasses 30s staleTime on reopen, and polls local stats/quota every 30s while active without touching account-usage', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-11-30T04:00:00Z'))

  let statsCalls = 0
  let quotaCalls = 0
  let accountUsageCalls = 0
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path === '/api/anti/account-usage') {
      accountUsageCalls += 1
      return {
        ok: true,
        status: 200,
        json: async () => ({
          state: 'authenticated',
          rows: [{ model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 90, resets_at: '2026-12-01T00:00:00Z' }],
        }),
      }
    }
    if (path === '/api/anti/quota') {
      quotaCalls += 1
      return { ok: true, status: 200, json: async () => [] }
    }
    if (path === '/api/anti/stats?today=true') {
      statsCalls += 1
      return {
        ok: true,
        status: 200,
        json: async () => ({
          window_hours: 0,
          total_runs: 1,
          success_runs: 0,
          active_runs: 1,
          failed_runs: 0,
          rate_limited_runs: 0,
          total_tokens: statsCalls * 10_000,
          model_calls: statsCalls * 2,
          tokens_per_sec: 0,
          cache_hit_ratio: 0.5,
          estimated_cost_usd: statsCalls * 0.05,
          by_model: [],
        }),
      }
    }
    throw new Error(`Unexpected request: ${path}`)
  }))

  // Mimic production QueryClient with 30_000ms default staleTime from main.tsx.
  const cache = new QueryClient({
    defaultOptions: { queries: { staleTime: 30_000, retry: false, gcTime: Infinity } },
  })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)

  try {
    await act(async () => root.render(
      <QueryClientProvider client={cache}>
        <AntiAccountUsageButton running hasActiveRun onChecked={() => {}} />
      </QueryClientProvider>,
    ))

    // Hover to open popover -> immediate fetch.
    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[aria-label="检测反重力额度"]')!
        .dispatchEvent(new MouseEvent('mouseover', { bubbles: true }))
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(statsCalls).toBe(1)
    expect(quotaCalls).toBe(1)
    expect(accountUsageCalls).toBe(0)
    expect(document.body.textContent).toContain('今日对话 1 (成功 0 · 进行中 1) · 调用 2')

    // After 30s while open + active -> polls local stats & quota, still 0 account-usage probes.
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    await act(async () => { await vi.advanceTimersByTimeAsync(50) })
    expect(statsCalls).toBe(2)
    expect(quotaCalls).toBe(2)
    expect(accountUsageCalls).toBe(0)
    expect(document.body.textContent).toContain('20k tok')

    // Leave button and close after 150ms, then reopen within 5s (<30s global staleTime) -> still refetches due to staleTime: 0.
    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[aria-label="检测反重力额度"]')!
        .dispatchEvent(new MouseEvent('mouseout', { bubbles: true }))
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(200) })
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
    await act(async () => {
      host.querySelector<HTMLButtonElement>('button[aria-label="检测反重力额度"]')!
        .dispatchEvent(new MouseEvent('mouseover', { bubbles: true }))
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(statsCalls).toBe(3)
    expect(quotaCalls).toBe(3)
    expect(accountUsageCalls).toBe(0)
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  }
})


it('renders session-level concurrent subagent approvals without an active run and supports persistent allowlist', async () => {
  const session = {
    id: 's-bg-perm',
    project: 'demo',
    title: '后台子代理审批',
    workspace: 'D:/demo',
    updated_at: '2026-12-01T08:00:00Z',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    acp_connected: true,
    background_watching: true,
    subagent_state: 'working',
    pending_approvals: [
      {
        id: '11111111111111111111111111111111',
        title: 'cargo test',
        details: 'cargo test',
        prompt_type: 'approval',
        tool_kind: 'execute',
        allow_always: true,
        source_subagent_id: '535ad909-1f69-46ab-8c96-0eaf54280a0d',
        source_subagent_label: 'PermTester',
        persistable_rule: 'command(cargo test)',
      },
      {
        id: '22222222222222222222222222222222',
        title: 'git status',
        details: 'git status',
        prompt_type: 'approval',
        tool_kind: 'execute',
        allow_always: true,
        source_subagent_label: 'Reviewer',
        persistable_rule: 'command(git status)',
      },
    ],
    engine: 'anti',
  }
  const calls: Array<{ method: string; path: string; body?: unknown }> = []
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const body = init?.body ? JSON.parse(String(init.body)) : undefined
    calls.push({ method, path, body })
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', efforts: ['high'], default_effort: 'high' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-bg-perm/runs') return reply([])
    if (path === '/api/anti/sessions/s-bg-perm/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (path === '/api/anti/sessions/s-bg-perm/approvals/11111111111111111111111111111111' && method === 'POST') {
      session.pending_approvals = session.pending_approvals.slice(1)
      return reply(session.pending_approvals)
    }
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const dock = host.querySelector('[data-anti-approval-dock]')
      expect(dock).not.toBeNull()
      expect(dock?.textContent).toContain('待审批 1/2')
      expect(dock?.textContent).toContain('子代理: PermTester')
      expect(dock?.textContent).toContain('永久写入白名单')
    })

    const persistBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-approval-dock] button')]
      .find(b => b.textContent === '永久写入白名单')!
    await act(async () => { persistBtn.click() })
    await flush()

    expect(calls.some(c =>
      c.method === 'POST'
      && c.path === '/api/anti/sessions/s-bg-perm/approvals/11111111111111111111111111111111'
      && (c.body as { decision?: string; persist?: boolean })?.decision === 'allow_always'
      && (c.body as { persist?: boolean })?.persist === true
    )).toBe(true)
  } finally {
    await act(async () => root.unmount())
    host.remove()
    cache.clear()
  }
})

it('renders all-phase subagent strip with blocked guidance, queue subagent badge, and stop confirmation guard', async () => {
  const session = {
    id: 's-sub-ui',
    project: 'demo',
    title: '子代理状态条测试',
    workspace: 'D:/demo',
    updated_at: '2026-12-01T08:00:00Z',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    acp_connected: true,
    background_watching: false,
    subagent_state: 'blocked',
    subagent_count: 2,
    active_subagents: [
      {
        conversation_id: 'aaaa1111-1111-1111-1111-111111111111',
        role: 'DeepTester',
        type_name: 'self',
        state: 'blocked',
        blocked_reason: '等待命令审批',
      },
      {
        conversation_id: 'bbbb2222-2222-2222-2222-222222222222',
        role: 'Indexer',
        type_name: 'research',
        state: 'working',
        blocked_reason: null,
      },
    ],
    engine: 'anti',
  }
  const activeRun = {
    id: 'run-sub-1',
    session_id: 's-sub-ui',
    operation: 'op-sub',
    prompt: '并行测试并索引',
    status: 'running',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    started_at: '2026-12-01T08:00:00Z',
  }
  const calls: Array<{ method: string; path: string }> = []
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    calls.push({ method, path })
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', efforts: ['high'], default_effort: 'high' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-sub-ui/runs') return reply([activeRun])
    if (path === '/api/anti/sessions/s-sub-ui/runs/run-sub-1') return reply(activeRun)
    if (path.startsWith('/api/anti/sessions/s-sub-ui/runs/run-sub-1/events')) {
      return reply([
        {
          seq: 1,
          type: 'step',
          step: {
            index: 0,
            kind: 'tool_call',
            tool: 'agy_wait',
            wait_kind: 'subagent_blocked',
            state: 'ACTIVE',
            detail: '子智能体（DeepTester）疑似等待审批或输入（已静默 1分20秒），请检查或中止重试',
          },
        },
      ])
    }
    if (path === '/api/anti/sessions/s-sub-ui/runs/run-sub-1/cancel' && method === 'POST') {
      activeRun.status = 'cancelled'
      return reply(activeRun)
    }
    if (path === '/api/anti/sessions/s-sub-ui/queue') {
      return reply({
        items: [{ id: 'q1', prompt: '下一步汇报', references: [], attachments: [], mode: 'accept-edits', permission_mode: 'auto-accept-edits' }],
        paused: true,
        pause_reason: '正在等待后台子代理汇总结果，已暂缓自动发送排队消息',
      })
    }
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const header = host.querySelector('[data-anti-turn="0"] [data-chat-box-chrome]')
      expect(header).not.toBeNull()
      const strip = header?.querySelector('[data-anti-subagent-strip="blocked"]')
      expect(strip).not.toBeNull()
      expect(host.querySelector('[data-anti-dock-tray] [data-anti-subagent-strip]')).toBeNull()
      expect(host.querySelector('[data-anti-dock-chip="subagents"]')).toBeNull()
      const pill = strip?.querySelector<HTMLButtonElement>('[data-anti-subagent-pill]')
      expect(pill).not.toBeNull()
      expect(pill?.textContent).toContain('子代理 2')
      expect(pill?.textContent).toContain('阻塞')
      expect(pill?.querySelector('[data-anti-subagent-silent-badge]')?.textContent).toContain('已静默 1分20秒')
      // Subagent blocked heartbeat must NOT render a duplicate full-width banner in the reply body
      expect(host.querySelector('[data-anti-live-wait-banner]')).toBeNull()
      expect(host.querySelector('[data-anti-subagent-popover]')).toBeNull()
      const badge = host.querySelector('[data-anti-queue-subagent-badge="blocked"]')
      expect(badge).not.toBeNull()
      expect(badge?.textContent).toContain('子代理阻塞 · 2')
    })

    // Click subagent capsule in bubble header -> opens bounded dropdown popover with live notice + subagent list
    const pill = host.querySelector<HTMLButtonElement>('[data-anti-turn="0"] [data-chat-box-chrome] [data-anti-subagent-pill]')!
    await act(async () => { pill.click() })
    await flush()
    const popover = host.querySelector('[data-anti-subagent-popover]')
    expect(popover).not.toBeNull()
    expect(popover?.querySelector('[data-anti-subagent-live-notice="subagent_blocked"]')?.textContent).toContain('已静默 1分20秒')
    expect(popover?.textContent).toContain('子代理等待处理 (2)')
    expect(popover?.textContent).toContain('DeepTester')
    expect(popover?.textContent).toContain('等待命令审批')
    expect(popover?.textContent).toContain('Indexer')

    // Click one-click guidance on blocked subagent -> prefills composer and closes popover
    const guideBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-subagent-details] button')]
      .find(b => b.textContent?.includes('引导处理'))!
    await act(async () => { guideBtn.click() })
    await flush()
    const textarea = host.querySelector<HTMLTextAreaElement>('textarea')
    expect(textarea?.value).toContain('DeepTester')
    expect(textarea?.value).toContain('等待命令审批')

    // Click Stop while subagents are active -> opens inline confirmation instead of immediately cancelling
    const stopBtn = host.querySelector<HTMLButtonElement>('button[title*="将同时中止运行中的子代理"]')!
    expect(stopBtn).not.toBeNull()
    await act(async () => { stopBtn.click() })
    await flush()
    expect(host.querySelector('[data-anti-cancel-subagent-confirm]')).not.toBeNull()
    expect(calls.some(c => c.path.endsWith('/cancel'))).toBe(false)

    // Confirm stop -> actually posts /cancel
    const confirmBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-cancel-subagent-confirm] button')]
      .find(b => b.textContent === '确认停止')!
    await act(async () => { confirmBtn.click() })
    await flush()
    expect(calls.some(c => c.method === 'POST' && c.path === '/api/anti/sessions/s-sub-ui/runs/run-sub-1/cancel')).toBe(true)
  } finally {
    await act(async () => root.unmount())
    host.remove()
    cache.clear()
  }
})

it('renders AntiTaskChecklistDock above composer from live steps.update events and toggles collapse', async () => {
  const session = {
    id: 's-steps-ui',
    project: 'demo',
    title: '任务清单面板测试',
    workspace: 'D:/demo',
    updated_at: '2026-12-01T08:00:00Z',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    acp_connected: true,
    task_steps: [],
    task_focus: null,
    engine: 'anti',
  }
  const activeRun = {
    id: 'run-steps-1',
    session_id: 's-steps-ui',
    operation: 'op-steps',
    prompt: '执行三步任务',
    status: 'running',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    started_at: '2026-12-01T08:00:00Z',
  }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', efforts: ['high'], default_effort: 'high' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-steps-ui/runs') return reply([activeRun])
    if (path === '/api/anti/sessions/s-steps-ui/runs/run-steps-1') return reply(activeRun)
    if (path === '/api/anti/sessions/s-steps-ui/runs/run-steps-1/events') {
      return reply([
        {
          seq: 1,
          type: 'steps.update',
          steps: [
            { title: '分析协议格式', status: 'done' },
            { title: '实现清单小面板', status: 'in_progress' },
            { title: '补齐自动化测试', status: 'pending' },
          ],
          focus: '构建底部任务进度条',
        },
      ])
    }
    if (path === '/api/anti/sessions/s-steps-ui/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const box = host.querySelector('[data-anti-turn="0"] .group\\/msg[data-chat-box]')
      const dock = box?.querySelector('[data-anti-task-checklist="in_progress"]')
      const headerPill = box?.querySelector('[data-chat-box-chrome] [data-anti-checklist-toggle="in_progress"]')
      expect(box).not.toBeNull()
      expect(box?.classList.contains('w-full')).toBe(true)
      expect(headerPill).not.toBeNull()
      expect(headerPill?.getAttribute('aria-expanded')).toBe('true')
      expect(headerPill?.textContent).toContain('任务进度')
      expect(headerPill?.querySelector('[data-anti-checklist-counter]')?.textContent).toBe('1/3')
      expect(dock).not.toBeNull()
      expect(dock?.classList.contains('w-fit')).toBe(true)
      expect(dock?.classList.contains('w-full')).toBe(false)
      expect(dock?.classList.contains('mx-auto')).toBe(false)
      expect(dock?.querySelector('[data-anti-checklist-counter]')?.textContent).toBe('1/3')
      expect(dock?.querySelectorAll('[data-anti-checklist-seg]').length).toBe(3)
      expect(dock?.querySelector('[data-anti-checklist-seg="in_progress"]')?.getAttribute('style')).toContain('repeating-linear-gradient')
      expect(dock?.textContent).toContain('任务进度')
      expect(dock?.textContent).not.toContain('进行中')
      expect(dock?.textContent).toContain('实现清单小面板')
      expect(dock?.textContent).toContain('构建底部任务进度条')
      expect(dock?.querySelectorAll('[data-anti-checklist-item]').length).toBe(3)
      expect(host.querySelector('[data-anti-dock-tray]')).toBeNull()
    })

    // Collapse folds the standalone checklist card cleanly into the top header pill
    const toggleBtn = host.querySelector<HTMLButtonElement>('button[aria-label="收起任务进度清单"]')!
    await act(async () => { toggleBtn.click() })
    await flush()
    expect(host.querySelector('[data-anti-checklist-body]')).toBeNull()
    expect(host.querySelector('[data-anti-turn="0"] [data-chat-box] [data-anti-task-checklist]')).toBeNull()
    const collapsedPill = host.querySelector<HTMLButtonElement>('[data-anti-turn="0"] [data-chat-box-chrome] [data-anti-checklist-toggle="in_progress"]')!
    expect(collapsedPill.getAttribute('aria-expanded')).toBe('false')
    expect(collapsedPill.textContent).toContain('1/3')
  } finally {
    await act(async () => root.unmount())
    host.remove()
    cache.clear()
  }
})

it('renders completed AntiTaskChecklistDock folded in top header pill and expands downward cleanly with no strikethrough', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
  const session = {
    id: 's-steps-done',
    project: 'demo',
    title: '完成清单卡片',
    workspace: 'D:/demo',
    updated_at: '2026-12-03T08:00:00Z',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    acp_connected: true,
    task_steps: [
      { title: '分析协议格式', status: 'done' },
      { title: '重绘分格血条', status: 'done' },
      { title: '跑通前端单测', status: 'done' },
    ],
    task_focus: null,
    engine: 'anti',
  }
  const doneRun = {
    id: 'run-steps-done',
    session_id: session.id,
    operation: 'op-steps-done',
    prompt: '执行任务',
    status: 'success',
    answer: '已完成全部任务。',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    started_at: '2026-12-03T08:00:00Z',
    finished_at: '2026-12-03T08:00:10Z',
  }
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs/window`) {
      return reply({ total: 1, start: 0, end: 1, has_more_before: false, has_more_after: false, runs: [doneRun], outline: [] })
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) return reply([doneRun])
    if (path.endsWith('/events')) {
      return reply([{ seq: 1, type: 'steps.update', steps: session.task_steps, focus: null }])
    }
    if (path === `/api/anti/sessions/${session.id}/queue`) return reply({ items: [], paused: false, pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(r => setTimeout(r, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const headerPill = host.querySelector<HTMLButtonElement>('[data-chat-box-chrome] [data-anti-checklist-toggle="done"]')
      expect(headerPill).not.toBeNull()
      expect(headerPill?.getAttribute('aria-expanded')).toBe('false')
      expect(headerPill?.classList.contains('bg-status-success-soft')).toBe(true)
      expect(headerPill?.classList.contains('border-status-success-line')).toBe(true)
      expect(headerPill?.classList.contains('text-status-success')).toBe(true)
      expect(headerPill?.textContent).toContain('任务已完成')
      expect(headerPill?.querySelector('[data-anti-checklist-counter]')?.textContent).toBe('3/3')
      // Collapsed checklist sits only inside header pill, never an isolated standalone row
      expect(host.querySelector('[data-anti-task-checklist]')).toBeNull()
      expect(host.querySelector('[data-final-conclusion-divider]')).toBeNull()
    })

    // Expand completed checklist from header pill and verify full solid segments & no strikethrough
    const expandBtn = host.querySelector<HTMLButtonElement>('[data-chat-box-chrome] [data-anti-checklist-toggle="done"]')!
    await act(async () => { expandBtn.click() })
    await flush()
    const dock = host.querySelector('[data-anti-task-checklist="done"]')
    expect(dock).not.toBeNull()
    expect(dock?.classList.contains('border-status-success-line')).toBe(true)
    expect(dock?.querySelectorAll('[data-anti-checklist-seg="done"]').length).toBe(3)
    expect(dock?.textContent).toContain('任务已完成')
    expect(dock?.textContent).not.toContain('已完成全部')
    const titleEl = [...dock!.querySelectorAll('span')].find(el => el.textContent === '任务已完成')!
    expect(titleEl.classList.contains('text-ink')).toBe(true)
    expect(titleEl.classList.contains('text-status-success')).toBe(false)
    expect(host.querySelector('[data-final-conclusion-divider]')).not.toBeNull()

    const items = host.querySelectorAll('[data-anti-checklist-item="done"]')
    expect(items).toHaveLength(3)
    items.forEach((item) => {
      expect(item.innerHTML).not.toContain('line-through')
      expect(item.textContent).not.toContain('已完成')
    })
  } finally {
    await act(async () => root.unmount())
    host.remove()
    cache.clear()
    vi.unstubAllGlobals()
  }
})

it('renders P0 context window bar with compact trigger, grandchild subagent badges with activity, and artifact preview modal', async () => {
  const session = {
    id: 's-p0-ui',
    project: 'demo',
    title: 'P0 体验测试',
    workspace: 'D:/demo',
    updated_at: '2026-12-01T10:00:00Z',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    acp_connected: true,
    background_watching: true,
    subagent_state: 'working',
    subagent_count: 2,
    active_subagents: [
      {
        conversation_id: 'parent-sub-1',
        role: 'LeadAgent',
        type_name: 'self',
        state: 'working',
        depth: 1,
        parent_conversation_id: null,
        latest_activity: '派发子代理',
      },
      {
        conversation_id: 'grand-sub-2',
        role: 'LeafRunner',
        type_name: 'research',
        state: 'working',
        depth: 2,
        parent_conversation_id: 'parent-sub-1',
        latest_activity: '执行命令',
      },
    ],
    context_used: 410000,
    context_size: 1000000,
    artifacts: [
      { name: 'plan.md', path: 'D:/brain/plan.md', size: 120, updated_at: '2026-12-01T10:00:00Z' },
    ],
    engine: 'anti',
  }
  const calls: Array<{ method: string; path: string }> = []
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    calls.push({ method, path })
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', efforts: ['high'], default_effort: 'high' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-p0-ui/runs') {
      return reply([
        {
          id: 'run-legacy-no-art',
          status: 'success',
          operation: 'op-0',
          prompt: '旧会话轮次',
          answer: '旧回答',
          model: 'gemini-4-hydrogen-high',
          mode: 'accept-edits',
          permission_mode: 'auto-accept-edits',
        },
        {
          id: 'run-with-art',
          status: 'success',
          operation: 'op-1',
          prompt: '出个计划',
          answer: '计划已写入',
          model: 'gemini-4-hydrogen-high',
          mode: 'plan',
          permission_mode: 'approval-required',
          artifacts: [
            { name: 'plan.md', path: 'D:/brain/plan.md', size: 120, updated_at: '2026-12-01T10:00:00Z' },
          ],
        },
      ])
    }
    if (path === '/api/anti/sessions/s-p0-ui/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (path === '/api/anti/sessions/s-p0-ui/artifacts/plan.md') {
      return reply({ name: 'plan.md', path: 'D:/brain/plan.md', content: '# 实施方案\n\n步骤内容', truncated: false })
    }
    if (path === '/api/anti/sessions/s-p0-ui/compact' && method === 'POST') {
      return reply({ id: 'run-compact-1', session_id: 's-p0-ui', operation: 'compact', prompt: '/compact', status: 'running' })
    }
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const ctxRing = host.querySelector<HTMLButtonElement>('[data-anti-context-bar="warning"]')
      expect(ctxRing).not.toBeNull()
      expect(ctxRing?.getAttribute('title')).toBeNull()
      expect(ctxRing?.parentElement?.querySelector('[role="tooltip"]')?.textContent).toContain('上下文 80% · 410K / 512K')
      expect(host.querySelector('[data-anti-turn="0"] [data-anti-subagent-strip]')).toBeNull()
      expect(host.querySelector('[data-anti-turn="1"] [data-chat-box-chrome] [data-anti-grandchild-summary]')?.textContent).toContain('含 1 个孙代理')
      expect(host.querySelector('[data-anti-dock-tray]')).toBeNull()
      expect(host.querySelector('[data-anti-dock-tray] [data-anti-artifact-bar]')).toBeNull()
      expect(host.querySelector('[data-anti-dock-chip="artifacts"]')).toBeNull()
      expect(host.querySelector('[data-anti-turn="0"] [data-anti-artifact-bar]')).toBeNull()
      expect(host.querySelector('[data-anti-turn="1"] [data-chat-box] [data-anti-artifact-pill="plan.md"]')).not.toBeNull()
    })

    // Expand subagent capsule dropdown -> verify grandchild badge + latest activity status
    const subagentPill = host.querySelector<HTMLButtonElement>('[data-anti-turn="1"] [data-chat-box-chrome] [data-anti-subagent-pill]')!
    await act(async () => { subagentPill.click() })
    await flush()
    expect(host.querySelector('[data-anti-subagent-popover]')).not.toBeNull()
    expect(host.querySelector('[data-anti-grandchild-badge]')?.textContent).toContain('孙代理')
    expect(host.querySelector('[data-subagent-depth="2"] [data-anti-subagent-activity]')?.textContent).toContain('执行命令')

    // Click artifact pill -> opens modal preview
    const artBtn = host.querySelector<HTMLButtonElement>('[data-anti-artifact-pill="plan.md"]')!
    await act(async () => { artBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      const modal = document.body.querySelector('[data-anti-artifact-modal]')
      expect(modal).not.toBeNull()
      expect(modal?.textContent).toContain('实施方案')
    })

    // Open context ring popover and click compact button -> posts /compact
    const ctxRingBtn = host.querySelector<HTMLButtonElement>('[data-anti-context-bar="warning"]')!
    await act(async () => { ctxRingBtn.click() })
    await flush()
    const ctxDialog = host.querySelector('[role="dialog"][aria-label="上下文占用详情"]')
    expect(ctxDialog?.textContent).toContain('上下文占用')
    expect(ctxDialog?.textContent).toContain('80%')
    expect(ctxDialog?.textContent).toContain('410K / 512K')
    expect(ctxDialog?.textContent).not.toContain('模型窗口')
    const compactBtn = host.querySelector<HTMLButtonElement>('[data-anti-context-compact-btn]')!
    await act(async () => { compactBtn.click() })
    await flush()
    expect(calls.some(c => c.method === 'POST' && c.path === '/api/anti/sessions/s-p0-ui/compact')).toBe(true)
  } finally {
    await act(async () => root.unmount())
    host.remove()
    cache.clear()
  }
})

it('shows question skip button and routes main composer custom reply through cancel + steer', async () => {
  localStorage.clear()
  const qApprovalId = 'abcdefabcdefabcdefabcdefabcdefab'
  const session = {
    id: 's-p1-q',
    project: 'demo',
    title: 'Question Flow',
    workspace: 'D:/demo',
    updated_at: '2026-12-01T10:00:00Z',
    active_run_id: 'run-q-live',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    engine: 'anti',
  }
  let liveRun: Record<string, unknown> = {
    id: 'run-q-live',
    session_id: 's-p1-q',
    operation: 'op-q',
    prompt: '帮我选型',
    status: 'running',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    approval: {
      id: qApprovalId,
      title: 'Agy 提问',
      details: '需要哪种方案？',
      prompt_type: 'question',
      tool_kind: 'other',
      allow_always: false,
      question: {
        question: '需要哪种方案？',
        options: [
          { id: 'opt_a', label: '方案 A' },
          { id: 'opt_b', label: '方案 B' },
        ],
      },
    },
  }
  const approvalBodies: Array<Record<string, unknown>> = []
  const steerBodies: Array<Record<string, unknown>> = []

  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated', supports_steering: true })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', efforts: ['high'], default_effort: 'high' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-p1-q/runs') return reply([liveRun])
    if (path === '/api/anti/sessions/s-p1-q/runs/run-q-live') return reply(liveRun)
    if (path.endsWith('/events')) return reply([])
    if (path === '/api/anti/sessions/s-p1-q/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (path === '/api/anti/sessions/s-p1-q/runs/run-q-live/approval') {
      const body = JSON.parse(String(init?.body))
      approvalBodies.push(body)
      liveRun = { ...liveRun, approval: null }
      return reply(liveRun)
    }
    if (path === '/api/anti/sessions/s-p1-q/runs/run-q-live/steer') {
      const body = JSON.parse(String(init?.body))
      steerBodies.push(body)
      return reply(liveRun)
    }
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const dock = host.querySelector('[data-anti-approval-dock]')
      expect(dock).not.toBeNull()
      expect(dock?.textContent).toContain('跳过提问')
      expect(host.querySelector('button[aria-label="自定义回复"]')).not.toBeNull()
    })

    const textarea = host.querySelector('textarea')!
    expect(textarea.placeholder).toContain('自定义回答')
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '都不选，改用方案 C')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await flush()

    const customReplyBtn = host.querySelector<HTMLButtonElement>('button[aria-label="自定义回复"]')!
    await act(async () => { customReplyBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(approvalBodies).toEqual([{ approval_id: qApprovalId, decision: 'cancel' }])
      expect(steerBodies).toHaveLength(1)
      expect(steerBodies[0].prompt).toBe('都不选，改用方案 C')
    })
  } finally {
    await act(async () => root.unmount())
    host.remove()
    cache.clear()
  }
})

it('syncs execution mode button when upstream updates session mode', async () => {
  localStorage.clear()
  const session = {
    id: 's-p1-mode',
    project: 'demo',
    title: 'Mode Sync',
    workspace: 'D:/demo',
    updated_at: '2026-12-01T10:00:00Z',
    active_run_id: null,
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits' as 'plan' | 'accept-edits',
    permission_mode: 'full-access' as const,
    engine: 'anti' as const,
  }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', efforts: ['high'], default_effort: 'high' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-p1-mode/runs') return reply([])
    if (path === '/api/anti/sessions/s-p1-mode/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const trigger = host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')
      expect(trigger?.getAttribute('data-anti-policy')).toBe('accept-edits:full-access')
      expect(trigger?.title).toContain('Turbo')
      expect(trigger?.textContent).toContain('Turbo')
    })

    // Simulate upstream anti:runtime SSE updating session.mode -> 'plan'
    await act(async () => {
      cache.setQueryData(['anti-sessions'], [{ ...session, mode: 'plan' }])
    })
    await vi.waitFor(async () => {
      await flush()
      const trigger = host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')
      expect(trigger?.getAttribute('data-anti-policy')).toBe('plan')
      expect(trigger?.title).toContain('Plan')
      expect(trigger?.textContent).toContain('Plan')
    })

    // Simulate upstream switching back to 'accept-edits' -> restores Turbo
    await act(async () => {
      cache.setQueryData(['anti-sessions'], [{ ...session, mode: 'accept-edits' }])
    })
    await vi.waitFor(async () => {
      await flush()
      const trigger = host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')
      expect(trigger?.getAttribute('data-anti-policy')).toBe('accept-edits:full-access')
      expect(trigger?.title).toContain('Turbo')
      expect(trigger?.textContent).toContain('Turbo')
    })
  } finally {
    await act(async () => root.unmount())
    host.remove()
    cache.clear()
  }
})

it('lists and removes persisted workspace permission allowlist rules inside policy popover', async () => {
  localStorage.clear()
  let rules = ['run(git status)', 'run(npm test)']
  const deleteCalls: string[] = []
  const session = {
    id: 's-p1-allowlist',
    project: 'demo',
    title: 'Allowlist UI',
    workspace: 'D:/demo',
    updated_at: '2026-12-01T10:00:00Z',
    active_run_id: null,
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits' as const,
    permission_mode: 'auto-accept-edits' as const,
    engine: 'anti' as const,
  }
  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', efforts: ['high'], default_effort: 'high' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-p1-allowlist/runs') return reply([])
    if (path === '/api/anti/sessions/s-p1-allowlist/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (path === '/api/anti/permissions/allowlist' && method === 'GET') return reply({ rules })
    if (path.startsWith('/api/anti/permissions/allowlist') && method === 'DELETE') {
      expect(new Headers(init?.headers).get('X-GA-Hub-Action')).toBe('approve-agy')
      deleteCalls.push(path)
      const qIdx = path.indexOf('?rule=')
      if (qIdx >= 0) {
        const target = decodeURIComponent(path.slice(qIdx + 6))
        rules = rules.filter(r => r !== target)
      } else {
        rules = []
      }
      return reply({ rules })
    }
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="执行与审批模式"]')).not.toBeNull()
    })

    const policyBtn = host.querySelector<HTMLButtonElement>('button[aria-label="执行与审批模式"]')!
    await act(async () => { policyBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      const sec = host.querySelector('[data-anti-allowlist-section]')
      expect(sec?.textContent).toContain('永久白名单 (2)')
      expect(sec?.textContent).toContain('run(git status)')
      expect(sec?.textContent).toContain('run(npm test)')
    })

    const removeGitBtn = host.querySelector<HTMLButtonElement>('button[aria-label="移除白名单规则 run(git status)"]')!
    await act(async () => { removeGitBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      const sec = host.querySelector('[data-anti-allowlist-section]')
      expect(sec?.textContent).toContain('永久白名单 (1)')
      expect(sec?.textContent).not.toContain('run(git status)')
      expect(sec?.textContent).toContain('run(npm test)')
    })

    const clearBtn = [...host.querySelectorAll<HTMLButtonElement>('[data-anti-allowlist-section] button')]
      .find(b => b.textContent === '清空')!
    await act(async () => { clearBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      const sec = host.querySelector('[data-anti-allowlist-section]')
      expect(sec?.textContent).toContain('暂无规则')
      expect(deleteCalls).toHaveLength(2)
    })
  } finally {
    await act(async () => root.unmount())
    host.remove()
    cache.clear()
  }
})

it('keeps right utility rail spanning the full conversation column beside approval dock and locks outer workspace scroll', async () => {
  localStorage.clear()
  const session = {
    id: 's-rail-layout',
    project: 'demo',
    title: 'Layout Isolation',
    workspace: 'D:/demo',
    updated_at: '2026-12-01T10:00:00Z',
    active_run_id: 'run-rail-1',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits' as const,
    permission_mode: 'approval-required' as const,
    engine: 'anti' as const,
  }
  const activeRun = {
    id: 'run-rail-1',
    session_id: 's-rail-layout',
    operation: 'op-rail-1',
    prompt: '运行验证命令',
    status: 'running',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'approval-required',
    started_at: '2026-12-01T10:00:00Z',
    approval: {
      id: 'apr-rail-1',
      prompt_type: 'approval',
      tool_kind: 'execute',
      title: 'Run shell command',
      details: 'pytest tests -q',
      allow_always: true,
    },
  }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', efforts: ['high'], default_effort: 'high' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-rail-layout/runs') return reply([activeRun])
    if (path === '/api/anti/sessions/s-rail-layout/runs/run-rail-1') return reply(activeRun)
    if (path.startsWith('/api/anti/sessions/s-rail-layout/runs/run-rail-1/events')) return reply([])
    if (path === '/api/anti/sessions/s-rail-layout/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-approval-dock]')).not.toBeNull()
    })

    const transcriptEl = host.querySelector<HTMLElement>('[data-anti-chat-scroll]')!
    const trayEl = host.querySelector<HTMLElement>('[data-anti-dock-tray]')!
    const utilityRail = host.querySelector<HTMLElement>('aside[aria-label="对话功能区"]')!
    const pageSurfaceBody = host.querySelector<HTMLElement>('.ga-page-surface > div')!

    // Utility dock shares the upper conversation column with transcript and dock tray,
    // stopping cleanly at the composer divider so the composer spans edge-to-edge.
    const conversationRoot = transcriptEl.parentElement!
    expect(conversationRoot.className).toContain('overflow-hidden')
    expect(conversationRoot.contains(utilityRail)).toBe(true)
    expect(trayEl.parentElement).toBe(conversationRoot)
    expect(trayEl.className).toContain('sm:mr-[76px]')

    const composerInput = host.querySelector<HTMLElement>('[data-file-composer]')!
    const composerOuterFrame = composerInput.closest('.border-t')!
    expect(conversationRoot.contains(composerOuterFrame)).toBe(false)
    expect(composerOuterFrame.className).not.toContain('sm:pr-[76px]')

    // Outer workspace body stays overflow-hidden so SessionRail cannot be scrolled off-screen.
    expect(pageSurfaceBody.className).toContain('overflow-hidden')
    expect(pageSurfaceBody.className).not.toContain('overflow-y-auto')
  } finally {
    await act(async () => root.unmount())
    host.remove()
    cache.clear()
  }
})

it('immediately clears input and renders optimistic turn/queue items on submit & enqueue, rolling back cleanly on failure', async () => {
  localStorage.clear()
  const session = {
    id: 's-opt-send',
    project: 'demo',
    title: 'Optimistic Send',
    workspace: 'D:/demo',
    updated_at: '2026-12-01T10:00:00Z',
    active_run_id: null,
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits' as const,
    permission_mode: 'auto-accept-edits' as const,
    engine: 'anti' as const,
  }
  let resolveSubmit!: (val: unknown) => void
  let rejectSecondSubmit!: (val: unknown) => void
  let resolveQueue!: (val: unknown) => void
  let submitCount = 0
  let runsList: Array<Record<string, unknown>> = []
  let queueItems: Array<Record<string, unknown>> = []

  vi.stubGlobal('fetch', vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated', supports_steering: true })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)', efforts: ['high'], default_effort: 'high' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-opt-send/runs' && method === 'GET') return reply(runsList)
    if (path === '/api/anti/sessions/s-opt-send/runs' && method === 'POST') {
      submitCount += 1
      const body = JSON.parse(String(init?.body ?? '{}')) as { operation: string; prompt: string }
      if (submitCount === 1) {
        return await new Promise((resolve) => {
          resolveSubmit = () => {
            const created = {
              id: 'r-opt-1',
              session_id: 's-opt-1',
              operation: body.operation,
              prompt: body.prompt,
              status: 'running',
              mode: 'accept-edits',
              permission_mode: 'auto-accept-edits',
              started_at: '2026-12-01T10:00:00Z',
            }
            runsList = [created]
            resolve(reply(created))
          }
        })
      }
      return await new Promise((resolve) => {
        rejectSecondSubmit = () => resolve(reply({ detail: '后端拒绝提交' }, 500))
      })
    }
    if (path === '/api/anti/sessions/s-opt-send/runs/r-opt-1') return reply(runsList[0] ?? {})
    if (path.endsWith('/events')) return reply([])
    if (path === '/api/anti/sessions/s-opt-send/queue' && method === 'GET') {
      return reply({ items: queueItems, paused: false, pause_reason: null })
    }
    if (path === '/api/anti/sessions/s-opt-send/queue' && method === 'POST') {
      const body = JSON.parse(String(init?.body ?? '{}')) as { prompt: string }
      return await new Promise((resolve) => {
        resolveQueue = () => {
          queueItems = [{
            id: 'q-opt-1',
            session_id: 's-opt-send',
            position: 0,
            prompt: body.prompt,
            mode: 'accept-edits',
            permission_mode: 'auto-accept-edits',
            created_at: '2026-12-01T10:01:00Z',
          }]
          resolve(reply({ items: queueItems, paused: false, pause_reason: null }))
        }
      })
    }
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('textarea')).not.toBeNull()
    })

    const textarea = host.querySelector<HTMLTextAreaElement>('textarea')!
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '帮我检查构建脚本')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })

    // 1. Before POST /runs resolves: input box is cleared immediately & optimistic turn renders in transcript
    expect(textarea.value).toBe('')
    expect(textarea.readOnly).toBe(false)
    const pendingTurn = host.querySelector('[data-anti-pending-turn="true"]')
    expect(pendingTurn).not.toBeNull()
    expect(pendingTurn?.textContent).toContain('帮我检查构建脚本')
    expect(pendingTurn?.textContent).toContain('发送中…')

    // User can already type a follow-up draft while POST /runs is still in flight; onSuccess must NOT clobber it
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '顺便跑一下测试')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => { resolveSubmit(undefined) })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-pending-turn="true"]')).toBeNull()
      expect(host.querySelector('[data-anti-turn="0"]')?.textContent).toContain('帮我检查构建脚本')
    })
    expect(textarea.value).toBe('顺便跑一下测试')

    // 2. Enqueue while running: immediately clears input & shows optimistic queue item before POST /queue resolves
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    expect(textarea.value).toBe('')
    expect(cache.getQueryData<{ items: { id: string; prompt: string }[] }>(['anti-queue', 's-opt-send'])?.items)
      .toEqual([expect.objectContaining({ id: expect.stringMatching(/^optimistic-/), prompt: '顺便跑一下测试' })])
    // React Query batches observer notifications; keep POST pending until the optimistic row renders.
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-queued-dock]')?.textContent).toContain('顺便跑一下测试')
    })
    await act(async () => { resolveQueue(undefined) })
    await flush()
    expect(host.querySelector('[data-anti-queued-item="q-opt-1"]')).not.toBeNull()

    // 3. Deterministic submit error (500): removes optimistic turn and restores draft into empty composer
    runsList = [{ ...runsList[0], status: 'success', answer: 'ok' }]
    await act(async () => { await cache.invalidateQueries({ queryKey: ['anti-runs', 's-opt-send'] }) })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('button[aria-label="发送"]')).not.toBeNull()
    })
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, '会失败的消息')
      textarea.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      textarea.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    })
    expect(textarea.value).toBe('')
    expect(host.querySelector('[data-anti-pending-turn="true"]')?.textContent).toContain('会失败的消息')
    await act(async () => { rejectSecondSubmit(undefined) })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-pending-turn="true"]')).toBeNull()
      expect(textarea.value).toBe('会失败的消息')
    })
  } finally {
    await act(async () => root.unmount())
    host.remove()
    cache.clear()
  }
})

it('retains control-plane query caches with gcTime Infinity under default QueryClient options', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (data: unknown, status = 200) => ({
    ok: status < 400,
    status,
    json: async () => JSON.parse(JSON.stringify(data)),
  })
  const session = {
    id: 's-gc-keep',
    project: 'demo',
    title: 'Keep Alive Session',
    workspace: 'D:/demo',
    updated_at: '2026-12-02T06:00:00Z',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    active_run_id: null,
  }
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), 'http://localhost')
    const path = url.pathname
    if (path === '/api/projects') return reply([{ name: 'demo', title: 'Demo project', workspace: 'D:/demo' }])
    if (path === '/api/anti/status') return reply({ state: 'ready', auth_state: 'authenticated', agy_available: true, active_count: 0, version: '1.5.15', supports_steering: true })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '默认账号', active: true, ready: true, has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/models/config') return reply({ auto_sync: true, schedule_hours: 24, hide_legacy_models: false, default_model: 'gemini-4-hydrogen-high', default_effort: 'high', orchestrator_presets: [] })
    if (path === `/api/anti/sessions/${session.id}/runs`) return reply([])
    if (path === `/api/anti/sessions/${session.id}/queue`) return reply({ items: [] })
    if (path === `/api/anti/sessions/${session.id}/artifacts`) return reply({ items: [], total: 0 })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  // Intentionally omit defaultOptions.queries.gcTime so per-query gcTime: Infinity is verified.
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
      expect(cache.getQueryState(['anti-sessions'])?.status).toBe('success')
      expect(cache.getQueryState(['anti-daemon-status'])?.status).toBe('success')
      expect(cache.getQueryState(['anti-models', 'default'])?.status).toBe('success')
    })

    expect(cache.getQueryCache().find({ queryKey: ['anti-sessions'] })?.gcTime).toBe(Infinity)
    expect(cache.getQueryCache().find({ queryKey: ['anti-daemon-status'] })?.gcTime).toBe(Infinity)
    expect(cache.getQueryCache().find({ queryKey: ['anti-models', 'default'] })?.gcTime).toBe(Infinity)
    expect(host.querySelector('[data-anti-chat-scroll]')?.className).toContain('[contain:layout_style]')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('virtualizes long Agy sessions with pinned active run and collapses older completed progress_messages by default', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's-virt', title: 'Virtual Agy', project: 'demo', workspace: 'D:/demo', active_run_id: 'run-29' }
  const runs = Array.from({ length: 30 }, (_, idx) => ({
    id: `run-${idx}`,
    operation: `op-${idx}`,
    prompt: `Question ${idx}`,
    status: idx === 29 ? 'running' : 'success',
    progress_messages: idx === 0 ? ['远古阶段过程一', '远古阶段过程二'] : (idx === 28 ? ['最近阶段过程'] : []),
    answer: idx === 29 ? null : `Answer ${idx}`,
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
  }))
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-virt/runs') return reply(runs)
    if (path === '/api/anti/sessions/s-virt/runs/run-29') return reply(runs[29])
    if (path === '/api/anti/sessions/s-virt/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })
  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const list = host.querySelector<HTMLElement>('[data-chat-virtual-list]')
      expect(list).not.toBeNull()
      expect(list?.dataset.virtualized).toBe('true')
      expect(list?.dataset.totalCount).toBe('30')
      expect(Number(list?.dataset.renderedCount)).toBeLessThan(30)
      // Initial landing pins near the bottom (turn 29 mounted; far turn 0 virtualized away).
      expect(host.querySelector('[data-anti-turn="29"]')).not.toBeNull()
      expect(host.querySelector('[data-anti-turn="28"] [data-chat-box-chrome] [data-anti-progress-toggle]')?.getAttribute('aria-expanded')).toBe('false')
    })
    expect(host.querySelector('[data-anti-turn="28"] section[data-anti-progress-outputs]')).toBeNull()
    expect(host.querySelector('[data-anti-turn="28"]')?.className).not.toContain('content-visibility:auto')
    expect(host.querySelector('[data-anti-turn="0"]')).toBeNull()

    // Jump to turn 0 via right-side minimap: turn 0 mounts with collapsed header pills,
    // while active running turn 29 stays pinned in DOM so its SSE stream never disconnects.
    const minimapBtns = host.querySelectorAll<HTMLButtonElement>('[aria-label="多轮会话选择器"] button')
    expect(minimapBtns.length).toBeGreaterThanOrEqual(2)
    await act(async () => { minimapBtns[0].click() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-turn="0"]')).not.toBeNull()
    })
    expect(host.querySelector('[data-anti-turn="29"]')).not.toBeNull()

    // Old completed turn 0 collapses its progress_messages into an Agy Agent header pill until clicked.
    const turn0 = host.querySelector('[data-anti-turn="0"]')!
    expect(turn0.querySelector('section[data-anti-progress-outputs]')).toBeNull()
    const toggleBtn = turn0.querySelector<HTMLButtonElement>('[data-chat-box-chrome] [data-anti-progress-toggle]')!
    expect(toggleBtn).not.toBeNull()
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('false')
    await act(async () => { toggleBtn.click() })
    await flush()
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('true')
    const turn0Progress = turn0.querySelector('section[data-anti-progress-outputs]')!
    expect(turn0Progress).not.toBeNull()
    expect(turn0Progress.textContent).toContain('远古阶段过程一')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('uses /runs/window with full outline placeholders and fetches older windows on minimap jump', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's-win', title: 'Windowed Agy', project: 'demo', workspace: 'D:/demo', status: 'idle', engine: 'anti' }
  const allRuns = Array.from({ length: 12 }, (_, idx) => ({
    id: `run-${idx}`,
    operation: `op-${idx}`,
    prompt: `Window prompt ${idx}`,
    status: 'success',
    answer: `Window answer ${idx}`,
    started_at: '2026-08-05T09:00:00Z',
    finished_at: '2026-08-05T09:00:05Z',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    attachments: [],
    progress_messages: [],
    artifacts: [],
  }))
  const outline = allRuns.map((r, idx) => ({
    index: idx,
    id: r.id,
    prompt_snippet: r.prompt,
    status: r.status,
    started_at: r.started_at,
  }))
  const windowUrls: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (url === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (url === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (url === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (url === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (url === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (url === '/api/anti/sessions') return reply([session])
    if (url.startsWith('/api/anti/sessions/s-win/runs/window')) {
      windowUrls.push(url)
      if (url.includes('start=')) {
        return reply({ total: 12, start: 0, end: 10, has_more_before: false, has_more_after: true, runs: allRuns.slice(0, 10), outline: null })
      }
      return reply({ total: 12, start: 10, end: 12, has_more_before: true, has_more_after: false, runs: allRuns.slice(10), outline })
    }
    if (url === '/api/anti/sessions/s-win/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (url.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })
  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.textContent).toContain('Window answer 11')
    })

    const minimapBtns = host.querySelectorAll<HTMLButtonElement>('[aria-label="多轮会话选择器"] button')
    expect(minimapBtns).toHaveLength(11)
    expect(minimapBtns[0].getAttribute('title') || '').toContain('Window prompt 0')
    expect(minimapBtns[minimapBtns.length - 1].getAttribute('title') || '').toContain('Window prompt 11')

    await act(async () => { minimapBtns[0].click() })
    await vi.waitFor(async () => {
      await flush()
      expect(windowUrls.some(u => u.includes('start=0'))).toBe(true)
      expect(host.textContent).toContain('Window answer 0')
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('aligns context ring denominator with absolute threshold and configures idle-timeout compact model in popover', async () => {
  localStorage.clear()
  const staleIso = new Date(Date.now() - 45 * 60_000).toISOString()
  let acpCfg = {
    saved_path: null,
    saved_exists: true,
    resolved_path: 'C:/bin/agy.exe',
    resolved_source: 'home',
    env_override: false,
    version: '1.5.21',
    supports_steering: true,
    recorded: null,
    auto_compact_override: '400K',
    effective_auto_compact_override: '400K',
    auto_compact_env_override: false,
    compact_idle_minutes: 30,
    compact_cold_minutes: 45,
    compact_idle_model: null as string | null,
    compact_idle_auto: false,
    compact_idle_min_tokens: '256K',
  }
  const session = {
    id: 's-idle-compact',
    project: 'demo',
    title: 'Idle Compact Test',
    workspace: 'D:/demo',
    updated_at: staleIso,
    active_run_id: null,
    completed_run_id: 'r-old',
    last_outcome: 'completed',
    last_error: null,
    has_conversation: true,
    model: 'gemini-4-neon-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    context_used: 200_000,
    context_size: 1_048_576,
    grants: [],
  }
  const runs = [
    {
      id: 'r-old',
      session_id: 's-idle-compact',
      operation: 'op-old',
      prompt: 'old work',
      status: 'success',
      answer: 'done',
      model: 'gemini-4-neon-high',
      effort: 'high',
      started_at: staleIso,
      finished_at: staleIso,
    },
  ]
  const compactBodies: Record<string, unknown>[] = []
  const savedPatches: Record<string, unknown>[] = []
  const reply = (data: unknown, status = 200) => Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    json: async () => JSON.parse(JSON.stringify(data)),
  })
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const rawUrl = typeof input === 'string' ? input : input.toString()
    const path = new URL(rawUrl, 'http://localhost').pathname
    const method = (init?.method ?? 'GET').toUpperCase()
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated', active_count: 0 })
    if (path === '/api/anti/acp/config' && method === 'GET') return reply(acpCfg)
    if (path === '/api/anti/acp/config' && method === 'PUT') {
      const patch = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>
      savedPatches.push(patch)
      acpCfg = {
        ...acpCfg,
        ...(typeof patch.compact_idle_minutes === 'number' ? { compact_idle_minutes: patch.compact_idle_minutes } : {}),
        ...(typeof patch.compact_cold_minutes === 'number' ? { compact_cold_minutes: patch.compact_cold_minutes } : {}),
        ...(typeof patch.compact_idle_model === 'string' ? { compact_idle_model: patch.compact_idle_model || null } : {}),
        ...(typeof patch.compact_idle_auto === 'boolean' ? { compact_idle_auto: patch.compact_idle_auto } : {}),
        ...(typeof patch.compact_idle_min_tokens === 'string' ? { compact_idle_min_tokens: patch.compact_idle_min_tokens } : {}),
      }
      return reply(acpCfg)
    }
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '默认账号', has_credentials: true, auth_state: 'authenticated' }], login_profile: null })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/models') {
      return reply({
        items: [
          { id: 'gemini-4-neon-high', display_name: 'Gemini 4 Neon (High)', efforts: ['low', 'medium', 'high'], default_effort: 'high' },
          { id: 'gemini-4-hydrogen-medium', display_name: 'Gemini 4 Hydrogen (Medium)', efforts: ['low', 'medium', 'high'], default_effort: 'high' },
          { id: 'gemini-3.8-flash-low', display_name: 'Gemini 3.8 Flash (Low)', efforts: ['low', 'medium'], default_effort: 'medium' },
          { id: 'gemini-pro-orchestrator', display_name: 'Orchestrator', is_orchestrator: true },
        ],
      })
    }
    if (path === '/api/anti/models/config') return reply({ hidden_models: [], orchestrator_presets: [] })
    if (path === '/api/anti/commands') return reply({ items: [{ name: 'compact', description: '压缩上下文', hint: null }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-idle-compact/runs/window') {
      return reply({
        total: 1,
        start: 0,
        end: 1,
        has_more_before: false,
        has_more_after: false,
        runs,
        outline: [{ index: 0, id: 'r-old', prompt_snippet: 'old work', status: 'success', started_at: staleIso }],
      })
    }
    if (path === '/api/anti/sessions/s-idle-compact/runs') return reply(runs)
    if (path === '/api/anti/sessions/s-idle-compact/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (path === '/api/anti/sessions/s-idle-compact/compact' && method === 'POST') {
      compactBodies.push(JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>)
      return reply({ id: 'r-compact', session_id: 's-idle-compact', operation: 'compact', prompt: '/compact', status: 'running' })
    }
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const ctxRing = host.querySelector<HTMLButtonElement>('[data-anti-context-bar]')
      expect(ctxRing).not.toBeNull()
      expect(ctxRing?.getAttribute('data-anti-context-cache-state')).toBe('warm')
      expect(ctxRing?.querySelector('[data-anti-context-cache-badge]')).toBeNull()
      // 200,000 / 400,000 = 50% (single custom tooltip, no duplicate native title)
      expect(ctxRing?.getAttribute('title')).toBeNull()
      expect(ctxRing?.parentElement?.querySelector('[role="tooltip"]')?.textContent).toContain('上下文 50% · 200K / 400K')
    })

    // Open compact popover -> compact overview with 2-state cold auto-compact pill
    const ctxRing = host.querySelector<HTMLButtonElement>('[data-anti-context-bar]')!
    await act(async () => { ctxRing.click() })
    await flush()
    const ctxDialog = host.querySelector('[role="dialog"][aria-label="上下文占用详情"]')!
    expect(ctxDialog.textContent).toContain('上下文占用')
    expect(ctxDialog.textContent).toContain('200K / 400K')
    expect(ctxDialog.textContent).not.toContain('模型窗口')
    expect(host.querySelector('[data-anti-compact-idle-hint]')).toBeNull()

    // Toggle cold auto-compact directly via 2-state icon pill (independent of uncached model)
    const coldToggle = host.querySelector<HTMLButtonElement>('[data-anti-cold-auto-compact-toggle]')!
    expect(coldToggle.getAttribute('aria-pressed')).toBe('false')
    expect(coldToggle.title).toContain('冷启动自动压缩')
    await act(async () => { coldToggle.click() })
    await vi.waitFor(() => {
      expect(savedPatches).toContainEqual({ compact_idle_auto: true })
    })
    await flush()
    expect(host.querySelector('[data-anti-cold-auto-compact-toggle]')?.getAttribute('aria-pressed')).toBe('true')

    // Open settings -> outer compact overview is hidden, only settings inputs show
    const settingsBtn = host.querySelector<HTMLButtonElement>('[data-anti-compact-settings-btn]')!
    await act(async () => { settingsBtn.click() })
    await flush()
    expect(host.querySelector('[data-anti-context-compact-btn]')).toBeNull()

    const panel = host.querySelector('[data-anti-compact-settings-panel]')!
    expect(panel).not.toBeNull()
    const select = panel.querySelector<HTMLSelectElement>('select[aria-label="无缓压缩模型"]')!
    const optionValues = Array.from(select.options).map(o => o.value)
    expect(optionValues).toContain('gemini-4-hydrogen')
    expect(optionValues).toContain('gemini-3.8-flash')
    expect(optionValues).not.toContain('gemini-pro-orchestrator')

    const cacheInput = panel.querySelector<HTMLInputElement>('input[aria-label="缓存超时"]')!
    const coldInput = panel.querySelector<HTMLInputElement>('input[aria-label="冷启动超时"]')!
    const windowInput = panel.querySelector<HTMLInputElement>('input[aria-label="冷启动窗口"]')!
    expect(cacheInput.value).toBe('30')
    expect(coldInput.value).toBe('45')
    expect(windowInput.value).toBe('256')

    const setNative = (el: HTMLInputElement | HTMLSelectElement, val: string) => {
      const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype
      const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set
      setter?.call(el, val)
      el.dispatchEvent(new Event('input', { bubbles: true }))
      el.dispatchEvent(new Event('change', { bubbles: true }))
    }

    // Rejects cold window exceeding total compact threshold (400K) and highlights red
    await act(async () => {
      setNative(windowInput, '450')
    })
    expect(windowInput.getAttribute('aria-invalid')).toBe('true')
    expect(windowInput.className).toContain('text-status-danger')
    const patchCountBeforeInvalid = savedPatches.length
    await act(async () => {
      panel.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await flush()
    })
    expect(savedPatches).toHaveLength(patchCountBeforeInvalid)

    await act(async () => {
      setNative(select, 'gemini-4-hydrogen')
      setNative(cacheInput, '20')
      setNative(coldInput, '50')
      setNative(windowInput, '180')
    })
    expect(windowInput.getAttribute('aria-invalid')).toBeNull()
    await act(async () => {
      panel.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
      await flush()
    })
    await vi.waitFor(() => {
      expect(savedPatches).toContainEqual({
        compact_idle_model: 'gemini-4-hydrogen',
        compact_idle_minutes: 20,
        compact_cold_minutes: 50,
        compact_idle_min_tokens: '180K',
      })
    })
    await flush()

    // Outer popover restored with no idle hint line; context button now distinguishes uncached state
    expect(host.querySelector('[data-anti-compact-idle-hint]')).toBeNull()
    expect(ctxRing.getAttribute('data-anti-context-cache-state')).toBe('uncached')
    expect(ctxRing.querySelector('[data-anti-context-cache-badge="uncached"]')).not.toBeNull()
    expect(ctxRing.getAttribute('aria-label')).toContain('已超缓存超时')
    const compactBtn = host.querySelector<HTMLButtonElement>('[data-anti-context-compact-btn]')!
    expect(compactBtn.textContent).toContain('压缩上下文 · Gemini 4 Hydrogen')
    await act(async () => { compactBtn.click() })
    await flush()
    expect(compactBodies).toHaveLength(1)
    expect(compactBodies[0].model).toBe('gemini-4-hydrogen-medium')
    expect(compactBodies[0].effort).toBe('medium')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('distinguishes cold-auto armed state on context button and suppresses it right after a compact run', async () => {
  localStorage.clear()
  const staleIso = new Date(Date.now() - 50 * 60_000).toISOString()
  let runs = [
    {
      id: 'r-old',
      session_id: 's-cold-badge',
      operation: 'op-old',
      prompt: 'old work',
      status: 'success',
      answer: 'done',
      model: 'gemini-4-neon-high',
      effort: 'high',
      started_at: staleIso,
      finished_at: staleIso,
    },
  ]
  const session = {
    id: 's-cold-badge',
    project: 'demo',
    title: 'Cold Badge Test',
    workspace: 'D:/demo',
    updated_at: staleIso,
    active_run_id: null,
    completed_run_id: 'r-old',
    last_outcome: 'completed',
    last_error: null,
    has_conversation: true,
    model: 'gemini-4-neon-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    context_used: 320_000,
    context_size: 400_000,
    grants: [],
  }
  const acpCfg = {
    saved_path: null,
    saved_exists: true,
    resolved_path: 'C:/bin/agy.exe',
    resolved_source: 'home',
    env_override: false,
    version: '1.5.21',
    supports_steering: true,
    recorded: null,
    auto_compact_override: '400K',
    effective_auto_compact_override: '400K',
    auto_compact_env_override: false,
    compact_idle_minutes: 30,
    compact_cold_minutes: 45,
    compact_idle_model: 'gemini-3.8-flash',
    compact_idle_auto: true,
    compact_idle_min_tokens: '256K',
  }
  const reply = (data: unknown, status = 200) => Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    json: async () => JSON.parse(JSON.stringify(data)),
  })
  vi.stubGlobal('fetch', vi.fn((input: RequestInfo | URL) => {
    const rawUrl = typeof input === 'string' ? input : input.toString()
    const path = new URL(rawUrl, 'http://localhost').pathname
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated', active_count: 0 })
    if (path === '/api/anti/acp/config') return reply(acpCfg)
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '默认账号', has_credentials: true, auth_state: 'authenticated' }], login_profile: null })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/models') {
      return reply({
        items: [
          { id: 'gemini-4-neon-high', display_name: 'Gemini 4 Neon (High)', efforts: ['low', 'medium', 'high'], default_effort: 'high' },
          { id: 'gemini-3.8-flash-low', display_name: 'Gemini 3.8 Flash (Low)', efforts: ['low', 'medium'], default_effort: 'medium' },
        ],
      })
    }
    if (path === '/api/anti/models/config') return reply({ hidden_models: [], orchestrator_presets: [] })
    if (path === '/api/anti/commands') return reply({ items: [{ name: 'compact', description: '压缩上下文', hint: null }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === '/api/anti/sessions/s-cold-badge/runs/window') {
      return reply({
        total: runs.length,
        start: 0,
        end: runs.length,
        has_more_before: false,
        has_more_after: false,
        runs,
        outline: runs.map((r, idx) => ({ index: idx, id: r.id, prompt_snippet: r.prompt, status: r.status, started_at: r.started_at })),
      })
    }
    if (path === '/api/anti/sessions/s-cold-badge/runs') return reply(runs)
    if (path === '/api/anti/sessions/s-cold-badge/queue') return reply({ items: [], paused: false, pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await Promise.resolve(); await new Promise(r => setTimeout(r, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const ctxRing = host.querySelector<HTMLButtonElement>('[data-anti-context-bar="warning"]')
      expect(ctxRing).not.toBeNull()
      expect(ctxRing?.getAttribute('data-anti-context-cache-state')).toBe('cold-auto')
      expect(ctxRing?.querySelector('[data-anti-context-cache-badge="cold-auto"]')).not.toBeNull()
      expect(ctxRing?.getAttribute('aria-label')).toContain('冷启动自动压缩已就绪')
      expect(ctxRing?.parentElement?.querySelector('[role="tooltip"]')?.textContent).toContain('冷启动自动压缩已就绪（Gemini 3.8 Flash）')
    })

    const ctxRing = host.querySelector<HTMLButtonElement>('[data-anti-context-bar="warning"]')!
    await act(async () => { ctxRing.click() })
    await flush()
    const coldToggle = host.querySelector<HTMLButtonElement>('[data-anti-cold-auto-compact-toggle]')!
    expect(coldToggle.textContent).toContain('已就绪')
    expect(coldToggle.title).toContain('当前已满足条件')

    // If the latest run is already a compact run, cold-auto does not stay armed
    runs = [
      ...runs,
      {
        id: 'r-compact-done',
        session_id: 's-cold-badge',
        operation: 'compact_done',
        prompt: '/compact',
        status: 'success',
        answer: 'compacted',
        model: 'gemini-3.8-flash-medium',
        effort: 'medium',
        started_at: staleIso,
        finished_at: staleIso,
      },
    ]
    await act(async () => {
      await cache.invalidateQueries({ queryKey: ['anti-runs', 's-cold-badge'] })
      await flush()
    })
    await vi.waitFor(() => {
      expect(ctxRing.getAttribute('data-anti-context-cache-state')).toBe('uncached')
      expect(ctxRing.querySelector('[data-anti-context-cache-badge="uncached"]')).not.toBeNull()
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('hosts active pre-compact queued prompt inline without polluting AntiQueuedDock or firing toast', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
  const session = {
    id: 's-ac-active',
    title: 'Active Pre-Compact',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    queued_count: 2,
    model: 'claude-sonnet-4-6-high',
  }
  const activeCompactRun = {
    id: 'run-ac-1',
    status: 'running',
    operation: 'auto_compact_1234',
    prompt: '/compact summarize prior context',
    model: 'gemini-3-8-flash',
    effective_model: 'gemini-3-8-flash',
    mode: 'plan',
    permission_mode: 'approval-required',
    started_at: new Date().toISOString(),
  }
  const queueItems = [
    {
      id: 'q_ac_1',
      session_id: session.id,
      position: 0,
      prompt: '帮我重构登录流程',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      created_at: new Date().toISOString(),
    },
    {
      id: 'q_user_2',
      session_id: session.id,
      position: 1,
      prompt: '顺便补充单测',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      created_at: new Date().toISOString(),
    },
  ]
  const modelsResp = {
    items: [
      { id: 'gemini-3-8-flash', display_name: 'Gemini 3.8 Flash', is_default: false },
      { id: 'claude-sonnet-4-6-high', display_name: 'Claude Sonnet 4.6 (High)', is_default: true },
    ],
  }
  vi.stubGlobal('fetch', vi.fn((url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path === '/api/anti/status') return Promise.resolve(reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' }))
    if (path === '/api/anti/profiles') return Promise.resolve(reply({ active: 'default', profiles: [] }))
    if (path === '/api/anti/sessions') return Promise.resolve(reply([session]))
    if (path === `/api/anti/sessions/${session.id}/runs/window`) {
      return Promise.resolve(reply({ total: 1, start: 0, end: 1, has_more_before: false, has_more_after: false, runs: [activeCompactRun], outline: [] }))
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return Promise.resolve(reply([activeCompactRun]))
    }
    if (path === `/api/anti/sessions/${session.id}/runs/${activeCompactRun.id}`) return Promise.resolve(reply(activeCompactRun))
    if (path === `/api/anti/sessions/${session.id}/runs/${activeCompactRun.id}/events`) return Promise.resolve(reply([]))
    if (path === `/api/anti/sessions/${session.id}/queue`) return Promise.resolve(reply({ items: queueItems, pause_reason: null }))
    if (path.startsWith('/api/anti/models')) return Promise.resolve(reply(modelsResp))
    if (path.startsWith('/api/file-transfer')) return Promise.resolve(reply([]))
    return Promise.resolve(reply({}))
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-precompact-stepper]')).not.toBeNull()
    })

    const turns = host.querySelectorAll('[data-anti-turn]')
    expect(turns).toHaveLength(1)
    expect(turns[0].textContent).toContain('帮我重构登录流程')
    expect(turns[0].textContent).not.toContain('/compact summarize prior context')

    const stepper = host.querySelector('[data-anti-precompact-stepper]')!
    expect(stepper.textContent).toContain('冷启动预压缩 (Gemini 3.8 Flash)')
    expect(stepper.textContent).toContain('回答原提问')

    // Paired q_ac_1 is hidden from AntiQueuedDock while unrelated q_user_2 remains docked
    const dock = host.querySelector('[data-anti-queued-dock]')!
    expect(dock.textContent).not.toContain('帮我重构登录流程')
    expect(dock.textContent).toContain('顺便补充单测')
    expect(useToastStore.getState().items).toHaveLength(0)
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('merges completed auto-compact and fallback turns onto main run with collapsible pill and split cost summary', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
  const session = {
    id: 's-ac-merged',
    title: 'Merged Pre-Compact',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    model: 'claude-sonnet-4-6-high',
  }
  const runsPayload = [
    {
      id: 'run-ac-ok',
      status: 'success',
      operation: 'auto_compact_111',
      prompt: '/compact summarize',
      answer: '压缩摘要：保留了鉴权上下文',
      model: 'gemini-3-8-flash',
      effective_model: 'gemini-3-8-flash',
      mode: 'plan',
      permission_mode: 'approval-required',
      started_at: '2026-12-03T10:00:00.000Z',
      finished_at: '2026-12-03T10:00:03.000Z',
      usage: {
        input_tokens: 10_000,
        output_tokens: 1_000,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        thinking_tokens: 0,
        model_calls: 1,
        estimated_cost_usd: 0.002,
      },
    },
    {
      id: 'run-main-ok',
      status: 'success',
      operation: 'q_q_ac_1_abcd',
      prompt: '帮我重构登录流程',
      answer: '已完成登录流程重构。',
      model: 'claude-sonnet-4-6-high',
      effective_model: 'claude-sonnet-4-6-high',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      started_at: '2026-12-03T10:00:04.000Z',
      finished_at: '2026-12-03T10:00:14.000Z',
      usage: {
        input_tokens: 50_000,
        output_tokens: 2_000,
        cache_read_tokens: 20_000,
        cache_write_tokens: 0,
        thinking_tokens: 0,
        model_calls: 2,
        estimated_cost_usd: 0.038,
      },
    },
    {
      id: 'run-ac-err',
      status: 'error',
      operation: 'auto_compact_222',
      prompt: '/compact summarize',
      error: 'compact timeout',
      model: 'gemini-3-8-flash',
      effective_model: 'gemini-3-8-flash',
      mode: 'plan',
      permission_mode: 'approval-required',
      started_at: '2026-12-03T10:05:00.000Z',
      finished_at: '2026-12-03T10:05:05.000Z',
    },
    {
      id: 'run-main-fallback',
      status: 'success',
      operation: 'q_q_ac_2_efgh',
      prompt: '第二个问题',
      answer: '已直接回答。',
      model: 'claude-sonnet-4-6-high',
      effective_model: 'claude-sonnet-4-6-high',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      started_at: '2026-12-03T10:05:06.000Z',
      finished_at: '2026-12-03T10:05:11.000Z',
    },
  ]
  const modelsResp = {
    items: [
      { id: 'gemini-3-8-flash', display_name: 'Gemini 3.8 Flash', is_default: false },
      { id: 'claude-sonnet-4-6-high', display_name: 'Claude Sonnet 4.6 (High)', is_default: true },
    ],
  }
  vi.stubGlobal('fetch', vi.fn((url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path === '/api/anti/status') return Promise.resolve(reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' }))
    if (path === '/api/anti/profiles') return Promise.resolve(reply({ active: 'default', profiles: [] }))
    if (path === '/api/anti/sessions') return Promise.resolve(reply([session]))
    if (path === `/api/anti/sessions/${session.id}/runs/window`) {
      return Promise.resolve(reply({ total: runsPayload.length, start: 0, end: runsPayload.length, has_more_before: false, has_more_after: false, runs: runsPayload, outline: [] }))
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return Promise.resolve(reply(runsPayload))
    }
    if (path.endsWith('/events')) return Promise.resolve(reply([]))
    if (path === `/api/anti/sessions/${session.id}/queue`) return Promise.resolve(reply({ items: [], pause_reason: null }))
    if (path.startsWith('/api/anti/models')) return Promise.resolve(reply(modelsResp))
    if (path.startsWith('/api/file-transfer')) return Promise.resolve(reply([]))
    return Promise.resolve(reply({}))
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelectorAll('[data-anti-turn]')).toHaveLength(2)
    })

    const turns = host.querySelectorAll('[data-anti-turn]')
    expect(turns[0].textContent).toContain('帮我重构登录流程')
    expect(turns[0].textContent).not.toContain('/compact summarize')
    // Completed compaction does NOT render an extra pill inside the bubble
    expect(turns[0].querySelector('[data-anti-precompact-pill]')).toBeNull()
    expect(turns[0].querySelector('[data-anti-compact-inline-details]')).toBeNull()

    // Expand inline compact icon at the end of the turn footer to inspect usage & cost
    const toggleBtn = turns[0].querySelector<HTMLButtonElement>('[data-anti-compact-toggle]')!
    expect(toggleBtn.dataset.antiCompactStatus).toBe('success')
    await act(async () => { toggleBtn.click() })
    const details = turns[0].querySelector('[data-anti-compact-inline-details]')!
    expect(details.textContent).toContain('预压缩')
    expect(details.textContent).toContain('Gemini 3.8 Flash')
    expect(details.textContent).toContain('10k in · 1k out')
    expect(details.textContent).toContain('~$0.002')
    // Clicking again collapses inline details
    await act(async () => { toggleBtn.click() })
    expect(turns[0].querySelector('[data-anti-compact-inline-details]')).toBeNull()

    // Combined cost & role-split hover tooltip on turn footer
    const usageEl = turns[0].querySelector<HTMLElement>('[data-anti-run-usage]')!
    expect(usageEl.textContent).toContain('60k in · 3k out')
    expect(usageEl.textContent).toContain('~$0.04')
    expect(usageEl.title).toContain('分模型 Gemini 3.8 Flash(压缩)')
    expect(usageEl.title).toContain('Claude Sonnet 4.6 (High)')

    // Fallback turn shows warning compact icon in footer and expands failure reason inline
    const errToggle = turns[1].querySelector<HTMLButtonElement>('[data-anti-compact-toggle]')!
    expect(errToggle.dataset.antiCompactStatus).toBe('warning')
    await act(async () => { errToggle.click() })
    const errDetails = turns[1].querySelector('[data-anti-compact-inline-details]')!
    expect(errDetails.textContent).toContain('预压缩未成功(已直发)')
    expect(errDetails.textContent).toContain('compact timeout')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('attaches post-turn auto-compact to preceding turn with inline active row and footer icon without leaking into next turn', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
  const session = {
    id: 's-ac-post',
    title: 'Post Auto-Compact',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    model: 'gemini-4-hydrogen',
  }
  let runsPayload: Array<Record<string, unknown>> = [
    {
      id: 'run-main-1',
      status: 'success',
      operation: 'op-main-1',
      prompt: '做一次深度UI审查',
      answer: '已完成全部审查并给出清单。',
      model: 'gemini-4-hydrogen',
      effective_model: 'gemini-4-hydrogen',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      started_at: '2026-12-03T10:00:00.000Z',
      finished_at: '2026-12-03T10:00:20.000Z',
      usage: {
        input_tokens: 400_000,
        output_tokens: 4_000,
        cache_read_tokens: 380_000,
        cache_write_tokens: 0,
        thinking_tokens: 0,
        model_calls: 4,
        estimated_cost_usd: 0.12,
      },
    },
    {
      id: 'run-post-1',
      status: 'running',
      operation: 'auto_compact_post_runmain1',
      prompt: '/compact',
      model: 'gemini-4-hydrogen',
      effective_model: 'gemini-4-hydrogen',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      started_at: '2026-12-03T10:00:21.000Z',
    },
  ]
  const modelsResp = {
    items: [
      { id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', is_default: true },
    ],
  }
  vi.stubGlobal('fetch', vi.fn((url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path === '/api/anti/status') return Promise.resolve(reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' }))
    if (path === '/api/anti/profiles') return Promise.resolve(reply({ active: 'default', profiles: [] }))
    if (path === '/api/anti/sessions') return Promise.resolve(reply([session]))
    if (path === `/api/anti/sessions/${session.id}/runs/window`) {
      return Promise.resolve(reply({ total: runsPayload.length, start: 0, end: runsPayload.length, has_more_before: false, has_more_after: false, runs: runsPayload, outline: [] }))
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return Promise.resolve(reply(runsPayload))
    }
    if (path === `/api/anti/sessions/${session.id}/runs/run-post-1`) {
      return Promise.resolve(reply(runsPayload[1]))
    }
    if (path.endsWith('/events')) return Promise.resolve(reply([]))
    if (path === `/api/anti/sessions/${session.id}/queue`) return Promise.resolve(reply({ items: [], pause_reason: null }))
    if (path.startsWith('/api/anti/models')) return Promise.resolve(reply(modelsResp))
    if (path.startsWith('/api/file-transfer')) return Promise.resolve(reply([]))
    return Promise.resolve(reply({}))
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-postcompact-status]')).not.toBeNull()
    })

    // Active post-compact stays attached to Turn 1 (no extra empty bubble!)
    expect(host.querySelectorAll('[data-anti-turn]')).toHaveLength(1)
    const activeBanner = host.querySelector('[data-anti-postcompact-status]')!
    expect(activeBanner.textContent).toContain('热缓存自动压缩中')
    expect(activeBanner.textContent).toContain('Gemini 4 Hydrogen')
    expect(host.querySelector('[data-anti-precompact-stepper]')).toBeNull()

    // Now post-compact finishes AND user later sends an unrelated Turn 2
    runsPayload = [
      runsPayload[0],
      {
        ...runsPayload[1],
        status: 'success',
        answer: '压缩完成',
        finished_at: '2026-12-03T10:00:25.000Z',
        usage: {
          input_tokens: 400_000,
          output_tokens: 2_000,
          cache_read_tokens: 396_000,
          cache_write_tokens: 0,
          thinking_tokens: 0,
          model_calls: 1,
          estimated_cost_usd: 0.008,
        },
      },
      {
        id: 'run-main-2',
        status: 'success',
        operation: 'op-main-2',
        prompt: '一小时后的新问题',
        answer: '新问题的回答。',
        model: 'gemini-4-hydrogen',
        effective_model: 'gemini-4-hydrogen',
        mode: 'accept-edits',
        permission_mode: 'auto-accept-edits',
        started_at: '2026-12-03T11:00:00.000Z',
        finished_at: '2026-12-03T11:00:05.000Z',
        usage: {
          input_tokens: 30_000,
          output_tokens: 500,
          cache_read_tokens: 0,
          cache_write_tokens: 0,
          thinking_tokens: 0,
          model_calls: 1,
          estimated_cost_usd: 0.01,
        },
      },
    ]
    await act(async () => { await cache.invalidateQueries() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelectorAll('[data-anti-turn]')).toHaveLength(2)
    })

    const turns = host.querySelectorAll('[data-anti-turn]')
    expect(host.querySelector('[data-anti-postcompact-status]')).toBeNull()

    // Turn 1 hosts merged usage (400k + 400k = 800k in, $0.12 + $0.008 = $0.128) + footer compact icon
    const usage1 = turns[0].querySelector<HTMLElement>('[data-anti-run-usage]')!
    expect(usage1.textContent).toContain('800k in')
    expect(usage1.textContent).toContain('~$0.13')
    const toggle1 = turns[0].querySelector<HTMLButtonElement>('[data-anti-compact-toggle]')!
    await act(async () => { toggle1.click() })
    const details1 = turns[0].querySelector('[data-anti-compact-inline-details]')!
    expect(details1.textContent).toContain('后压缩')
    expect(details1.textContent).toContain('400k in · 2k out')
    expect(details1.textContent).toContain('~$0.008')

    // Turn 2 stays completely isolated — no leaked compact badge or merged usage from Turn 1!
    expect(turns[1].querySelector('[data-anti-compact-toggle]')).toBeNull()
    const usage2 = turns[1].querySelector<HTMLElement>('[data-anti-run-usage]')!
    expect(usage2.textContent).toContain('30k in')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('shows inline continue action when pre-compact is cancelled and dispatches hosted q_ac item', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
  const session = {
    id: 's-ac-cancel',
    title: 'Cancelled Pre-Compact',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    queued_count: 1,
    model: 'claude-sonnet-4-6-high',
  }
  const cancelledRun = {
    id: 'run-ac-cancelled',
    status: 'cancelled',
    operation: 'auto_compact_999',
    prompt: '/compact summarize',
    model: 'gemini-3-8-flash',
    effective_model: 'gemini-3-8-flash',
    mode: 'plan',
    permission_mode: 'approval-required',
    started_at: '2026-12-03T10:10:00.000Z',
    finished_at: '2026-12-03T10:10:02.000Z',
  }
  const resumedRun = {
    id: 'run-resumed-main',
    status: 'running',
    operation: 'q_q_ac_cancel_resumed',
    prompt: '修复构建脚本',
    model: 'claude-sonnet-4-6-high',
    effective_model: 'claude-sonnet-4-6-high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    started_at: '2026-12-03T10:10:10.000Z',
  }
  let runsState: Record<string, unknown>[] = [cancelledRun]
  let queueState: Record<string, unknown>[] = [{
    id: 'q_ac_cancel',
    session_id: session.id,
    position: 0,
    prompt: '修复构建脚本',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    created_at: '2026-12-03T10:10:00.000Z',
  }]
  const dispatchCalls: unknown[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url, 'http://localhost').pathname
    const method = init?.method ?? 'GET'
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [] })
    if (path === '/api/anti/sessions') return reply([{ ...session, queued_count: queueState.length }])
    if (path === `/api/anti/sessions/${session.id}/runs/window`) {
      return reply({ total: runsState.length, start: 0, end: runsState.length, has_more_before: false, has_more_after: false, runs: runsState, outline: [] })
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return reply(runsState)
    }
    if (path.endsWith('/events')) return reply([])
    if (path === `/api/anti/sessions/${session.id}/queue` && method === 'GET') {
      return reply({ items: queueState, pause_reason: queueState.length ? 'cancelled' : null, paused: queueState.length > 0 })
    }
    if (path === `/api/anti/sessions/${session.id}/queue/dispatch` && method === 'POST') {
      dispatchCalls.push(init?.body ? JSON.parse(String(init.body)) : {})
      queueState = []
      runsState = [cancelledRun, resumedRun]
      return reply({ run: resumedRun, queue: { items: [], pause_reason: null, paused: false } })
    }
    if (path.startsWith('/api/anti/models')) return reply({ items: [] })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-precompact-continue]')).not.toBeNull()
    })

    expect(host.querySelector('[data-anti-queued-dock]')).toBeNull()
    expect(host.querySelector('[data-anti-turn]')?.textContent).toContain('修复构建脚本')
    const continueBtn = host.querySelector<HTMLButtonElement>('[data-anti-precompact-continue]')!
    await act(async () => { continueBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(dispatchCalls).toEqual([{ item_id: 'q_ac_cancel' }])
      expect(host.querySelector('[data-anti-compact-toggle]')).not.toBeNull()
      expect(host.querySelector('[data-anti-precompact-pill]')).toBeNull()
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('coordinates Agy Agent header pills in unified order and keeps cancelled answer-less progress inline', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = {
    id: 's-header-pills',
    title: 'Header Pills',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    background_watching: true,
    subagent_state: 'working',
    subagent_count: 1,
  }
  const runs = [
    {
      id: 'run-cancelled-progress',
      operation: 'op-cancel',
      prompt: '半路中止的任务',
      status: 'cancelled',
      answer: '',
      progress_messages: ['中止前已输出一段进展'],
      started_at: '2026-12-03T07:00:00Z',
      finished_at: '2026-12-03T07:00:05Z',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      attachments: [],
    },
    {
      id: 'run-wakeup-full',
      operation: 'subagent_wakeup_1',
      prompt: '',
      status: 'success',
      answer: '汇总结论正文',
      progress_messages: ['过程片段一', '过程片段二'],
      started_at: '2026-12-03T07:01:00Z',
      finished_at: '2026-12-03T07:01:12Z',
      mode: 'accept-edits',
      permission_mode: 'auto-accept-edits',
      attachments: [],
    },
  ]
  const wakeupEvents = [
    { seq: 1, type: 'step.update', step: { index: 1, kind: 'thought', state: 'DONE', text_delta: '汇总子代理结论' } },
    { seq: 2, type: 'step.update', step: { index: 2, kind: 'tool_call', tool: 'view_file', state: 'DONE', detail: 'README.md' } },
  ]
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const path = new URL(input, 'http://localhost').pathname
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs`) return reply(runs)
    if (path === `/api/anti/sessions/${session.id}/subagents`) {
      return reply({
        items: [{
          conversation_id: 'sub-1',
          role: 'Codebase Researcher',
          type_name: 'research',
          state: 'working',
          depth: 1,
        }],
      })
    }
    if (path === `/api/anti/sessions/${session.id}/runs/run-wakeup-full/events`) return reply(wakeupEvents)
    if (path.endsWith('/events')) return reply([])
    if (path === `/api/anti/sessions/${session.id}/queue`) return reply({ items: [], paused: false, pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelectorAll('[data-anti-turn]')).toHaveLength(2)
    })

    // Turn 0: cancelled without final answer -> keeps progress outputs inline, no 过程输出 header pill, has 执行记录 pill.
    const turn0 = host.querySelector('[data-anti-turn="0"]')!
    expect(turn0.querySelector('[data-chat-box-chrome] [data-anti-process-toggle]')?.textContent).toContain('执行记录')
    expect(turn0.querySelector('[data-chat-box-chrome] [data-anti-progress-toggle]')).toBeNull()
    expect(turn0.querySelector('section[data-anti-progress-outputs]')?.textContent).toContain('中止前已输出一段进展')

    // Turn 1: subagent_wakeup + background subagent + process + progress -> unified header ordering.
    const turn1 = host.querySelector('[data-anti-turn="1"]')!
    const header = turn1.querySelector('[data-chat-box-chrome]')!
    const wakeupBadge = header.querySelector('[data-anti-subagent-wakeup-badge]')!
    const pillGroup = header.querySelector('[data-anti-header-pills]')!
    expect(wakeupBadge).not.toBeNull()
    expect(Boolean(wakeupBadge.compareDocumentPosition(pillGroup) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)

    const pillButtons = [...pillGroup.querySelectorAll<HTMLButtonElement>('button')]
    expect(pillButtons.map(b => (
      b.hasAttribute('data-anti-subagent-pill')
        ? 'subagent'
        : b.hasAttribute('data-anti-process-toggle')
          ? 'process'
          : b.hasAttribute('data-anti-progress-toggle')
            ? 'progress'
            : 'other'
    ))).toEqual(['subagent', 'process', 'progress'])

    // Collapsed by default: no process panel, no progress section, no final conclusion divider.
    expect(turn1.querySelector('[data-anti-process-panel]')).toBeNull()
    expect(turn1.querySelector('section[data-anti-progress-outputs]')).toBeNull()
    expect(turn1.querySelector('[data-final-conclusion-divider]')).toBeNull()

    // Expand 执行记录 -> loads steps, updates pill count to 2, reveals conclusion divider.
    const processBtn = pillGroup.querySelector<HTMLButtonElement>('[data-anti-process-toggle]')!
    await act(async () => { processBtn.click() })
    await vi.waitFor(async () => {
      await flush()
      expect(turn1.querySelector('[data-anti-process-panel] ol li')).not.toBeNull()
      expect(processBtn.textContent).toContain('2')
    })
    expect(turn1.querySelector('[data-final-conclusion-divider]')?.textContent).toContain('最终结论')

    // Collapse via panel's 收起 button -> hides panel and conclusion divider.
    const collapseProcessBtn = [...turn1.querySelectorAll<HTMLButtonElement>('[data-anti-process-panel] button')].find(b => b.textContent === '收起')!
    await act(async () => { collapseProcessBtn.click() })
    await flush()
    expect(turn1.querySelector('[data-anti-process-panel]')).toBeNull()
    expect(turn1.querySelector('[data-final-conclusion-divider]')).toBeNull()

    // Header pill cluster has breathing room separated from Agy Agent label.
    expect(pillGroup.classList.contains('ml-2')).toBe(true)
    expect(pillGroup.classList.contains('pl-3.5')).toBe(true)
    expect(pillGroup.classList.contains('border-l')).toBe(true)

    // Expand 过程输出 -> shows bulleted list and conclusion divider, then collapse via panel's 收起 button.
    const progressBtn = pillGroup.querySelector<HTMLButtonElement>('[data-anti-progress-toggle]')!
    await act(async () => { progressBtn.click() })
    await flush()
    expect(turn1.querySelector('section[data-anti-progress-outputs]')?.textContent).toContain('过程片段二')
    expect(turn1.querySelector('[data-final-conclusion-divider]')?.textContent).toContain('最终结论')
    const collapseProgressBtn = [...turn1.querySelectorAll<HTMLButtonElement>('section[data-anti-progress-outputs] button')].find(b => b.textContent === '收起')!
    await act(async () => { collapseProgressBtn.click() })
    await flush()
    expect(turn1.querySelector('section[data-anti-progress-outputs]')).toBeNull()
    expect(turn1.querySelector('[data-final-conclusion-divider]')).toBeNull()
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('releases tail pinning on header disclosure expand so cards open downward without scrolling upward, and supports collapse-all', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
  const session = {
    id: 's-expand-down',
    project: 'demo',
    title: '向下展开测试',
    workspace: 'D:/demo',
    updated_at: '2026-12-03T08:00:00Z',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    acp_connected: true,
    task_steps: [
      { title: '步骤一', status: 'done' },
      { title: '步骤二', status: 'done' },
    ],
    task_focus: null,
    engine: 'anti',
  }
  const doneRun = {
    id: 'run-expand-down',
    session_id: session.id,
    operation: 'op-expand-down',
    prompt: '向下展开',
    status: 'success',
    answer: '正文结果展示。',
    progress_messages: ['过程中间态消息'],
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    started_at: '2026-12-03T08:00:00Z',
    finished_at: '2026-12-03T08:00:10Z',
  }
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs/window`) {
      return reply({ total: 1, start: 0, end: 1, has_more_before: false, has_more_after: false, runs: [doneRun], outline: [] })
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) return reply([doneRun])
    if (path.endsWith('/events')) return reply([{ seq: 1, type: 'steps.update', steps: session.task_steps, focus: null }])
    if (path === `/api/anti/sessions/${session.id}/queue`) return reply({ items: [], paused: false, pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(r => setTimeout(r, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-checklist-toggle="done"]')).not.toBeNull()
      expect(host.querySelector('[data-anti-progress-toggle]')).not.toBeNull()
    })

    const scroller = host.querySelector<HTMLDivElement>('[data-anti-chat-scroll]')!
    let mockHeight = 1200
    let currentTop = 400
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, get: () => 800 })
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, get: () => mockHeight })
    Object.defineProperty(scroller, 'scrollTop', {
      configurable: true,
      get: () => currentTop,
      set: (value: number) => {
        currentTop = Math.max(0, Math.min(mockHeight - 800, Number(value)))
      },
    })
    await act(async () => { scroller.dispatchEvent(new Event('scroll')) })
    await flush()

    // Expand checklist while previously pinned at bottom, then simulate height growing from expanded card.
    const checklistBtn = host.querySelector<HTMLButtonElement>('[data-anti-checklist-toggle="done"]')!
    await act(async () => { checklistBtn.click() })
    await act(async () => {
      mockHeight = 1520
      scroller.dispatchEvent(new Event('scroll'))
    })
    await flush()

    expect(host.querySelector('[data-anti-task-checklist="done"]')).not.toBeNull()
    // scrollTop stays at 400 instead of jumping down to 720 (which would push the expanded card upward offscreen).
    expect(currentTop).toBe(400)

    // 一键收起 collapses expanded checklist & progress cards together.
    await act(async () => { host.querySelector<HTMLButtonElement>('[data-anti-progress-toggle]')?.click() })
    await flush()
    expect(host.querySelector('section[data-anti-progress-outputs]')).not.toBeNull()

    const collapseAllBtn = host.querySelector<HTMLButtonElement>('button[data-collapse-to-latest]')!
    expect(collapseAllBtn).not.toBeNull()
    await act(async () => { collapseAllBtn.click() })
    await flush()
    expect(host.querySelector('[data-anti-task-checklist]')).toBeNull()
    expect(host.querySelector('section[data-anti-progress-outputs]')).toBeNull()
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('auto-translates English task_steps and updates header pill tooltip while falling back on error', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const { useThoughtTranslationStore } = await import('@/stores/thoughtTranslationStore')
  useThoughtTranslationStore.getState().resetCacheForTests()

  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
  const session = {
    id: 's-steps-translate',
    project: 'demo',
    title: '英文进度翻译',
    workspace: 'D:/demo',
    updated_at: '2026-12-07T08:00:00Z',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    acp_connected: true,
    task_steps: [
      { title: 'Inspect backend routes', status: 'done' },
      { title: 'Unreachable fallback item', status: 'failed' },
    ],
    task_focus: 'Verifying checklist translation',
    engine: 'anti',
  }
  const doneRun = {
    id: 'run-steps-tr',
    session_id: session.id,
    operation: 'op-steps-tr',
    prompt: 'check progress translation',
    status: 'cli_error',
    error: 'step failed',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    started_at: '2026-12-07T08:00:00Z',
    finished_at: '2026-12-07T08:00:10Z',
  }

  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs/window`) {
      return reply({ total: 1, start: 0, end: 1, has_more_before: false, has_more_after: false, runs: [doneRun], outline: [] })
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) return reply([doneRun])
    if (path.endsWith('/events')) {
      return reply([{
        seq: 1,
        type: 'steps.update',
        steps: session.task_steps,
        focus: session.task_focus,
      }])
    }
    if (path === '/api/anti/progress/translate') {
      const body = JSON.parse(String(init?.body || '{}')) as { texts?: string[] }
      expect(body.texts).toContain('Inspect backend routes')
      expect(body.texts).toContain('Unreachable fallback item')
      expect(body.texts).toContain('Verifying checklist translation')
      return reply({
        translations: {
          'Inspect backend routes': '检查后端路由',
          'Verifying checklist translation': '验证清单翻译',
        },
      })
    }
    if (path === `/api/anti/sessions/${session.id}/queue`) return reply({ items: [], paused: false, pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(r => setTimeout(r, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const headerPill = host.querySelector<HTMLButtonElement>('[data-chat-box-chrome] [data-anti-checklist-toggle]')
      expect(headerPill).not.toBeNull()
      // Unreachable fallback item had no translation so failed headline keeps original text
      expect(headerPill?.getAttribute('title')).toBe('步骤失败：Unreachable fallback item')
    })

    const headerPill = host.querySelector<HTMLButtonElement>('[data-chat-box-chrome] [data-anti-checklist-toggle]')!
    await act(async () => { headerPill.click() })
    await flush()

    await vi.waitFor(() => {
      const dock = host.querySelector('[data-anti-task-checklist]')!
      expect(dock).not.toBeNull()
      expect(dock.textContent).toContain('检查后端路由')
      expect(dock.textContent).toContain('Unreachable fallback item')
      expect(dock.querySelector('[data-anti-checklist-focus]')?.textContent).toContain('验证清单翻译')
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('shows Gemini reset countdown in 429 banner and ranks failover by Gemini pool over Claude quota', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-12-14T10:00:00Z'))
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = {
    id: 's-429-gemini',
    title: 'Rate Limited Session',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    profile_id: null as string | null,
    grants: [],
  }

  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const reply = (data: unknown, status = 200) => ({
      ok: status >= 200 && status < 300,
      status,
      json: async () => JSON.parse(JSON.stringify(data)),
    })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') {
      return reply({
        active: 'default',
        profiles: [
          {
            id: 'default',
            name: '系统默认',
            has_credentials: true,
            auth_state: 'authenticated',
            usage: {
              state: 'authenticated',
              checked_at: '2026-12-14T09:50:00Z',
              min_remaining_pct: 0,
              rows: [
                {
                  model: 'Gemini',
                  limit: 'Five Hour Limit Remaining',
                  remaining_pct: 0,
                  resets_at: '2026-12-14T11:42:00Z',
                },
              ],
            },
          },
          {
            id: 'gemini-rich',
            name: 'Gemini充沛号',
            has_credentials: true,
            auth_state: 'authenticated',
            usage: {
              state: 'authenticated',
              checked_at: '2026-12-14T09:50:00Z',
              min_remaining_pct: 2,
              rows: [
                { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 90 },
                { model: 'Gemini', limit: 'Weekly Limit Remaining', remaining_pct: 80 },
                { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 2 },
              ],
            },
          },
          {
            id: 'claude-only-higher',
            name: '低Gemini号',
            has_credentials: true,
            auth_state: 'authenticated',
            usage: {
              state: 'authenticated',
              checked_at: '2026-12-14T09:50:00Z',
              min_remaining_pct: 25,
              rows: [
                { model: 'Gemini', limit: 'Five Hour Limit Remaining', remaining_pct: 25 },
                { model: 'Claude & GPT (shared)', limit: 'Weekly Limit Remaining', remaining_pct: 50 },
              ],
            },
          },
        ],
      })
    }
    if (path.startsWith('/api/anti/models')) return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path.startsWith('/api/anti/commands')) return reply({ items: [] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return reply([
        {
          id: 'r-limited',
          operation: 'op-rl',
          prompt: 'hello',
          status: 'rate_limited',
          answer: '',
          mode: 'plan',
          permission_mode: 'approval-required',
        },
      ])
    }
    if (path === `/api/anti/sessions/${session.id}/queue`) return reply({ items: [], paused: false, pause_reason: null })
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await vi.advanceTimersByTimeAsync(20) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const banner = host.querySelector('[data-anti-rate-limit-switch]')
      expect(banner).not.toBeNull()
      expect(banner?.textContent).toContain('Gemini 5h 约 1h42m 后重置')
      expect(banner?.textContent).toContain('一键切换到「Gemini充沛号」（剩余 80%）并重试')
    })
  } finally {
    vi.useRealTimers()
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('renders both persisted references (transfer docs) and uploaded attachments on sent Agy turns', async () => {
  const session = {
    id: 's-att-vis',
    title: '附件可见性测试',
    project: 'demo',
    workspace: 'D:/demo',
    updated_at: '2026-12-14T06:03:01Z',
    model: 'gemini-4-hydrogen-high',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'full-access',
    engine: 'anti',
  }
  const reply = (data: unknown, status = 200) => ({
    ok: status >= 200 && status < 300,
    status,
    json: async () => JSON.parse(JSON.stringify(data)),
  })
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path.startsWith('/api/anti/models')) return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path.startsWith('/api/anti/commands')) return reply({ items: [] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs`) {
      return reply([
        {
          id: 'r-with-ref',
          operation: 'op-ref',
          prompt: '请审查这份文档',
          status: 'success',
          answer: '已审查完毕',
          mode: 'accept-edits',
          permission_mode: 'full-access',
          references: [
            { id: 19, path: 'C:\\Users\\lunagent\\.genericagent-admin\\transfer_documents\\NOVA-第一阶段审计-1214-1358.md' },
          ],
          attachments: [
            { path: 'C:\\Users\\lunagent\\.genericagent-admin\\uploads\\abc.txt', name: 'notes.txt', source: 'managed_upload', size: 128 },
          ],
        },
      ])
    }
    if (path === `/api/anti/sessions/${session.id}/queue`) return reply({ items: [], paused: false, pause_reason: null })
    if (path.endsWith('/events')) return reply([])
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 15)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const turn = host.querySelector('[data-anti-turn="0"]')
      expect(turn).not.toBeNull()
      expect(turn?.textContent).toContain('NOVA-第一阶段审计-1214-1358.md')
      expect(turn?.textContent).toContain('notes.txt')
      expect(turn?.textContent).toContain('请审查这份文档')
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('renders dedicated manual and auto compaction cards without slow-start/90s stuck false alarms and disables steer', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
    status, headers: { 'Content-Type': 'application/json' },
  })
  const session = {
    id: 's-compact-ux',
    title: 'Compaction UX',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    model: 'gemini-4-neon',
    context_used: 470_000,
    context_size: 512_000,
  }
  const activeManualCompact = {
    id: 'run-manual-active',
    status: 'running',
    operation: 'op-manual-cmd',
    prompt: '/compact 保留接口清单',
    model: 'gemini-4-neon',
    effective_model: 'gemini-4-neon',
    mode: 'accept-edits',
    permission_mode: 'full-access',
    started_at: new Date(Date.now() - 130_000).toISOString(),
  }
  const completedManualCompact = {
    id: 'run-manual-done',
    status: 'success',
    operation: 'compact_btn123',
    prompt: '/compact',
    answer: '已保留核心架构与待办清单。',
    model: 'gemini-4-neon',
    effective_model: 'gemini-4-neon',
    mode: 'accept-edits',
    permission_mode: 'full-access',
    started_at: '2026-12-14T06:00:00.000Z',
    finished_at: '2026-12-14T06:00:45.000Z',
    usage: {
      input_tokens: 464_000,
      output_tokens: 5_500,
      cache_read_tokens: 460_000,
      cache_write_tokens: 0,
      thinking_tokens: 0,
      model_calls: 1,
      estimated_cost_usd: 0.16,
      context_before_tokens: 470_000,
      context_after_tokens: 18_000,
    },
  }
  const failedManualCompact = {
    id: 'run-manual-err',
    status: 'cli_error',
    operation: 'compact_btn456',
    prompt: '/compact',
    error: '上游网络波动',
    model: 'gemini-4-neon',
    effective_model: 'gemini-4-neon',
    mode: 'accept-edits',
    permission_mode: 'full-access',
    started_at: '2026-12-14T06:05:00.000Z',
    finished_at: '2026-12-14T06:05:20.000Z',
  }
  const activeEvents = [
    {
      seq: 1,
      type: 'step.update',
      step: {
        index: -1,
        kind: 'tool_call',
        state: 'ACTIVE',
        tool: 'compact_phase',
        wait_kind: 'resuming',
        detail: '正在连接并恢复会话上下文…',
      },
    },
  ]
  const cancelledIds: string[] = []
  let runsState: Record<string, unknown>[] = [completedManualCompact, activeManualCompact]

  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url, 'http://localhost').pathname
    const method = init?.method ?? 'GET'
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated', supports_steering: true })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs/window`) {
      return reply({ total: runsState.length, start: 0, end: runsState.length, has_more_before: false, has_more_after: false, runs: runsState, outline: [] })
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) return reply(runsState)
    if (path === `/api/anti/sessions/${session.id}/runs/${activeManualCompact.id}`) return reply(activeManualCompact)
    if (path === `/api/anti/sessions/${session.id}/runs/${activeManualCompact.id}/events`) return reply(activeEvents)
    if (path === `/api/anti/sessions/${session.id}/runs/${activeManualCompact.id}/cancel` && method === 'POST') {
      cancelledIds.push(activeManualCompact.id)
      return reply({ ...activeManualCompact, status: 'cancelled', finished_at: new Date().toISOString() })
    }
    if (path.endsWith('/events')) return reply([])
    if (path === `/api/anti/sessions/${session.id}/queue`) return reply({ items: [], pause_reason: null })
    if (path.startsWith('/api/anti/models')) return reply({ items: [{ id: 'gemini-4-neon', display_name: 'Gemini 4 Neon', is_default: true }] })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 25)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelectorAll('[data-anti-compact-card="manual"]')).toHaveLength(2)
      expect(host.querySelector('[data-anti-compact-live-phase="resuming"]')).not.toBeNull()
    })

    // 1. Completed manual compact card shows before->after delta and collapses summary by default
    const cards = host.querySelectorAll('[data-anti-compact-card="manual"]')
    expect(cards[0].textContent).toContain('上下文已压缩')
    expect(cards[0].textContent).toContain('手动按钮')
    expect(cards[0].querySelector('[data-anti-compact-delta]')?.textContent).toContain('470K → 18K（节省 96%）')
    expect(cards[0].textContent).not.toContain('已保留核心架构与待办清单。')
    const sumToggle = cards[0].querySelector<HTMLButtonElement>('[data-anti-compact-summary-toggle]')!
    await act(async () => { sumToggle.click() })
    expect(cards[0].textContent).toContain('已保留核心架构与待办清单。')

    // 2. Active manual compact shows live phase, focus instruction, calm >120s subtext, and NO slow-start / 90s stuck / process chrome
    expect(cards[1].textContent).toContain('正在压缩上下文')
    expect(cards[1].textContent).toContain('聚焦要求：保留接口清单')
    expect(cards[1].textContent).toContain('正在连接并恢复会话上下文…')
    expect(cards[1].textContent).toContain('上下文体量较大，仍在后台整理中')
    expect(cards[1].textContent).not.toContain('查看执行记录')
    expect(host.querySelector('[data-anti-live-wait-banner]')).toBeNull()
    expect(host.querySelector('[data-anti-force-stop-bar]')).toBeNull()

    // 3. Context ring reflects active compacting state and composer disables steer copy while allowing queue
    expect(host.querySelector('[data-anti-context-compacting="true"]')).not.toBeNull()
    const textarea = host.querySelector<HTMLTextAreaElement>('textarea')!
    expect(textarea.placeholder).toContain('上下文压缩中')
    expect(textarea.placeholder).not.toContain('Ctrl+Enter')

    // 4. Inline stop button cancels active compaction
    const stopBtn = cards[1].querySelector<HTMLButtonElement>('[data-anti-compact-stop]')!
    await act(async () => { stopBtn.click() })
    expect(cancelledIds).toEqual([activeManualCompact.id])

    // 5. Failed manual compact exposes inline retry button when idle
    runsState = [failedManualCompact]
    await act(async () => { await cache.invalidateQueries() })
    await vi.waitFor(async () => {
      await flush()
      expect(host.querySelector('[data-anti-compact-retry]')).not.toBeNull()
    })
    expect(host.querySelector('[data-anti-compact-card="manual"]')?.textContent).toContain('上游网络波动')
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})

it('renders working subagent capsule cleanly without 已静默 and suppresses 90s false stuck banner while subagent activity advances', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  let nowMs = 1_765_700_000_000
  vi.spyOn(Date, 'now').mockImplementation(() => nowMs)
  const originalHidden = Object.getOwnPropertyDescriptor(document, 'visibilityState')
  let visState: DocumentVisibilityState = 'visible'
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visState })

  const session: Record<string, unknown> = {
    id: 's-sub-active-calm',
    project: 'demo',
    title: '活跃子代理防误报测试',
    workspace: 'D:/demo',
    updated_at: '2026-12-14T07:00:00Z',
    model: 'gemini-4-neon',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'full-access',
    acp_connected: true,
    background_watching: false,
    subagent_state: 'working',
    subagent_count: 1,
    active_subagents: [
      {
        conversation_id: 'sub-active-1',
        role: 'Physics Auditor',
        type_name: 'self',
        state: 'working',
        latest_activity: '执行测试',
        last_activity_at: nowMs / 1000 - 12,
      },
    ],
    engine: 'anti',
  }
  const activeRun = {
    id: 'run-sub-calm-1',
    session_id: 's-sub-active-calm',
    operation: 'op-sub-calm',
    prompt: '并行检查所有回归用例',
    status: 'running',
    model: 'gemini-4-neon',
    effort: 'high',
    mode: 'accept-edits',
    permission_mode: 'full-access',
    started_at: new Date(nowMs - 5000).toISOString(),
  }
  const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const path = new URL(url, 'http://localhost').pathname
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认', has_credentials: true, auth_state: 'authenticated' }] })
    if (path === '/api/anti/workers') return reply({ items: [] })
    if (path === '/api/anti/commands') return reply({ items: [] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-neon', display_name: 'Gemini 4 Neon', efforts: ['high'], default_effort: 'high' }] })
    if (path === '/api/anti/models/config') return reply({ orchestrator_presets: [], hidden_models: [] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs/window`) {
      return reply({ total: 1, start: 0, end: 1, has_more_before: false, has_more_after: false, runs: [activeRun], outline: [] })
    }
    if (path === `/api/anti/sessions/${session.id}/runs`) return reply([activeRun])
    if (path === `/api/anti/sessions/${session.id}/runs/${activeRun.id}`) return reply(activeRun)
    if (path.startsWith(`/api/anti/sessions/${session.id}/runs/${activeRun.id}/events`)) return reply([])
    if (path === `/api/anti/sessions/${session.id}/queue`) return reply({ items: [], paused: false, pause_reason: null })
    if (path.startsWith('/api/file-transfer')) return reply([])
    return reply({})
  }))

  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, refetchOnWindowFocus: false } } })
  const host = document.createElement('div')
  document.body.append(host)
  const root = createRoot(host)
  const flush = () => act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })

  try {
    await act(async () => root.render(<QueryClientProvider client={cache}><AntiChat /></QueryClientProvider>))
    await vi.waitFor(async () => {
      await flush()
      const pill = host.querySelector<HTMLButtonElement>('[data-anti-subagent-pill]')
      expect(pill).not.toBeNull()
      expect(pill?.textContent).toContain('子代理 1')
      expect(pill?.textContent).toContain('执行测试')
      expect(pill?.textContent).not.toContain('已静默')
      expect(host.querySelector('[data-anti-force-stop-bar]')).toBeNull()
    })

    // Advance 105s (past normal 90s SILENT_STUCK_SECONDS) while subagent last_activity_at stays fresh;
    // neither 90s recovery alarm nor "已静默" capsule appears.
    nowMs += 105_000
    session.active_subagents = [
      {
        conversation_id: 'sub-active-1',
        role: 'Physics Auditor',
        type_name: 'self',
        state: 'working',
        latest_activity: '执行测试',
        last_activity_at: nowMs / 1000 - 10,
      },
    ]
    await act(async () => { await cache.invalidateQueries({ queryKey: ['anti', 'sessions'] }) })
    await act(async () => {
      visState = 'hidden'
      document.dispatchEvent(new Event('visibilitychange'))
      visState = 'visible'
      document.dispatchEvent(new Event('visibilitychange'))
    })
    await flush()
    expect(host.querySelector('[data-anti-force-stop-bar]')).toBeNull()
    expect(host.querySelector('[data-anti-subagent-pill]')?.textContent).not.toContain('已静默')
  } finally {
    if (originalHidden) Object.defineProperty(document, 'visibilityState', originalHidden)
    else delete (document as { visibilityState?: DocumentVisibilityState }).visibilityState
    vi.restoreAllMocks()
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})
