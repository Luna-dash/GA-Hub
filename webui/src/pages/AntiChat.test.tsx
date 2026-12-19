// @vitest-environment jsdom
import { installAntiChatTestReset } from './antiChatTestSetup'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { focusManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import AntiChat from './AntiChat'
import { dialog } from '@/stores/dialogStore'
import { useToastStore } from '@/stores/toastStore'

installAntiChatTestReset()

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
    expect(host.querySelector('[role=group][aria-label="Agy 状态"]')?.contains(usageButton)).toBe(false)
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
