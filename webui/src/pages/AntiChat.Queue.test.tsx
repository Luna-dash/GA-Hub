// @vitest-environment jsdom
import { installAntiChatTestReset } from './antiChatTestSetup'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import AntiChat from './AntiChat'
import { AntiAccountUsageButton } from '@/components/AntiAccountUsageButton'
import { useToastStore } from '@/stores/toastStore'

installAntiChatTestReset()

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

it('wires slash commands, ACP session reset, run usage footer, interaction questions, and code login', async () => {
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
        estimated_cost_7d_usd: 0.42,
      }])
    }
    if (path === '/api/anti/stats?today=true') {
      return reply({
        window_hours: 24, total_runs: 2, success_runs: 2, failed_runs: 0,
        rate_limited_runs: 0, total_tokens: 150, cache_hit_ratio: 0.5, estimated_cost_usd: 0.12,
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
