// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const m = vi.hoisted(() => ({
  handlers: new Map<string, (e: any) => void>(),
  notify: vi.fn(),
  dismiss: vi.fn(),
  navigate: vi.fn(),
  messages: vi.fn(),
  antiSessions: vi.fn(),
  antiRun: vi.fn(),
  start: vi.fn(),
}))

const qc = { getQueryData: () => ({ items: [{ id: 's1', title: '测试会话' }] }) }

vi.mock('@tanstack/react-query', () => ({ useQueryClient: () => qc }))
vi.mock('react-router-dom', () => ({ useNavigate: () => m.navigate }))
vi.mock('@/runtime/hubEventClient', () => ({
  hubEventClient: {
    subscribe: (topic: string, fn: (e: any) => void) => {
      m.handlers.set(topic, fn)
      return () => m.handlers.delete(topic)
    },
  },
}))
vi.mock('@/utils/notify', () => ({ notify: m.notify, dismissNotification: m.dismiss }))
vi.mock('@/api/client', () => ({
  api: { sessions: vi.fn(), getSessionMessages: m.messages },
  antiApi: { sessions: m.antiSessions, run: m.antiRun },
}))
vi.mock('@/stores/chatStore', () => ({ useChatStore: { getState: () => ({ start: m.start }) } }))

import { useDesktopNotifyEffects } from './useDesktopNotifyEffects'
import { storageKeys } from '@/config/storageKeys'
import { recordSessionTerminal } from '@/stores/sessionUnreadStore'
import { readPageState, resetPageState } from '@/utils/pageState'

