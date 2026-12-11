// @vitest-environment jsdom

import { act, useState } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AntiTaskProgress, deriveLiveWaitState, type AntiEvent } from './AntiTaskProgress'

;(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true

class FakeEventSource {
  static instances: FakeEventSource[] = []
  url: string
  closed = false
  onopen: (() => void) | null = null
  onmessage: ((event: MessageEvent<string>) => void) | null = null
  onerror: (() => void) | null = null
  private listeners = new Map<string, EventListener[]>()

  constructor(url: string) {
    this.url = url
    FakeEventSource.instances.push(this)
  }

  addEventListener(type: string, listener: EventListener) {
    const list = this.listeners.get(type) ?? []
    list.push(listener)
    this.listeners.set(type, list)
  }

  emit(type: string, data: unknown) {
    const event = new MessageEvent(type, { data: JSON.stringify(data) })
    for (const listener of this.listeners.get(type) ?? []) {
      listener(event)
    }
  }

  close() {
    this.closed = true
  }
}

describe('AntiTaskProgress SSE stability', () => {
  let host: HTMLDivElement
  let root: Root
  let client: QueryClient
  const originalEventSource = globalThis.EventSource

  beforeEach(() => {
    FakeEventSource.instances = []
    ;(globalThis as unknown as { EventSource: typeof FakeEventSource }).EventSource = FakeEventSource
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    host = document.createElement('div')
    document.body.appendChild(host)
    root = createRoot(host)
  })

  afterEach(() => {
    act(() => root.unmount())
    host.remove()
    client.clear()
    globalThis.EventSource = originalEventSource
  })

  it('keeps a single EventSource across parent re-renders with inline callbacks and calls the latest handler', async () => {
    const approvals: number[] = []
    let bumpParent!: () => void

    function Parent() {
      const [tick, setTick] = useState(0)
      bumpParent = () => setTick((v) => v + 1)
      return (
        <AntiTaskProgress
          active
          runKey="sid-1/run-1"
          streamUrl="/api/anti/sessions/sid-1/runs/run-1/events/stream"
          loadEvents={() => Promise.resolve([])}
          onEventsChanged={() => { /* fresh inline fn each render */ void tick }}
          onApprovalRequested={() => { approvals.push(tick) }}
        >
          {(partial) => <output>{partial}</output>}
        </AntiTaskProgress>
      )
    }

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <Parent />
        </QueryClientProvider>,
      )
    })

    expect(FakeEventSource.instances).toHaveLength(1)
    const source = FakeEventSource.instances[0]
    act(() => {
      source.onopen?.()
      source.emit('message.delta', { seq: 1, type: 'message.delta', text: '流式片段A' })
    })
    expect(host.querySelector('output')?.textContent).toBe('流式片段A')

    // Re-rendering Parent multiple times (e.g. typing/scrolling/polling) must NOT close or reset SSE!
    act(() => {
      bumpParent()
      bumpParent()
    })
    expect(FakeEventSource.instances).toHaveLength(1)
    expect(source.closed).toBe(false)
    expect(host.querySelector('output')?.textContent).toBe('流式片段A')

    act(() => {
      source.emit('approval.requested', { seq: 0, type: 'approval.requested' })
    })
    expect(approvals).toEqual([2])
  })

  it('hides step diffs, tightens thought paragraphs, and deduplicates redundant file-action details', async () => {
    const events: AntiEvent[] = [
      { seq: 1, type: 'step.update', step: { index: 1, kind: 'thought', state: 'DONE', text_delta: '第一段\n\n\n第二段' } },
      {
        seq: 2,
        type: 'step.update',
        step: {
          index: 2,
          kind: 'tool_call',
          tool: 'Edit D:\\demo\\app.tsx',
          state: 'DONE',
          detail: 'D:\\demo\\app.tsx',
          diff: '--- a/app.tsx\n+++ b/app.tsx\n@@ -1 +1 @@\n-old line\n+new line',
        },
      },
      {
        seq: 3,
        type: 'step.update',
        step: {
          index: 3,
          kind: 'tool_call',
          tool: 'Edit app.tsx',
          state: 'DONE',
          detail: 'D:\\demo\\app.tsx',
        },
      },
      {
        seq: 4,
        type: 'step.update',
        step: {
          index: 4,
          kind: 'tool_call',
          tool: 'replace_file_content',
          state: 'DONE',
          detail: 'D:/demo/other.ts',
        },
      },
      {
        seq: 5,
        type: 'step.update',
        step: {
          index: 5,
          kind: 'tool_call',
          tool: 'run_command',
          state: 'DONE',
          command: 'npm test',
          output: 'all passed',
        },
      },
    ]

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active={false}
            runKey="sid-1/run-clean"
            loadEvents={() => Promise.resolve(events)}
            onEventsChanged={() => {}}
          >
            {() => <div data-testid="reply">完成</div>}
          </AntiTaskProgress>
        </QueryClientProvider>,
      )
    })

    const details = host.querySelector('details')!
    await act(async () => {
      details.open = true
      details.dispatchEvent(new Event('toggle'))
    })
    await vi.waitFor(() => {
      expect(host.querySelectorAll('ol li')).toHaveLength(5)
    })

    expect(host.textContent).not.toContain('-old line')
    expect(host.textContent).not.toContain('+new line')
    expect(host.textContent).not.toContain('@@ -1 +1 @@')

    const thoughtDesc = host.querySelector('[data-step-description]')!
    expect(thoughtDesc.className).toContain('space-y-1')
    expect(thoughtDesc.className).toContain('leading-snug')
    const paragraphs = thoughtDesc.querySelectorAll('p')
    expect(paragraphs).toHaveLength(2)
    expect(paragraphs[0].textContent).toBe('第一段')
    expect(paragraphs[1].textContent).toBe('第二段')

    const detailRows = host.querySelectorAll('[data-step-detail]')
    expect(detailRows).toHaveLength(1)
    expect(detailRows[0].textContent).toBe('D:/demo/other.ts')

    const steps = host.querySelectorAll('ol li')
    expect(steps[1].querySelector('span')?.getAttribute('title')).toBe('D:\\demo\\app.tsx')
    expect(steps[2].querySelector('span')?.getAttribute('title')).toBe('D:\\demo\\app.tsx')

    // Non-command steps do not show a triangle toggle; command/output box stays collapsed by default.
    expect(steps[1].querySelector('[data-step-code-toggle]')).toBeNull()
    const codeToggle = steps[4].querySelector<HTMLButtonElement>('[data-step-code-toggle]')!
    expect(codeToggle).not.toBeNull()
    expect(codeToggle.getAttribute('aria-expanded')).toBe('false')
    expect(host.querySelector('[data-step-command]')).toBeNull()
    expect(host.textContent).not.toContain('npm test')
    expect(host.textContent).not.toContain('all passed')

    await act(async () => { codeToggle.click() })
    expect(codeToggle.getAttribute('aria-expanded')).toBe('true')
    expect(host.querySelector('[data-step-command]')?.textContent).toBe('npm test')
    expect(host.textContent).toContain('all passed')

    await act(async () => { codeToggle.click() })
    expect(codeToggle.getAttribute('aria-expanded')).toBe('false')
    expect(host.querySelector('[data-step-command]')).toBeNull()
    expect(host.textContent).not.toContain('all passed')
  })

  it('splits live message.delta segments into progressMessages and trailing partial without demoting on late tool updates', async () => {
    const events: AntiEvent[] = [
      { seq: 1, type: 'message.delta', text: '第一段阶段说明', step: { index: 0, kind: 'agent_response', state: 'ACTIVE' } },
      { seq: 2, type: 'step.update', step: { index: 1, kind: 'tool_call', tool: 'view_file', state: 'ACTIVE' } },
      { seq: 3, type: 'message.delta', text: '第二段', step: { index: 2, kind: 'agent_response', state: 'ACTIVE' } },
      { seq: 4, type: 'message.delta', text: '阶段输出', step: { index: 2, kind: 'agent_response', state: 'ACTIVE' } },
      { seq: 5, type: 'step.update', step: { index: 3, kind: 'thought', state: 'ACTIVE', text_delta: '整理思路' } },
      { seq: 6, type: 'message.delta', text: '最终结论正文', step: { index: 4, kind: 'agent_response', state: 'ACTIVE' } },
      { seq: 7, type: 'step.update', step: { index: 1, kind: 'tool_call', state: 'DONE' } },
    ]

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active
            runKey="sid-1/run-split"
            loadEvents={() => Promise.resolve(events)}
            onEventsChanged={() => {}}
          >
            {(partial, progressMessages) => (
              <div>
                <ul data-testid="progress">{progressMessages.map((msg, i) => <li key={i}>{msg}</li>)}</ul>
                <div data-testid="final">{partial}</div>
              </div>
            )}
          </AntiTaskProgress>
        </QueryClientProvider>,
      )
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="final"]')?.textContent).toBe('最终结论正文')
    })
    const items = [...host.querySelectorAll('[data-testid="progress"] li')].map(el => el.textContent)
    expect(items).toEqual(['第一段阶段说明', '第二段阶段输出'])
  })

  it('promotes prior reply segment into progressMessages when steps.update or a newer response segment arrives', async () => {
    const events: AntiEvent[] = [
      { seq: 1, type: 'message.delta', text: '正在更新清单收尾…', step: { index: 0, kind: 'agent_response', state: 'ACTIVE' } },
      { seq: 2, type: 'step.update', step: { index: 0, kind: 'agent_response', state: 'DONE' } },
      { seq: 3, type: 'steps.update', steps: [{ title: '全部完成', status: 'done' }], focus: null },
      { seq: 4, type: 'message.delta', text: '最终结论正文', step: { index: 1, kind: 'agent_response', state: 'ACTIVE' } },
    ]

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active
            runKey="sid-1/run-split-checklist"
            loadEvents={() => Promise.resolve(events)}
            onEventsChanged={() => {}}
          >
            {(partial, progressMessages) => (
              <div>
                <ul data-testid="progress">{progressMessages.map((msg, i) => <li key={i}>{msg}</li>)}</ul>
                <div data-testid="final">{partial}</div>
              </div>
            )}
          </AntiTaskProgress>
        </QueryClientProvider>,
      )
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="final"]')?.textContent).toBe('最终结论正文')
    })
    const items = [...host.querySelectorAll('[data-testid="progress"] li')].map(el => el.textContent)
    expect(items).toEqual(['正在更新清单收尾…'])
  })

  it('keeps trailing reply intact in partial when steps.update arrives after final delta with no subsequent text', async () => {
    const events: AntiEvent[] = [
      { seq: 1, type: 'message.delta', text: '最终结论正文', step: { index: 0, kind: 'agent_response', state: 'ACTIVE' } },
      { seq: 2, type: 'step.update', step: { index: 0, kind: 'agent_response', state: 'DONE' } },
      { seq: 3, type: 'steps.update', steps: [{ title: '全部完成', status: 'done' }], focus: null },
    ]

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active
            runKey="sid-1/run-keep-trailing-after-steps"
            loadEvents={() => Promise.resolve(events)}
            onEventsChanged={() => {}}
          >
            {(partial, progressMessages) => (
              <div>
                <ul data-testid="progress">{progressMessages.map((msg, i) => <li key={i}>{msg}</li>)}</ul>
                <div data-testid="final">{partial}</div>
              </div>
            )}
          </AntiTaskProgress>
        </QueryClientProvider>,
      )
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="final"]')?.textContent).toBe('最终结论正文')
    })
    expect(host.querySelectorAll('[data-testid="progress"] li')).toHaveLength(0)
  })

  it('splits pre-steer output on user_steer and flags active terminal output as streaming', async () => {
    const events: AntiEvent[] = [
      { seq: 1, type: 'message.delta', text: '纠偏前汇报', step: { index: 0, kind: 'agent_response', state: 'ACTIVE' } },
      { seq: 2, type: 'step.update', step: { index: 1, kind: 'user_steer', state: 'DONE', tool: 'user_steer', detail: '请只改 backend', text_delta: '请只改 backend' } },
      { seq: 3, type: 'step.update', step: { index: 2, kind: 'tool_call', tool: 'run_command', state: 'ACTIVE', command: 'pytest', output: 'line1\nline2\n' } },
      { seq: 4, type: 'message.delta', text: '纠偏后结论', step: { index: 3, kind: 'agent_response', state: 'ACTIVE' } },
    ]

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active
            runKey="sid-1/run-steer"
            loadEvents={() => Promise.resolve(events)}
            onEventsChanged={() => {}}
          >
            {(partial, progressMessages) => (
              <div>
                <ul data-testid="progress">{progressMessages.map((msg, i) => <li key={i}>{msg}</li>)}</ul>
                <div data-testid="final">{partial}</div>
              </div>
            )}
          </AntiTaskProgress>
        </QueryClientProvider>,
      )
    })

    const details = host.querySelector('details')!
    await act(async () => {
      details.open = true
      details.dispatchEvent(new Event('toggle'))
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="final"]')?.textContent).toBe('纠偏后结论')
    })
    expect([...host.querySelectorAll('[data-testid="progress"] li')].map(el => el.textContent)).toEqual(['纠偏前汇报'])
    const steerItem = host.querySelector('li[data-step-kind="user_steer"]')
    expect(steerItem?.textContent).toContain('运行中插话纠偏')
    expect(steerItem?.textContent).toContain('请只改 backend')
    expect(host.textContent).toContain('实时输出')
    expect(host.querySelector('[data-live-terminal-output]')).toBeNull()

    const codeToggle = host.querySelector<HTMLButtonElement>('[data-step-code-toggle]')!
    await act(async () => { codeToggle.click() })
    expect(host.querySelector('[data-live-terminal-output="streaming"]')?.textContent).toContain('line2')
  })

  it('displays image_path cleanly without duplicating identical detail', async () => {
    const events: AntiEvent[] = [
      {
        seq: 1,
        type: 'step.update',
        step: {
          index: 0,
          kind: 'tool_call',
          tool: 'generate_image',
          state: 'DONE',
          detail: 'D:/work/preview.png',
          image_path: 'D:/work/preview.png',
        },
      },
    ]

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active={false}
            runKey="sid-1/run-img"
            loadEvents={() => Promise.resolve(events)}
            onEventsChanged={() => {}}
          >
            {() => null}
          </AntiTaskProgress>
        </QueryClientProvider>,
      )
    })

    const details = host.querySelector('details')!
    await act(async () => {
      details.open = true
      details.dispatchEvent(new Event('toggle'))
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-step-image-path]')?.textContent).toBe('图片路径：D:/work/preview.png')
    })
    expect(host.querySelector('[data-step-detail]')).toBeNull()
  })

  it('keeps the process toggle label shrink-0 and nowrap even when active tool text is very long', async () => {
    const events: AntiEvent[] = [
      {
        seq: 1,
        type: 'step.update',
        step: {
          index: 0,
          kind: 'tool_call',
          tool: 'Reading a very long file path /some/deeply/nested/directory/structure/file_name_that_exceeds_row_width.tsx',
          state: 'ACTIVE',
        },
      },
    ]

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active
            runKey="sid-1/run-long-tool"
            loadEvents={() => Promise.resolve(events)}
            onEventsChanged={() => {}}
          >
            {() => null}
          </AntiTaskProgress>
        </QueryClientProvider>,
      )
    })

    await vi.waitFor(() => {
      expect(host.querySelector('summary')?.textContent).toContain('Reading a very long file path')
    })
    const toggleSpan = [...host.querySelectorAll('summary > span')].find(el =>
      el.textContent === '查看执行记录' || el.textContent === '收起执行记录',
    )
    expect(toggleSpan?.className).toContain('shrink-0')
    expect(toggleSpan?.className).toContain('whitespace-nowrap')
  })

  it('surfaces active wait status outside details and clears it as soon as waiting ends', async () => {
    const stream = new FakeEventSource('/api/anti/sessions/sid-1/runs/run-wait/events/stream')
    void stream
    FakeEventSource.instances = []

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active
            runKey="sid-1/run-wait"
            streamUrl="/api/anti/sessions/sid-1/runs/run-wait/events/stream"
            loadEvents={() => Promise.resolve([])}
            onEventsChanged={() => {}}
          >
            {(partial, _progressMessages, liveWait) => (
              <div>
                {liveWait && (
                  <div data-testid="outside-wait">
                    {liveWait.title}:{liveWait.detail}:{liveWait.waitUntilMs ?? 'none'}
                  </div>
                )}
                <div data-testid="reply">{partial}</div>
              </div>
            )}
          </AntiTaskProgress>
        </QueryClientProvider>,
      )
    })

    const source = FakeEventSource.instances[0]
    const deadlineSec = Math.floor(Date.now() / 1000) + 120
    act(() => {
      source.onopen?.()
      source.emit('step.update', {
        seq: 1,
        type: 'step.update',
        step: {
          index: 0,
          kind: 'tool_call',
          tool: 'agy_wait',
          state: 'ACTIVE',
          detail: '正在等待定时检查唤醒（预计剩余约 120s）',
          wait_kind: 'schedule',
          wait_until: deadlineSec,
        },
      })
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="outside-wait"]')?.textContent).toContain('定时唤醒等待')
    })
    expect(host.querySelector('[data-testid="outside-wait"]')?.textContent).toContain(String(deadlineSec * 1000))
    // Synthetic agy_wait does not pollute the collapsed step count / step list.
    expect(host.querySelector('summary')?.textContent).toContain('定时唤醒等待')
    expect(host.querySelector('ol li')).toBeNull()

    // Once agy_wait closes (`DONE`) and reply text streams, the wait display vanishes cleanly.
    act(() => {
      source.emit('step.update', {
        seq: 2,
        type: 'step.update',
        step: { index: 0, kind: 'tool_call', tool: 'agy_wait', state: 'DONE', detail: '继续执行' },
      })
      source.emit('message.delta', {
        seq: 3,
        type: 'message.delta',
        text: '定时检查已完成，继续执行。',
        step: { index: 1, kind: 'agent_response', state: 'ACTIVE' },
      })
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="outside-wait"]')).toBeNull()
      expect(host.querySelector('[data-testid="reply"]')?.textContent).toBe('定时检查已完成，继续执行。')
    })
  })

  it('keeps tool/command wait banners hidden below 60s while preserving summary and healthyWaitState, then promotes at 60s', async () => {
    vi.useFakeTimers()
    try {
      FakeEventSource.instances = []
      const reportedRawWaits: Array<string | null> = []

      await act(async () => {
        root.render(
          <QueryClientProvider client={client}>
            <AntiTaskProgress
              active
              runKey="sid-1/run-tool-threshold"
              streamUrl="/api/anti/sessions/sid-1/runs/run-tool-threshold/events/stream"
              loadEvents={() => Promise.resolve([])}
              onEventsChanged={() => {}}
              onWaitStateChange={(w) => reportedRawWaits.push(w ? `${w.source}:${w.kind}` : null)}
            >
              {(partial, _progressMessages, liveWait) => (
                <div>
                  {liveWait && <div data-testid="outside-wait">{liveWait.title}</div>}
                  <div data-testid="reply">{partial}</div>
                </div>
              )}
            </AntiTaskProgress>
          </QueryClientProvider>,
        )
        await Promise.resolve()
      })

      const source = FakeEventSource.instances[0]
      await act(async () => {
        source.onopen?.()
        source.emit('step.update', {
          seq: 1,
          type: 'step.update',
          step: {
            index: 0,
            kind: 'tool_call',
            tool: 'run_command',
            state: 'ACTIVE',
            command: 'npm test',
          },
        })
        await vi.advanceTimersByTimeAsync(100)
      })

      // Folded summary and raw healthyWaitState update immediately, while foreground banner stays hidden.
      expect(host.querySelector('summary')?.textContent).toContain('运行命令')
      expect(reportedRawWaits.at(-1)).toBe('tool:tool')
      expect(host.querySelector('[data-testid="outside-wait"]')).toBeNull()

      // Streaming terminal output updates on the same step must NOT reset the 60s threshold timer.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000)
        source.emit('step.update', {
          seq: 2,
          type: 'step.update',
          step: {
            index: 0,
            kind: 'tool_call',
            tool: 'run_command',
            state: 'ACTIVE',
            command: 'npm test',
            output: 'still running...',
          },
        })
        await vi.advanceTimersByTimeAsync(29_500)
      })
      expect(host.querySelector('[data-testid="outside-wait"]')).toBeNull()

      // Reaching continuous 60s promotes the tool wait banner to foreground.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_000)
      })
      expect(host.querySelector('[data-testid="outside-wait"]')?.textContent).toBe('正在执行命令')

      // Switching directly to a new subagent step resets the foreground dwell threshold.
      await act(async () => {
        source.emit('step.update', {
          seq: 3,
          type: 'step.update',
          step: { index: 0, kind: 'tool_call', tool: 'run_command', state: 'DONE', command: 'npm test' },
        })
        source.emit('step.update', {
          seq: 4,
          type: 'step.update',
          step: { index: 1, kind: 'tool_call', tool: 'invoke_subagent', state: 'ACTIVE' },
        })
        await vi.advanceTimersByTimeAsync(100)
      })
      expect(host.querySelector('summary')?.textContent).toContain('子智能体')
      expect(host.querySelector('[data-testid="outside-wait"]')).toBeNull()

      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_500)
      })
      expect(host.querySelector('[data-testid="outside-wait"]')?.textContent).toBe('等待子智能体返回')

      // Completing the step clears the banner immediately.
      await act(async () => {
        source.emit('step.update', {
          seq: 5,
          type: 'step.update',
          step: { index: 1, kind: 'tool_call', tool: 'invoke_subagent', state: 'DONE' },
        })
        await vi.advanceTimersByTimeAsync(100)
      })
      expect(host.querySelector('[data-testid="outside-wait"]')).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not demote trailing agent reply into progressMessages when agy_wait heartbeat arrives', async () => {
    const events: AntiEvent[] = [
      { seq: 1, type: 'message.delta', text: '这是最终回答', step: { index: 0, kind: 'agent_response', state: 'ACTIVE' } },
      { seq: 2, type: 'step.update', step: { index: 1, kind: 'tool_call', tool: 'agy_wait', state: 'ACTIVE', detail: '后台任务运行中' } },
    ]

    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active
            runKey="sid-1/run-agy-wait-keep"
            loadEvents={() => Promise.resolve(events)}
            onEventsChanged={() => {}}
          >
            {(partial, progressMessages) => (
              <div>
                <ul data-testid="progress">{progressMessages.map((msg, i) => <li key={i}>{msg}</li>)}</ul>
                <div data-testid="partial">{partial}</div>
              </div>
            )}
          </AntiTaskProgress>
        </QueryClientProvider>,
      )
    })

    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="partial"]')?.textContent).toBe('这是最终回答')
      expect(host.querySelectorAll('[data-testid="progress"] li').length).toBe(0)
    })
  })

  it('maps subagent and subagent_blocked wait heartbeats to distinct live wait states', () => {
    const working = deriveLiveWaitState([
      {
        index: 1,
        kind: 'tool_call',
        state: 'ACTIVE',
        tool: 'agy_wait',
        wait_kind: 'subagent',
        detail: '子智能体运行中（1 个：Code Auditor，已静默 30s）',
        description: '',
      },
    ])
    expect(working?.kind).toBe('subagent')
    expect(working?.title).toBe('子智能体运行中')

    const blocked = deriveLiveWaitState([
      {
        index: 2,
        kind: 'tool_call',
        state: 'ACTIVE',
        tool: 'agy_wait',
        wait_kind: 'subagent_blocked',
        detail: '子智能体（Code Auditor）疑似等待审批或输入',
        description: '',
      },
    ])
    expect(blocked?.kind).toBe('subagent_blocked')
    expect(blocked?.title).toBe('子智能体疑似阻塞')
  })

  it('deduplicates onContextChange across subsequent streaming deltas with unchanged context usage', async () => {
    const onContextChange = vi.fn()
    const loadEvents = vi.fn().mockResolvedValue([])
    await act(async () => {
      root.render(
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active
            runKey="s-ctx/r-ctx"
            loadEvents={loadEvents}
            streamUrl="/api/anti/sessions/s-ctx/runs/r-ctx/events/stream"
            onEventsChanged={() => {}}
            onContextChange={onContextChange}
          >
            {partial => <div data-testid="reply">{partial}</div>}
          </AntiTaskProgress>
        </QueryClientProvider>,
      )
    })

    const source = FakeEventSource.instances[0]
    act(() => {
      source.onopen?.()
      source.emit('context.update', { seq: 1, type: 'context.update', used: 12000, size: 1000000 })
    })
    await vi.waitFor(() => {
      expect(onContextChange).toHaveBeenCalledTimes(1)
      expect(onContextChange).toHaveBeenLastCalledWith({ used: 12000, size: 1000000 })
    })

    // Streaming text deltas should NOT re-fire onContextChange when context usage is unchanged.
    act(() => {
      source.emit('message.delta', { seq: 2, type: 'message.delta', text: 'chunk 1', step: { index: 1, kind: 'agent_response', state: 'ACTIVE' } })
    })
    await new Promise(resolve => setTimeout(resolve, 100))
    act(() => {
      source.emit('message.delta', { seq: 3, type: 'message.delta', text: 'chunk 2', step: { index: 1, kind: 'agent_response', state: 'ACTIVE' } })
    })
    await vi.waitFor(() => {
      expect(host.querySelector('[data-testid="reply"]')?.textContent).toBe('chunk 1chunk 2')
    })
    expect(onContextChange).toHaveBeenCalledTimes(1)

    // When context usage actually changes, onContextChange fires again.
    act(() => {
      source.emit('context.update', { seq: 4, type: 'context.update', used: 18500, size: 1000000 })
    })
    await vi.waitFor(() => {
      expect(onContextChange).toHaveBeenCalledTimes(2)
      expect(onContextChange).toHaveBeenLastCalledWith({ used: 18500, size: 1000000 })
    })
  })

  it('wires compressed and bilingual translation into completed English thought steps via SSE', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.includes('/api/anti/thoughts/translate/stream')) {
        return new Response(
          'data: {"type":"delta","delta":"精简结论："}\n\n'
          + 'data: {"type":"done","mode":"summary","translation":"精简结论：检查过程步骤与状态。"}\n\n',
          { status: 200, headers: { 'Content-Type': 'text/event-stream' } },
        )
      }
      return new Response('{}', { status: 200 })
    })

    try {
      const events: AntiEvent[] = [
        {
          seq: 1,
          type: 'step.update',
          step: {
            index: 1,
            kind: 'thought',
            state: 'DONE',
            text_delta: 'Let me inspect AntiTaskProgress.tsx to check how step descriptions are formatted.',
          },
        },
      ]

      await act(async () => {
        root.render(
          <QueryClientProvider client={client}>
            <AntiTaskProgress
              active={false}
              runKey="sid-translate/run-1"
              loadEvents={() => Promise.resolve(events)}
              onEventsChanged={() => {}}
            >
              {() => <div data-testid="reply">完成</div>}
            </AntiTaskProgress>
          </QueryClientProvider>,
        )
      })

      const details = host.querySelector('details')!
      await act(async () => {
        details.open = true
        details.dispatchEvent(new Event('toggle'))
      })

      await vi.waitFor(() => {
        expect(host.querySelector('[data-thought-mode-controls]')).not.toBeNull()
        expect(host.querySelector('[data-thought-view="summary"]')?.textContent).toContain('精简结论：检查过程步骤与状态。')
      })
    } finally {
      fetchSpy.mockRestore()
    }
  })

  it('places liveThoughtTicker before trailing wait slot when inlineLiveThought is enabled', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(
      'data: {"type":"done","mode":"ticker","translation":"正在分析测试顺序。"}\n\n',
      { status: 200, headers: { 'Content-Type': 'text/event-stream' } },
    ))

    try {
      const events: AntiEvent[] = [
        {
          seq: 1,
          type: 'step.update',
          step: {
            index: 1,
            kind: 'thought',
            state: 'DONE',
            text_delta: 'Check component ordering inside the active bubble.',
          },
        },
        {
          seq: 2,
          type: 'step.update',
          step: {
            index: 2,
            kind: 'tool_call',
            tool: 'agy_wait',
            state: 'ACTIVE',
            wait_kind: 'tool',
            detail: '等待命令完成',
          },
        },
        {
          seq: 3,
          type: 'steps.update',
          steps: [{ title: '正在验证顺序', status: 'in_progress' }],
        },
      ]

      await act(async () => {
        root.render(
          <QueryClientProvider client={client}>
            <AntiTaskProgress
              active
              inlineLiveThought
              checklistExpanded
              runKey="sid-order/run-1"
              loadEvents={() => Promise.resolve(events)}
              onEventsChanged={() => {}}
            >
              {(_p, _pm, liveWait, _awaiting, _steps, _checklist, liveThoughtTicker) => (
                <>
                  <div data-testid="progress-marker">过程输出</div>
                  {liveThoughtTicker}
                  {liveWait && <div data-testid="wait-marker">{liveWait.detail}</div>}
                </>
              )}
            </AntiTaskProgress>
          </QueryClientProvider>,
        )
      })

      await vi.waitFor(() => {
        expect(host.querySelector('[data-anti-live-thought-ticker]')?.textContent).toContain('正在分析测试顺序。')
        expect(host.querySelector('[data-testid="wait-marker"]')?.textContent).toBe('等待命令完成')
        expect(host.querySelector('[data-anti-task-checklist]')?.textContent).toContain('正在验证顺序')
      })

      const progressEl = host.querySelector('[data-testid="progress-marker"]')!
      const tickerEl = host.querySelector('[data-anti-live-thought-ticker]')!
      const waitEl = host.querySelector('[data-testid="wait-marker"]')!
      const checklistEl = host.querySelector('[data-anti-task-checklist]')!
      expect(progressEl.compareDocumentPosition(tickerEl) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
      expect(tickerEl.compareDocumentPosition(waitEl) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
      expect(waitEl.compareDocumentPosition(checklistEl) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    } finally {
      fetchSpy.mockRestore()
    }
  })

  it('stops reconnecting cleanly on server done event and deduplicates seq across SSE re-mounts', async () => {
    vi.useFakeTimers()
    try {
      FakeEventSource.instances = []
      const onStreamEnded = vi.fn()

      const renderProgress = (activeFlag: boolean) => (
        <QueryClientProvider client={client}>
          <AntiTaskProgress
            active={activeFlag}
            runKey="sid-dedup/run-1"
            streamUrl="/api/anti/sessions/sid-dedup/runs/run-1/events/stream"
            loadEvents={() => Promise.resolve([])}
            onEventsChanged={() => {}}
            onStreamEnded={onStreamEnded}
          >
            {partial => <div data-testid="reply">{partial}</div>}
          </AntiTaskProgress>
        </QueryClientProvider>
      )

      await act(async () => {
        root.render(renderProgress(true))
        await Promise.resolve()
      })

      expect(FakeEventSource.instances.length).toBe(1)
      const first = FakeEventSource.instances[0]
      await act(async () => {
        first.onopen?.()
        first.emit('message.delta', { seq: 1, type: 'message.delta', text: 'Hello ', step: { index: 1, kind: 'agent_response', state: 'ACTIVE' } })
        await vi.advanceTimersByTimeAsync(120)
      })
      expect(host.querySelector('[data-testid="reply"]')?.textContent).toBe('Hello ')

      // Bounce active false -> true with same runKey (stale cache bounce) and replay seq 1 + new seq 2
      await act(async () => {
        root.render(renderProgress(false))
        await Promise.resolve()
      })
      await act(async () => {
        root.render(renderProgress(true))
        await Promise.resolve()
      })
      expect(FakeEventSource.instances.length).toBe(2)
      const second = FakeEventSource.instances[1]
      expect(second.url).toContain('after=1')
      await act(async () => {
        second.onopen?.()
        second.emit('message.delta', { seq: 1, type: 'message.delta', text: 'Hello ', step: { index: 1, kind: 'agent_response', state: 'ACTIVE' } })
        second.emit('message.delta', { seq: 2, type: 'message.delta', text: 'World', step: { index: 1, kind: 'agent_response', state: 'ACTIVE' } })
        await vi.advanceTimersByTimeAsync(120)
      })
      expect(host.querySelector('[data-testid="reply"]')?.textContent).toBe('Hello World')

      // Server sends explicit `done` event -> closes cleanly, calls onStreamEnded, and NEVER schedules reconnect
      await act(async () => {
        second.emit('done', {})
        second.onerror?.()
        await vi.advanceTimersByTimeAsync(10_000)
      })
      expect(onStreamEnded).toHaveBeenCalledTimes(1)
      expect(FakeEventSource.instances.length).toBe(2)
    } finally {
      vi.useRealTimers()
    }
  })
})
