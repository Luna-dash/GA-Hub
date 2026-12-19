// @vitest-environment jsdom
import { installAntiChatTestReset } from './antiChatTestSetup'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import AntiChat from './AntiChat'
import { AntiAccountUsageButton } from '@/components/AntiAccountUsageButton'
import { dialog } from '@/stores/dialogStore'

installAntiChatTestReset()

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

it.each([
  { status: 429, detail: '当前账号处于风控冷却期（剩余 45 秒）' },
  { status: 403, detail: { code: 'agy_quota_exhausted', detail: '当前账号额度耗尽' } },
  { status: 503, detail: { code: 'agy_rate_limited', detail: '请求过于频繁' } },
])('offers account switch on quota or cooldown ($status)', async ({ status: errorStatus, detail }) => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: `s-${errorStatus}`, title: 'Cooldown test', project: 'demo', workspace: 'D:/demo' }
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
    if (path === `/api/anti/sessions/${session.id}/runs` && !init?.body) return reply([])
    if (path === `/api/anti/sessions/${session.id}/runs` && init?.method === 'POST') {
      return reply({ detail }, errorStatus)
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
    await vi.waitFor(async () => {
      await flush()
      expect(host.textContent).toContain('切换可用账号')
    })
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