;(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true

function Probe() {
  useDesktopNotifyEffects()
  return null
}

const emit = (payload: any) => m.handlers.get('session:runtime')?.({ topic: 'session:runtime', payload })
const emitAnti = (payload: any) => m.handlers.get('anti:runtime')?.({ topic: 'anti:runtime', payload })
const settled = { session_id: 's1', status: 'idle', completed_run_id: 'r1' }

describe('state notifications', () => {
  let root: Root
  let host: HTMLDivElement

  beforeEach(() => {
    vi.clearAllMocks()
    m.handlers.clear()
    localStorage.clear()
    resetPageState()
    m.messages.mockResolvedValue({
      items: [{ role: 'assistant', content: '## **总结**\n已整理 CPUI 适用范围与改造方案。\n\n其余细节' }],
    })
    m.antiSessions.mockResolvedValue([])
    m.antiRun.mockResolvedValue({ id: 'ar1', answer: '**Agy 回复**：全部测试通过。' })
    host = document.createElement('div')
    document.body.append(host)
    root = createRoot(host)
    act(() => root.render(<Probe />))
  })

  afterEach(() => {
    act(() => root.unmount())
    host.remove()
  })

  it('reports settled GA runs once with session title and first-line plain-text preview', async () => {
    await act(async () => {
      emit(settled)
      emit(settled)
    })
    expect(m.notify).toHaveBeenCalledTimes(1)
    expect(m.notify).toHaveBeenCalledWith('测试会话', expect.objectContaining({
      eyebrow: 'Gyra · GA 已完成',
      status: 'success',
      body: '总结 已整理 CPUI 适用范围与改造方案。',
      confirmText: '查看会话',
      tag: 's1:r1',
    }))
    m.notify.mock.calls[0][1].onOpen()
    expect(m.navigate).toHaveBeenCalledWith('/chat?session=s1')
    expect(localStorage.getItem(storageKeys.currentSessionId)).toBe('s1')
    expect(m.start).not.toHaveBeenCalled()
  })

  it('opens a theme task conclusion instead of the chat', async () => {
    vi.spyOn(qc, 'getQueryData').mockReturnValueOnce({
      items: [{ id: 's1', title: '签到', theme_task: { title: '签到', instruction: '检查' } }],
    } as any)
    await act(async () => emit(settled))
    const options = m.notify.mock.calls[0][1]
    expect(options.confirmText).toBe('查看结论')
    options.onOpen()
    expect(m.navigate).toHaveBeenCalledWith('/theme-tasks?open=s1')
  })

  it('ignores snapshots, running and stopped runs', async () => {
    await act(async () => {
      emit({ session_id: 's1', status: 'idle' })
      emit({ ...settled, status: 'running' })
      emit({ session_id: 's1', status: 'aborting', run_id: 'r1' })
      emit(settled)
    })
    expect(m.notify).not.toHaveBeenCalled()
  })

  it('reports GA ask_user with the question preview and warning status', async () => {
    m.messages.mockResolvedValue({
      items: [{
        role: 'assistant',
        content: 'LLM Running (Turn 1) ...\n🛠️ Tool: `ask_user`  📥 args:\n````text\n'
          + JSON.stringify({ question: '是否继续保留浏览器端兼容？', candidates: ['保留', '移除'] })
          + '\n````',
      }],
    })
    await act(async () => emit(settled))
    expect(m.notify).toHaveBeenCalledWith('测试会话', expect.objectContaining({
      eyebrow: 'Gyra · GA 等待回复',
      status: 'warning',
      body: '是否继续保留浏览器端兼容？',
      confirmText: '前往回复',
    }))
  })

  it.each([
    '🛠️ ask_user(请补充部署目标。)',
    'LLM Running (Turn 1) ...\n🛠️ Tool: `ask_user`  📥 args:\n````text\n{"question":"请补充部署目标。","candidates":[]}\n````\nLLM Running (Turn 2) ...\n<summary>等待回复</summary>',
  ])('reports a current ask_user even without candidates: %s', async (content) => {
    m.messages.mockResolvedValue({ items: [{ role: 'assistant', run_id: 'r1', content }] })
    await act(async () => emit(settled))
    expect(m.notify).toHaveBeenCalledWith('测试会话', expect.objectContaining({
      eyebrow: 'Gyra · GA 等待回复',
      status: 'warning',
      body: '请补充部署目标。',
      confirmText: '前往回复',
    }))
  })

  it.each([
    'LLM Running (Turn 1) ...\n🛠️ ask_user(请选择环境\ncandidates:\n- 测试\n- 生产)\nLLM Running (Turn 2) ...\n已经完成部署。',
    '```text\n🛠️ ask_user(只是示例)\n```',
    '🛠️ ask_user(请选择环境)\n已经完成部署。',
  ])('reports a result instead of reviving a historical or quoted question: %s', async (content) => {
    m.messages.mockResolvedValue({ items: [{ role: 'assistant', content }] })
    await act(async () => emit(settled))
    expect(m.notify).toHaveBeenCalledWith('测试会话', expect.objectContaining({
      eyebrow: 'Gyra · GA 已完成',
      status: 'success',
      tag: 's1:r1',
    }))
  })

  it('does not notify a cancelled outcome even with an error', async () => {
    await act(async () => emit({ ...settled, outcome: 'cancelled', error: 'cancelled by user' }))
    expect(m.messages).not.toHaveBeenCalled()
    expect(m.notify).not.toHaveBeenCalled()
  })

  it.each([
    { outcome: 'failed', expectedBody: undefined },
    { error: '模型响应超时，已重置后台进程\nstack line', expectedBody: '模型响应超时，已重置后台进程' },
  ])('reports failure once with first-line error summary without fetching output', async ({ outcome, error, expectedBody }) => {
    await act(async () => {
      emit({ ...settled, ...(outcome ? { outcome } : {}), ...(error ? { error } : {}) })
      emit({ ...settled, ...(outcome ? { outcome } : {}), ...(error ? { error } : {}) })
    })
    expect(m.messages).not.toHaveBeenCalled()
    expect(m.notify).toHaveBeenCalledTimes(1)
    expect(m.notify).toHaveBeenCalledWith('测试会话', expect.objectContaining({
      eyebrow: 'Gyra · GA 处理失败',
      status: 'danger',
      body: expectedBody,
      confirmText: '查看原因',
      tag: 's1:r1',
    }))
    m.notify.mock.calls[0][1].onOpen()
    expect(m.navigate).toHaveBeenCalledWith('/chat?session=s1')
  })

  it.each([
    { role: 'assistant', run_id: 'r2' },
    { role: 'assistant', run_id: 'r1', outcome: 'cancelled' },
    { role: 'assistant', run_id: 'r1', outcome: 'failed' },
    { role: 'user', run_id: 'r1' },
  ])('does not classify another run, cancelled output or a user reply as pending: %s', async (message) => {
    m.messages.mockResolvedValue({ items: [{ ...message, content: '🛠️ ask_user(请确认环境。)' }] })
    await act(async () => emit(settled))
    expect(m.notify).toHaveBeenCalledWith('测试会话', expect.objectContaining({
      eyebrow: 'Gyra · GA 有更新',
      body: undefined,
      tag: 's1:r1',
      confirmText: '查看会话',
    }))
  })

  it('falls back to a title-only update when messages cannot be read', async () => {
    m.messages.mockRejectedValue(new Error('offline'))
    await act(async () => emit(settled))
    expect(m.notify).toHaveBeenCalledWith('测试会话', expect.objectContaining({
      eyebrow: 'Gyra · GA 有更新',
      body: undefined,
      tag: 's1:r1',
      confirmText: '查看会话',
    }))
  })

  it('retains different completions and opens each target independently', async () => {
    localStorage.setItem(storageKeys.currentSessionId, 'last-active')
    await act(async () => {
      emit(settled)
      emit({ ...settled, session_id: 's2', completed_run_id: 'r2' })
    })
    expect(m.notify).toHaveBeenCalledTimes(2)
    expect(m.navigate).not.toHaveBeenCalled()
    const first = m.notify.mock.calls.find(([, opts]) => opts.tag === 's1:r1')![1]
    const second = m.notify.mock.calls.find(([, opts]) => opts.tag === 's2:r2')![1]
    second.onOpen()
    expect(m.navigate).toHaveBeenLastCalledWith('/chat?session=s2')
    expect(localStorage.getItem(storageKeys.currentSessionId)).toBe('s2')
    first.onOpen()
    expect(m.navigate).toHaveBeenLastCalledWith('/chat?session=s1')
    expect(localStorage.getItem(storageKeys.currentSessionId)).toBe('s1')
    expect(m.start).not.toHaveBeenCalled()
  })

  it('reports Conductor workflow completion and failure with real title and preview', () => {
    m.handlers.get('conductor:workflow_completed')?.({
      payload: { request_id: 'w0', title: '夜间代码审查', item: { msg: '**已完成**：发现 2 处潜在空指针。' } },
    })
    expect(m.notify).toHaveBeenCalledWith('夜间代码审查', expect.objectContaining({
      eyebrow: 'Gyra · Conductor 已完成',
      status: 'success',
      body: '已完成：发现 2 处潜在空指针。',
      confirmText: '查看流程',
      tag: 'conductor-task-done:w0',
    }))

    m.handlers.get('conductor:workflow_failed')?.({
      payload: { status: 'failed', request_id: 'w1', title: '发布流水线', error: 'worker exited with code 1\nmore' },
    })
    expect(m.notify).toHaveBeenLastCalledWith('发布流水线', expect.objectContaining({
      eyebrow: 'Gyra · Conductor 失败',
      status: 'danger',
      body: 'worker exited with code 1',
      confirmText: '查看原因',
      tag: 'conductor-task-failed:w1',
    }))
    m.notify.mock.calls[1][1].onOpen()
    expect(m.navigate).toHaveBeenCalledWith('/conductor')
    expect(m.handlers.has('conductor:request_outcome')).toBe(false)
  })

  it.each(['cancelled', 'killed'])('does not alert for a %s workflow', (status) => {
    m.handlers.get('conductor:workflow_failed')?.({ payload: { status, error: 'ignored' } })
    expect(m.notify).not.toHaveBeenCalled()
  })

  it('notifies Agy approvals with jump-to-approval action, deduplicates by approval id, and auto-dismisses when resolved', async () => {
    const approval = {
      id: 'ap-1',
      prompt_type: 'approval',
      title: '执行终端命令',
      command: 'python scripts/build_all.py --full',
      details: '需要确认构建命令',
    }
    await act(async () => {
      emitAnti({
        session_id: 'a1',
        title: 'Agy 构建任务',
        status: 'waiting_input',
        run_id: 'ar1',
        pending_approval_count: 1,
        pending_approvals: [approval],
      })
      // Repeated patch with the same approval id must not notify twice.
      emitAnti({
        session_id: 'a1',
        title: 'Agy 构建任务',
        status: 'waiting_input',
        run_id: 'ar1',
        pending_approval_count: 1,
        pending_approvals: [approval],
      })
    })
    expect(m.notify).toHaveBeenCalledTimes(1)
    expect(m.notify).toHaveBeenCalledWith('执行终端命令', expect.objectContaining({
      eyebrow: 'Gyra · Agy 等待审批',
      status: 'warning',
      body: 'python scripts/build_all.py --full',
      confirmText: '前往审批',
      tag: 'anti-approval:a1:ap-1',
    }))
    m.notify.mock.calls[0][1].onOpen()
    expect(m.navigate).toHaveBeenCalledWith('/anti?session=a1')

    // Once resolved in the main window, the lingering notification tag is auto-dismissed.
    await act(async () => {
      emitAnti({
        session_id: 'a1',
        status: 'running',
        run_id: 'ar1',
        pending_approval_count: 0,
        pending_approvals: [],
      })
    })
    expect(m.dismiss).toHaveBeenCalledWith('anti-approval:a1:ap-1')
  })

  it('notifies Agy completions with answer_preview or run fallback, opens session and clears unread', async () => {
    recordSessionTerminal('anti', 'a1', 'ar1', 'completed')
    await act(async () => {
      emitAnti({
        session_id: 'a1',
        title: 'Agy 排查',
        status: 'idle',
        run_id: null,
        completed_run_id: 'ar1',
        outcome: 'completed',
        answer_preview: '## 已修复后台任务释放逻辑',
      })
      emitAnti({
        session_id: 'a1',
        title: 'Agy 排查',
        status: 'idle',
        run_id: null,
        completed_run_id: 'ar1',
        outcome: 'completed',
      })
      emitAnti({
        session_id: 'a2',
        title: 'Agy 停止',
        status: 'idle',
        run_id: null,
        completed_run_id: 'ar2',
        outcome: 'cancelled',
      })
    })
    expect(m.notify).toHaveBeenCalledTimes(1)
    expect(m.notify).toHaveBeenCalledWith('Agy 排查', expect.objectContaining({
      eyebrow: 'Gyra · Agy 已完成',
      status: 'success',
      body: '已修复后台任务释放逻辑',
      confirmText: '查看会话',
      tag: 'anti:a1:ar1',
    }))
    expect(m.antiRun).not.toHaveBeenCalled()
    m.notify.mock.calls[0][1].onOpen()
    expect(m.navigate).toHaveBeenCalledWith('/anti?session=a1')
    expect(readPageState('antiChat.currentSession', '')).toBe('a1')
    expect(JSON.parse(localStorage.getItem(`${storageKeys.sessionRailSeenCompletedRuns}.anti`) || '{}')).toEqual({ a1: 'ar1' })

    // Fallback to antiApi.run when answer_preview is not embedded in event payload.
    await act(async () => {
      emitAnti({
        session_id: 'a4',
        title: 'Agy 兜底会话',
        status: 'idle',
        run_id: null,
        completed_run_id: 'ar4',
        outcome: 'completed',
      })
    })
    expect(m.antiRun).toHaveBeenCalledWith('a4', 'ar4')
    expect(m.notify).toHaveBeenLastCalledWith('Agy 兜底会话', expect.objectContaining({
      body: 'Agy 回复：全部测试通过。',
    }))

    m.antiSessions.mockResolvedValueOnce([{ id: 'a3', title: 'Agy 失败会话' }])
    await act(async () => {
      emitAnti({
        session_id: 'a3',
        status: 'idle',
        run_id: null,
        completed_run_id: 'ar3',
        outcome: 'failed',
        error: 'ACP 连接中断',
      })
    })
    expect(m.notify).toHaveBeenLastCalledWith('Agy 失败会话', expect.objectContaining({
      eyebrow: 'Gyra · Agy 处理失败',
      status: 'danger',
      body: 'ACP 连接中断',
      confirmText: '查看原因',
      tag: 'anti:a3:ar3',
    }))
  })

  it('evicts run_id from aborted set even when the cancelled idle event drops out first', async () => {
    await act(async () => {
      emit({ session_id: 's1', status: 'aborting', run_id: 'r1' })
      emit({ session_id: 's1', status: 'idle', completed_run_id: 'r1', outcome: 'cancelled' })
    })
    expect(m.notify).not.toHaveBeenCalled()

    await act(async () => {
      emit({ session_id: 's1', status: 'idle', completed_run_id: 'r1', outcome: 'completed' })
    })
    expect(m.notify).toHaveBeenCalledTimes(1)
  })
})
