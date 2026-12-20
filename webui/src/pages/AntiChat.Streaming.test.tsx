// @vitest-environment jsdom
import { installAntiChatTestReset } from './antiChatTestSetup'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import AntiChat from './AntiChat'
import { AntiTaskProgress, type AntiEvent } from './AntiTaskProgress'

installAntiChatTestReset()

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

it('keeps process outputs expanded inline for cancelled turns with partial answers and falls back to run events when persisted output is empty', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  class FakeEventSource {
    onopen: (() => void) | null = null
    onmessage: ((event: MessageEvent<string>) => void) | null = null
    onerror: (() => void) | null = null
    listeners = new Map<string, Set<(event: MessageEvent<string>) => void>>()
    addEventListener(type: string, listener: (event: MessageEvent<string>) => void) {
      if (!this.listeners.has(type)) this.listeners.set(type, new Set())
      this.listeners.get(type)!.add(listener)
    }
    removeEventListener(type: string, listener: (event: MessageEvent<string>) => void) {
      this.listeners.get(type)?.delete(listener)
    }
    emit(type: string, payload: unknown) {
      const event = { data: JSON.stringify(payload) } as MessageEvent<string>
      this.listeners.get(type)?.forEach(fn => fn(event))
    }
    close() {}
    constructor() {
      activeSource = this
    }
  }
  let activeSource: FakeEventSource | null = null
  vi.stubGlobal('EventSource', FakeEventSource)

  const session = {
    id: 's-cancel-progress',
    title: 'Cancelled Progress',
    project: 'demo',
    workspace: 'D:/demo',
    has_conversation: true,
    task_steps: [{ title: '步骤一', status: 'in_progress' }],
    task_focus: null,
  }
  const cancelledBoth = {
    id: 'r-cancel-both',
    operation: 'op-cancel-both',
    prompt: '同时有过程输出和半截回复',
    status: 'cancelled',
    progress_messages: ['阶段一：读取文件完成', '阶段二：定位根因'],
    answer: '正在输出解决方案的半截正文…',
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    attachments: [],
  }
  const cancelledEventsOnly = {
    id: 'r-cancel-events',
    operation: 'op-cancel-events',
    prompt: '强杀后仅剩 run_events 的历史中断任务',
    status: 'cancelled',
    progress_messages: [],
    answer: null,
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    attachments: [],
  }
  let liveRun: Record<string, unknown> = {
    id: 'r-live-cancel',
    operation: 'op-live-cancel',
    prompt: '运行中被中止的任务',
    status: 'running',
    progress_messages: [],
    answer: null,
    mode: 'accept-edits',
    permission_mode: 'auto-accept-edits',
    attachments: [],
  }

  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const path = new URL(input, 'http://localhost').pathname
    const reply = (data: unknown) => ({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(data)) })
    if (path === '/api/projects') return reply({ items: [{ name: 'demo', display_name: 'Demo', path: 'D:/demo', dangling: false }] })
    if (path === '/api/anti/status') return reply({ state: 'ready', managed: true, agy_available: true, auth_state: 'authenticated' })
    if (path === '/api/anti/profiles') return reply({ active: 'default', profiles: [{ id: 'default', name: '系统默认' }] })
    if (path === '/api/anti/models') return reply({ items: [{ id: 'gemini-4-hydrogen-high', display_name: 'Gemini 4 Hydrogen (High)' }] })
    if (path === '/api/anti/sessions') return reply([session])
    if (path === `/api/anti/sessions/${session.id}/runs`) return reply([cancelledBoth, cancelledEventsOnly, liveRun])
    if (path === `/api/anti/sessions/${session.id}/runs/r-live-cancel`) return reply(liveRun)
    if (path === `/api/anti/sessions/${session.id}/runs/r-live-cancel/events`) {
      return reply([
        { seq: 1, type: 'message.delta', text: '运行中过程片段', step: { index: 0, kind: 'agent_response', state: 'ACTIVE' } },
        { seq: 2, type: 'step.update', step: { index: 1, kind: 'tool_call', tool: 'view_file', state: 'DONE' } },
        { seq: 3, type: 'steps.update', steps: [{ title: '步骤一', status: 'in_progress' }], focus: null },
        { seq: 4, type: 'message.delta', text: '中止前刚写出的半句', step: { index: 2, kind: 'agent_response', state: 'ACTIVE' } },
      ])
    }
    if (path === `/api/anti/sessions/${session.id}/runs/r-cancel-events/events`) {
      return reply([
        { seq: 1, type: 'message.delta', text: '回退恢复的过程输出一', step: { index: 0, kind: 'agent_response', state: 'ACTIVE' } },
        { seq: 2, type: 'step.update', step: { index: 1, kind: 'tool_call', tool: 'view_file', state: 'DONE', detail: 'README.md' } },
        { seq: 3, type: 'message.delta', text: '回退恢复的半截正文', step: { index: 2, kind: 'agent_response', state: 'ACTIVE' } },
      ])
    }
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
      expect(host.querySelectorAll('[data-anti-turn]')).toHaveLength(3)
      expect(activeSource).not.toBeNull()
    })

    // Turn 0: cancelled with BOTH non-empty progress_messages AND non-empty partial answer -> keeps progress inline.
    const turn0 = host.querySelector('[data-anti-turn="0"]')!
    expect(turn0.querySelector('[data-anti-progress-toggle]')).toBeNull()
    expect(turn0.querySelector('section[data-anti-progress-outputs]')?.textContent).toContain('阶段一：读取文件完成')
    expect(turn0.querySelector('section[data-anti-progress-outputs]')?.textContent).toContain('阶段二：定位根因')
    expect(turn0.querySelector('[data-anti-final-answer]')?.textContent).toContain('正在输出解决方案的半截正文…')
    expect(turn0.querySelector('[data-final-conclusion-divider]')).toBeNull()
    expect(turn0.querySelector('[data-anti-process-panel]')).toBeNull()
    expect(turn0.textContent).toContain('任务中止')

    // Turn 1: reloaded cancelled run with empty persisted fields recovers outputs from /events while keeping 执行记录 collapsed.
    const turn1 = host.querySelector('[data-anti-turn="1"]')!
    await vi.waitFor(async () => {
      await flush()
      expect(turn1.querySelector('section[data-anti-progress-outputs]')?.textContent).toContain('回退恢复的过程输出一')
    })
    expect(turn1.querySelector('[data-anti-progress-toggle]')).toBeNull()
    expect(turn1.querySelector('[data-anti-final-answer]')?.textContent).toContain('回退恢复的半截正文')
    expect(turn1.querySelector('[data-final-conclusion-divider]')).toBeNull()
    expect(turn1.querySelector('[data-anti-process-panel]')).toBeNull()
    expect(turn1.querySelector('[data-anti-process-toggle]')?.getAttribute('aria-expanded')).toBe('false')

    // Turn 2: live running turn -> emits progress + partial -> cancelled with both persisted -> stays expanded, checklist collapses.
    const turn2 = host.querySelector('[data-anti-turn="2"]')!
    await act(async () => {
      activeSource!.onopen?.()
      activeSource!.emit('message.delta', { seq: 1, type: 'message.delta', text: '运行中过程片段', step: { index: 0, kind: 'agent_response', state: 'ACTIVE' } })
      activeSource!.emit('step.update', { seq: 2, type: 'step.update', step: { index: 1, kind: 'tool_call', tool: 'view_file', state: 'DONE' } })
      activeSource!.emit('steps.update', { seq: 3, type: 'steps.update', steps: [{ title: '步骤一', status: 'in_progress' }], focus: null })
      activeSource!.emit('message.delta', { seq: 4, type: 'message.delta', text: '中止前刚写出的半句', step: { index: 2, kind: 'agent_response', state: 'ACTIVE' } })
    })
    await vi.waitFor(() => {
      expect(turn2.querySelector('section[data-anti-progress-outputs]')?.textContent).toContain('运行中过程片段')
    })

    liveRun = {
      ...liveRun,
      status: 'cancelled',
      progress_messages: ['运行中过程片段'],
      answer: '中止前刚写出的半句',
    }
    await act(async () => {
      activeSource!.onerror?.()
    })
    await vi.waitFor(async () => {
      await flush()
      expect(turn2.textContent).toContain('任务中止')
      expect(turn2.querySelector('[data-anti-progress-toggle]')).toBeNull()
      expect(turn2.querySelector('section[data-anti-progress-outputs]')?.textContent).toContain('运行中过程片段')
      expect(turn2.querySelector('[data-anti-final-answer]')?.textContent).toContain('中止前刚写出的半句')
      expect(turn2.querySelector('[data-final-conclusion-divider]')).toBeNull()
      expect(turn2.querySelector('[data-anti-process-panel]')).toBeNull()
      expect(turn2.querySelector('[data-anti-checklist-toggle]')?.getAttribute('aria-expanded')).toBe('false')
    })
  } finally {
    await act(async () => root.unmount())
    cache.clear()
    host.remove()
    vi.unstubAllGlobals()
  }
})
