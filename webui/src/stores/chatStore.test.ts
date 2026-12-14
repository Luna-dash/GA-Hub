import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, HttpError } from '@/api/client'
import type { ConversationMessage, SessionMessagesResponse } from '@/api/types'
import { noticeKeys, useChatStore, applyEvent, historyToMessages, mergeSessionSnapshot, pruneActiveMessagesWindow } from './chatStore'

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

class FakeWebSocket {
  static readonly OPEN = 1
  static instances: FakeWebSocket[] = []
  readonly url: string
  readyState = FakeWebSocket.OPEN
  onopen: (() => void) | null = null
  onmessage: ((event: MessageEvent) => void) | null = null
  onclose: (() => void) | null = null
  onerror: (() => void) | null = null

  constructor(url = '') {
    this.url = url
    FakeWebSocket.instances.push(this)
  }

  close() { this.onclose?.() }
  send() {}
  emit(message: object) {
    this.onmessage?.({ data: JSON.stringify(message) } as MessageEvent)
  }
}

describe('chatStore lifecycle', () => {
  beforeEach(() => {
    FakeWebSocket.instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    useChatStore.setState({
      msgs: [],
      conn: 'connecting',
      streaming: false,
      historyStatus: 'idle',
      historyError: null,
      historyRevision: null,
      historyHasMore: false,
      historyBefore: null,
      olderHistoryStatus: 'idle',
      olderHistoryError: null,
      sock: null,
      sessionId: null,
      sessionViews: {},
    })
  })

  afterEach(() => {
    useChatStore.getState().teardown()
    vi.unstubAllGlobals()
  })

  it('leaves hydration when the active session is stopped', () => {
    useChatStore.setState({
      historyStatus: 'loading_history',
      sessionId: 'session-a',
    })

    useChatStore.getState().teardown()

    expect(useChatStore.getState()).toMatchObject({
      sessionId: null,
      conn: 'closed',
      historyStatus: 'idle',
    })
  })

  it('rolls back only the matching pending WebUI message after submit failure', () => {
    const first = useChatStore.getState().stageWebui('keep me', [])
    const second = useChatStore.getState().stageWebui('remove me', [])

    useChatStore.getState().rollbackWebui(second)

    expect(useChatStore.getState().msgs).toEqual([
      expect.objectContaining({ content: 'keep me', pendingWebui: true }),
    ])
    expect(useChatStore.getState().streaming).toBe(true)

    useChatStore.getState().rollbackWebui(first)
    expect(useChatStore.getState().msgs).toEqual([])
    expect(useChatStore.getState().streaming).toBe(false)
  })

  it('rolls back a failed submission in a cached session without touching the active one', () => {
    useChatStore.getState().start('old')
    const stageId = useChatStore.getState().stageWebui('failed', [])
    useChatStore.getState().start('other')
    const activeId = useChatStore.getState().stageWebui('keep', [])
    useChatStore.getState().rollbackWebui(stageId)
    expect(useChatStore.getState().msgs[0].pendingWebuiId).toBe(activeId)
    expect(useChatStore.getState().sessionViews.old.msgs).toEqual([])
    expect(useChatStore.getState().sessionViews.old.streaming).toBe(false)
    useChatStore.getState().start('old')
    expect(useChatStore.getState().msgs).toEqual([])
  })

  it('does not remove a staged message after the server has adopted it', () => {
    const stageId = useChatStore.getState().stageWebui('accepted', [])
    const staged = useChatStore.getState().msgs[0]
    useChatStore.setState({
      msgs: [{ ...staged, streamId: 'server-stream', pendingWebui: false }],
    })

    useChatStore.getState().rollbackWebui(stageId)

    expect(useChatStore.getState().msgs).toEqual([
      expect.objectContaining({ content: 'accepted', streamId: 'server-stream' }),
    ])
  })

  it('restores a filtered transcript and banner with one store notification', () => {
    vi.spyOn(Date, 'now').mockReturnValue(1_234)
    useChatStore.setState({
      msgs: [{ role: 'assistant', content: 'stale' }],
      streaming: true,
      historyRevision: 'old-revision',
      historyHasMore: true,
      historyBefore: 42,
      olderHistoryStatus: 'error',
      olderHistoryError: 'old error',
    })
    const listener = vi.fn()
    const unsubscribe = useChatStore.subscribe(listener)
    const restored = [
      { role: 'assistant', content: 'answer first' },
      { role: 'tool', content: 'must stay hidden' },
      { role: 'user', content: 'question second' },
    ] as unknown as ConversationMessage[]

    useChatStore.getState().restoreVisibleConversation(restored, '_restored_')
    unsubscribe()

    expect(listener).toHaveBeenCalledTimes(1)
    expect(useChatStore.getState()).toMatchObject({
      msgs: [
        { role: 'assistant', content: 'answer first' },
        { role: 'user', content: 'question second' },
        { role: 'assistant', content: '_restored_', source: 'system', timestamp: 1_234 },
      ],
      streaming: false,
      historyRevision: null,
      historyHasMore: false,
      historyBefore: null,
      olderHistoryStatus: 'idle',
      olderHistoryError: null,
    })
  })

  it('ignores stale history after switching sessions', async () => {
    const first = deferred<SessionMessagesResponse>()
    const second = deferred<SessionMessagesResponse>()
    vi.spyOn(api, 'getSessionMessages').mockImplementation((sessionId) =>
      sessionId === 'session-a' ? first.promise : second.promise,
    )

    useChatStore.getState().start('session-a')
    useChatStore.getState().start('session-b')

    second.resolve({
      session_id: 'session-b',
      archive_bound: true,
      revision: 'b1',
      items: [{ id: 'b-message', role: 'assistant', content: 'new session', ordinal: 1 }],
    })
    await second.promise
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    first.resolve({
      session_id: 'session-a',
      archive_bound: true,
      revision: 'a1',
      items: [{ id: 'a-message', role: 'assistant', content: 'stale session', ordinal: 1 }],
    })
    await first.promise
    await Promise.resolve()

    expect(useChatStore.getState()).toMatchObject({
      sessionId: 'session-b',
      historyStatus: 'ready',
      msgs: [expect.objectContaining({ content: 'new session' })],
    })
  })

  it('rebinds a cached session without replaying archive history', async () => {
    const getHistory = vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({
        session_id: 'session-a', archive_bound: true, revision: 'a1',
        items: [{ id: 'a-message', role: 'assistant', content: 'cached session A', ordinal: 0 }],
      })
      .mockResolvedValueOnce({
        session_id: 'session-b', archive_bound: true, revision: 'b1',
        items: [{ id: 'b-message', role: 'assistant', content: 'cached session B', ordinal: 0 }],
      })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    useChatStore.getState().start('session-b')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    useChatStore.getState().start('session-a')

    expect(getHistory).toHaveBeenCalledTimes(2)
    expect(useChatStore.getState()).toMatchObject({
      sessionId: 'session-a',
      historyStatus: 'ready',
      msgs: [expect.objectContaining({ content: 'cached session A' })],
    })
  })

  it('keeps cursor updates scoped to the cached session across A/B switches', async () => {
    const getHistory = vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({
        session_id: 'session-a', archive_bound: true, revision: 'a1',
        items: [{ id: 'a-message', role: 'assistant', content: 'A history', ordinal: 0 }],
      })
      .mockResolvedValueOnce({
        session_id: 'session-b', archive_bound: true, revision: 'b1',
        items: [{ id: 'b-message', role: 'assistant', content: 'B history', ordinal: 0 }],
      })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    useChatStore.getState().start('session-b')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    useChatStore.getState().start('session-a')

    const resumedA = FakeWebSocket.instances.at(-1)!
    expect(resumedA.url).toContain('/session-a')
    resumedA.emit({ type: 'next', stream_id: 'a-live', content: 'A continued' })
    await vi.waitFor(() => expect(useChatStore.getState().msgs.some((m) => m.content === 'A continued')).toBe(true))

    useChatStore.getState().start('session-b')

    expect(getHistory).toHaveBeenCalledTimes(2)
    expect(useChatStore.getState().msgs.map((m) => m.content)).toEqual(['B history'])
    expect(useChatStore.getState().sessionViews['session-a'].msgs.some((m) => m.content === 'A continued')).toBe(true)
  })

  it('flushes a throttled tail into the old session before switching', async () => {
    vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({ session_id: 'session-a', archive_bound: true, revision: 'a1', items: [] })
      .mockResolvedValueOnce({ session_id: 'session-b', archive_bound: true, revision: 'b1', items: [] })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    const socketA = FakeWebSocket.instances.at(-1)!
    socketA.emit({ type: 'next', stream_id: 'a-live', content: 'first' })
    socketA.emit({ type: 'next', stream_id: 'a-live', content: 'final tail' })

    useChatStore.getState().start('session-b')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    await new Promise((resolve) => setTimeout(resolve, 120))

    expect(useChatStore.getState().msgs).toEqual([])
    expect(useChatStore.getState().sessionViews['session-a'].msgs).toEqual([
      expect.objectContaining({ streamId: 'a-live', content: 'final tail' }),
    ])
  })

  it.each([false, true])('adopts an active partial archive pair (buffered=%s)', async (buffered) => {
    const history = deferred<SessionMessagesResponse>()
    vi.spyOn(api, 'getSessionMessages').mockReturnValue(history.promise)
    const ts = Date.parse('2026-10-12T16:00:00')
    useChatStore.getState().start('session-a')
    const socket = FakeWebSocket.instances.at(-1)!
    const snapshot = {
      type: 'snapshot', status: 'running',
      active_message: {
        stream_id: 'active-run', query: 'submit', source: 'webui', ts: ts / 1000,
        content: '\nLLM Running (Turn 1) ...\n<summary>working</summary>\nfull live tool', done: false,
      },
    }
    if (buffered) socket.emit(snapshot)
    history.resolve({
      session_id: 'session-a', archive_bound: true, revision: 'a1',
      items: [
        { id: 'question', role: 'user', content: 'submit', ordinal: 0, timestamp: '2026-10-12T16:00:00' },
        { id: 'answer', role: 'assistant', content: '<summary>working</summary>partial archive tool', ordinal: 1, timestamp: '2026-10-12T16:00:12' },
      ],
    })
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    if (!buffered) socket.emit(snapshot)
    await vi.waitFor(() => expect(useChatStore.getState().streaming).toBe(true))
    expect(useChatStore.getState().msgs).toHaveLength(2)
    expect(useChatStore.getState().msgs[1]).toMatchObject({
      streamId: 'active-run', streaming: true, content: snapshot.active_message.content,
    })
    socket.emit(snapshot)
    await new Promise((resolve) => setTimeout(resolve, 100))
    expect(useChatStore.getState().msgs).toHaveLength(2)
    socket.emit({ type: 'next', stream_id: 'active-run', content: 'full second turn' })
    await vi.waitFor(() => expect(useChatStore.getState().msgs[1].content).toBe('full second turn'))
    socket.emit({ type: 'done', stream_id: 'active-run', content: 'final result' })
    expect(useChatStore.getState().msgs).toHaveLength(2)
    expect(useChatStore.getState().msgs[1]).toMatchObject({ streaming: false, content: 'final result' })
    expect(useChatStore.getState().streaming).toBe(false)
    vi.mocked(api.getSessionMessages).mockResolvedValue({
      session_id: 'session-a', archive_bound: true, revision: 'a2',
      items: [
        { id: 'question', role: 'user', content: 'submit', ordinal: 0, timestamp: '2026-10-12T16:00:00' },
        { id: 'answer', role: 'assistant', content: 'final result', ordinal: 1, timestamp: '2026-10-12T16:00:12' },
      ],
    })
    useChatStore.getState().start('session-a', { forceHistory: true })
    await vi.waitFor(() => expect(useChatStore.getState().historyRevision).toBe('a2'))
    expect(useChatStore.getState().msgs).toHaveLength(2)
    expect(useChatStore.getState().msgs[1]).toMatchObject({ content: 'final result' })
    expect(useChatStore.getState().streaming).toBe(false)
  })

  it('does not adopt an older identical question as the active run', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-a', archive_bound: true, revision: 'a1',
      items: [
        { id: 'question', role: 'user', content: 'submit', ordinal: 0, timestamp: '2026-10-12T15:00:00' },
        { id: 'answer', role: 'assistant', content: 'old completed result', ordinal: 1, timestamp: '2026-10-12T15:00:12' },
      ],
    })
    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    FakeWebSocket.instances.at(-1)!.emit({ type: 'snapshot', active_message: {
      stream_id: 'new-run', query: 'submit', source: 'webui',
      ts: Date.parse('2026-10-12T16:00:00') / 1000, content: 'new live content', done: false,
    } })
    await vi.waitFor(() => expect(useChatStore.getState().msgs).toHaveLength(4))
    expect(useChatStore.getState().msgs[1].content).toBe('old completed result')
    expect(useChatStore.getState().msgs[3].streaming).toBe(true)
  })

  it('does not duplicate a completed stream already present in archive history', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-a', archive_bound: true, revision: 'a1',
      items: [
        { id: 'question', role: 'user', content: 'same question', ordinal: 0 },
        { id: 'answer', role: 'assistant', content: 'same answer', ordinal: 1 },
      ],
    })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    FakeWebSocket.instances.at(-1)!.emit({
      type: 'snapshot',
      streams: [{
        stream_id: 'completed-stream', source: 'user', query: 'same question',
        content: 'same answer', done: true, started_at: 1, finished_at: 2,
      }],
    })

    await new Promise((resolve) => setTimeout(resolve, 100))
    expect(useChatStore.getState().msgs.map((message) => message.content)).toEqual([
      'same question',
      'same answer',
    ])
  })

  it('keeps a newer identical completed turn when its timestamps do not overlap history', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-a', archive_bound: true, revision: 'a1',
      items: [
        { id: 'old-question', role: 'user', content: 'repeat', ordinal: 0, timestamp: '2026-08-09 08:00:00' },
        { id: 'old-answer', role: 'assistant', content: 'repeat answer', ordinal: 1, timestamp: '2026-08-09 08:00:01' },
      ],
    })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    FakeWebSocket.instances.at(-1)!.emit({
      type: 'snapshot', streams: [{
        stream_id: 'new-stream', source: 'webui', query: 'repeat',
        content: 'repeat answer', done: true,
        started_at: Date.parse('2026-08-09T09:00:00'),
        finished_at: Date.parse('2026-08-09T09:00:01'),
      }],
    })

    await new Promise((resolve) => setTimeout(resolve, 100))
    // (streamId, role) 定位：一小时后重发的同文本提问是新一轮，两条都保留
    expect(useChatStore.getState().msgs.map((message) => message.content)).toEqual([
      'repeat', 'repeat answer', 'repeat', 'repeat answer',
    ])
  })

  it('dedups by the query anchor when timestamps carry the evidence', async () => {
    // 回答侧文本在快照投影与存档投影间可能格式漂移；时间证据齐全时以
    // 提问锚点 + 时间窗判定同一轮，不再要求回答文本全等（step-3 重构）。
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-a', archive_bound: true, revision: 'a1',
      items: [
        { id: 'q', role: 'user', content: 'same question', ordinal: 0, timestamp: '2026-08-09 08:00:00' },
        { id: 'a', role: 'assistant', content: 'archived rendering of the answer', ordinal: 1, timestamp: '2026-08-09 08:00:01' },
      ],
    })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    FakeWebSocket.instances.at(-1)!.emit({
      type: 'snapshot', streams: [{
        stream_id: 'completed-stream', source: 'user', query: 'same question',
        content: 'snapshot rendering of the answer', done: true,
        started_at: Date.parse('2026-08-09T08:00:00'),
        finished_at: Date.parse('2026-08-09T08:00:01'),
      }],
    })

    await new Promise((resolve) => setTimeout(resolve, 100))
    expect(useChatStore.getState().msgs.map((message) => message.content)).toEqual([
      'same question',
      'archived rendering of the answer',
    ])
  })

  it('requires answer-text evidence when timestamps are missing', async () => {
    // 存档无头时间 → 无时间证据，文本不同就不是同一轮，保留快照副本
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-a', archive_bound: true, revision: 'a1',
      items: [
        { id: 'q', role: 'user', content: 'same question', ordinal: 0 },
        { id: 'a', role: 'assistant', content: 'archived answer', ordinal: 1 },
      ],
    })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    FakeWebSocket.instances.at(-1)!.emit({
      type: 'snapshot', streams: [{
        stream_id: 'newer-stream', source: 'user', query: 'same question',
        content: 'brand new answer', done: true, started_at: 1, finished_at: 2,
      }],
    })

    await new Promise((resolve) => setTimeout(resolve, 100))
    // 快照用户气泡与回答气泡共用 streamId，但合并按 (streamId, role) 定位，
    // 用户提问不再被自己的回答覆盖（回归：新完成的提问在存档未收录的
    // 窗口期内消失）
    expect(useChatStore.getState().msgs.map((message) => message.content)).toEqual([
      'same question',
      'archived answer',
      'same question',
      'brand new answer',
    ])
  })

  it('keeps an active snapshot even when its text matches archived history', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-a', archive_bound: true, revision: 'a1',
      items: [
        { id: 'old-question', role: 'user', content: 'repeat', ordinal: 0 },
        { id: 'old-answer', role: 'assistant', content: 'partial', ordinal: 1 },
      ],
    })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    FakeWebSocket.instances.at(-1)!.emit({
      type: 'snapshot', streams: [{
        stream_id: 'active-stream', source: 'webui', query: 'repeat',
        content: 'partial', done: false, started_at: 2, finished_at: 0,
      }],
    })

    await new Promise((resolve) => setTimeout(resolve, 100))
    // 活跃流完整成对保留：用户提问不再被同 streamId 的回答覆盖
    expect(useChatStore.getState().msgs).toHaveLength(4)
    expect(useChatStore.getState().msgs.at(-2)).toMatchObject({ role: 'user', content: 'repeat' })
    expect(useChatStore.getState().msgs.at(-1)).toMatchObject({
      role: 'assistant', content: 'partial', streaming: true,
    })
  })

  it('does not apply a deferred snapshot after switching sessions', async () => {
    const frames: FrameRequestCallback[] = []
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
      frames.push(callback)
      return frames.length
    })
    vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({ session_id: 'session-a', archive_bound: true, revision: 'a1', items: [] })
      .mockResolvedValueOnce({ session_id: 'session-b', archive_bound: true, revision: 'b1', items: [] })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    FakeWebSocket.instances.at(-1)!.emit({
      type: 'snapshot',
      streams: [{ stream_id: 'a-live', source: 'user', query: '', content: 'late A snapshot', done: false, started_at: 1, finished_at: 0 }],
    })

    useChatStore.getState().start('session-b')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    while (frames.length) frames.shift()!(0)

    expect(useChatStore.getState().msgs).toEqual([])
  })

  it('requests a bounded latest-history page on first hydration', async () => {
    const getHistory = vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-a', archive_bound: true, revision: 'a1',
      items: [], total: 0, has_more: false, next_before: null,
    })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    expect(getHistory).toHaveBeenCalledWith('session-a', expect.objectContaining({
      view: 'summary',
      turns: 60,
      maxChars: 1_600_000,
      includeOutline: true,
      signal: expect.any(AbortSignal),
    }))
  })

  it('prepends older history without duplicating the current page', async () => {
    const getHistory = vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({
        session_id: 'session-a', archive_bound: true, revision: 'a1', total: 4,
        has_more: true, next_before: 2,
        items: [
          { id: 'question-2', role: 'user', content: 'newer question', ordinal: 2 },
          { id: 'answer-2', role: 'assistant', content: 'newer answer', ordinal: 3 },
        ],
      })
      .mockResolvedValueOnce({
        session_id: 'session-a', archive_bound: true, revision: 'a1', total: 4,
        has_more: false, next_before: null,
        items: [
          { id: 'question-1', role: 'user', content: 'older question', ordinal: 0 },
          { id: 'answer-1', role: 'assistant', content: 'older answer', ordinal: 1 },
        ],
      })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyBefore).toBe(2))
    await useChatStore.getState().loadOlderHistory()

    expect(getHistory).toHaveBeenLastCalledWith('session-a', expect.objectContaining({
      view: 'summary', before: 2, turns: 60, maxChars: 1_600_000,
    }))
    expect(useChatStore.getState().msgs.map((message) => message.content)).toEqual([
      'older question', 'older answer', 'newer question', 'newer answer',
    ])
    expect(useChatStore.getState()).toMatchObject({
      historyHasMore: false,
      historyBefore: null,
      olderHistoryStatus: 'idle',
    })
  })

  it('loads every remaining page in one sweep and tracks progress', async () => {
    const getHistory = vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({
        session_id: 'session-a', archive_bound: true, revision: 'a1', total: 6,
        has_more: true, next_before: 4,
        items: [
          { id: 'q3', role: 'user', content: 'q3', ordinal: 4 },
          { id: 'a3', role: 'assistant', content: 'a3', ordinal: 5 },
        ],
      })
      .mockResolvedValueOnce({
        session_id: 'session-a', archive_bound: true, revision: 'a1', total: 6,
        has_more: true, next_before: 2,
        items: [
          { id: 'q2', role: 'user', content: 'q2', ordinal: 2 },
          { id: 'a2', role: 'assistant', content: 'a2', ordinal: 3 },
        ],
      })
      .mockResolvedValueOnce({
        session_id: 'session-a', archive_bound: true, revision: 'a1', total: 6,
        has_more: false, next_before: null,
        items: [
          { id: 'q1', role: 'user', content: 'q1', ordinal: 0 },
          { id: 'a1', role: 'assistant', content: 'a1', ordinal: 1 },
        ],
      })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyBefore).toBe(4))

    await useChatStore.getState().loadAllHistory()

    expect(getHistory).toHaveBeenCalledTimes(3)
    expect(getHistory).toHaveBeenLastCalledWith('session-a', expect.objectContaining({
      turns: 60,
      signal: expect.any(AbortSignal),
    }))
    expect(useChatStore.getState().msgs.map((message) => message.content)).toEqual([
      'q1', 'a1', 'q2', 'a2', 'q3', 'a3',
    ])
    expect(useChatStore.getState()).toMatchObject({
      historyHasMore: false,
      historyBefore: null,
      loadingAllHistory: false,
      allHistoryLoadedItems: 4,
      olderHistoryStatus: 'idle',
    })
  })

  it('reports a partial history sweep at the cap without dropping the older-page cursor', async () => {
    const getHistory = vi.spyOn(api, 'getSessionMessages')
    useChatStore.setState({
      sessionId: 'session-a',
      historyStatus: 'ready',
      historyHasMore: true,
      historyBefore: 100,
      msgs: Array.from({ length: 600 }, (_, index) => ({ role: 'user' as const, content: `q${index}` })),
    })

    await useChatStore.getState().loadAllHistory()

    expect(getHistory).not.toHaveBeenCalled()
    expect(useChatStore.getState()).toMatchObject({
      loadingAllHistory: false,
      historyHasMore: true,
      historyBefore: 100,
      allHistoryNotice: expect.stringContaining('加载更早消息'),
    })
    expect(useChatStore.getState().msgs).toHaveLength(600)
  })

  it('bounds inactive session projections and never caches the active session', async () => {
    vi.spyOn(api, 'getSessionMessages').mockImplementation(async (sessionId) => ({
      session_id: sessionId, archive_bound: true, revision: `${sessionId}-revision`,
      items: [{ id: `${sessionId}-message`, role: 'assistant', content: sessionId, ordinal: 0 }],
      total: 1, has_more: false, next_before: null,
    }))

    for (const sessionId of ['session-a', 'session-b', 'session-c', 'session-d', 'session-e']) {
      useChatStore.getState().start(sessionId)
      await vi.waitFor(() => {
        expect(useChatStore.getState()).toMatchObject({ sessionId, historyStatus: 'ready' })
      })
      await new Promise((resolve) => setTimeout(resolve, 2))
    }

    const cachedIds = Object.keys(useChatStore.getState().sessionViews)
    expect(cachedIds).toHaveLength(2)
    expect(cachedIds).not.toContain('session-e')
    expect(cachedIds).not.toContain('session-a')
  })

  it('trims excess archived prefix when active window overflows while preserving historyBefore cursor', () => {
    const history = historyToMessages([
      { id: 'h0', role: 'user', content: 'u0', ordinal: 0 },
      { id: 'h1', role: 'assistant', content: 'a1', ordinal: 1 },
      { id: 'h2', role: 'user', content: 'u2', ordinal: 2 },
      { id: 'h3', role: 'assistant', content: 'a3', ordinal: 3 },
    ])
    const liveTail = [{ role: 'user' as const, content: 'live', source: 'webui', streamId: 's-live' }]
    const trimmed = pruneActiveMessagesWindow([...history, ...liveTail], false, null, { maxMsgs: 3, maxChars: 100_000 })

    expect(trimmed.msgs.map((m) => m.content)).toEqual(['u2', 'a3', 'live'])
    expect(trimmed.historyHasMore).toBe(true)
    expect(trimmed.historyBefore).toBe(2)

    const fullyEvicted = pruneActiveMessagesWindow([...history, ...liveTail], false, null, { maxMsgs: 1, maxChars: 100_000 })
    expect(fullyEvicted.msgs.map((m) => m.content)).toEqual(['live'])
    expect(fullyEvicted.historyHasMore).toBe(true)
    expect(fullyEvicted.historyBefore).toBe(4)
  })

  it('does not triple-count content, turnSegments, and segments when checking active window char budget', () => {
    const bigBody = 'x'.repeat(600_000)
    const history = historyToMessages([
      { id: 'h0', role: 'user', content: 'q0', ordinal: 0, run_id: 'r0' },
      { id: 'h1', role: 'assistant', content: bigBody, turn_segs: [bigBody], ordinal: 1, run_id: 'r0' },
      { id: 'h2', role: 'user', content: 'q1', ordinal: 2, run_id: 'r1' },
      { id: 'h3', role: 'assistant', content: bigBody, turn_segs: [bigBody], ordinal: 3, run_id: 'r1' },
    ])
    // True content is ~1.2M chars (NOT 3.6M); must stay intact inside a 1.5M char budget.
    const kept = pruneActiveMessagesWindow(history, true, 0, { maxMsgs: 50, maxChars: 1_500_000 })
    expect(kept.msgs).toHaveLength(4)
    expect(kept.historyBefore).toBe(0)
  })

  it('drops a deleted current session before another switch can cache it again', async () => {
    vi.spyOn(api, 'getSessionMessages').mockImplementation(async (sessionId) => ({
      session_id: sessionId, archive_bound: true, revision: `${sessionId}-revision`,
      items: [], total: 0, has_more: false, next_before: null,
    }))

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    useChatStore.getState().dropSessionView('session-a')
    useChatStore.getState().start('session-b')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    expect(useChatStore.getState().sessionViews['session-a']).toBeUndefined()
  })

  it('extracts structured HttpError detail for historyError and olderHistoryError', async () => {
    vi.spyOn(api, 'getSessionMessages').mockRejectedValueOnce(
      new HttpError(500, { detail: '存档索引损坏' }),
    )

    useChatStore.getState().start('session-err')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('history_error'))
    expect(useChatStore.getState().historyError).toBe('存档索引损坏')

    vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({
        session_id: 'session-older-err',
        archive_bound: true,
        revision: 'rev-1',
        total: 4,
        has_more: true,
        next_before: 2,
        items: [{ id: 'q2', role: 'user', content: 'q2', ordinal: 2 }],
      })
      .mockRejectedValueOnce(new HttpError(503, { detail: '分页服务忙' }))

    useChatStore.getState().start('session-older-err')
    await vi.waitFor(() => expect(useChatStore.getState().historyBefore).toBe(2))
    await useChatStore.getState().loadOlderHistory()

    expect(useChatStore.getState().olderHistoryStatus).toBe('error')
    expect(useChatStore.getState().olderHistoryError).toBe('分页服务忙')
  })

  it('preserves summary fields, outline, tail-append stability, and random range jump', async () => {
    const getHistory = vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({
        session_id: 'session-prog',
        archive_bound: true,
        revision: 'rev-10',
        total: 10,
        has_more: true,
        next_before: 8,
        outline: [
          { index: 0, ordinal: 0, label: 'q0' },
          { index: 1, ordinal: 2, label: 'q1' },
          { index: 4, ordinal: 8, label: 'q4' },
        ],
        items: [
          { id: 'q4', role: 'user', content: 'q4', ordinal: 8 },
          {
            id: 'a4',
            role: 'assistant',
            content: 'conclusion 4',
            ordinal: 9,
            summary_mode: true,
            process_turn_count: 3,
            process_turns: [],
          },
        ],
      })
      .mockResolvedValueOnce({
        session_id: 'session-prog',
        archive_bound: true,
        revision: 'rev-12',
        total: 12,
        has_more: true,
        next_before: 4,
        items: [
          { id: 'q2', role: 'user', content: 'q2', ordinal: 4 },
          { id: 'a2', role: 'assistant', content: 'a2', ordinal: 5, summary_mode: true, process_turn_count: 1 },
        ],
      })
      .mockResolvedValueOnce({
        session_id: 'session-prog',
        archive_bound: true,
        revision: 'rev-12',
        total: 12,
        has_more: false,
        next_before: null,
        items: [
          { id: 'q0', role: 'user', content: 'q0', ordinal: 0 },
          { id: 'a0', role: 'assistant', content: 'a0', ordinal: 1, summary_mode: true, process_turn_count: 2 },
        ],
      })

    useChatStore.getState().start('session-prog')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    expect(useChatStore.getState().historyOutline).toHaveLength(3)
    expect(useChatStore.getState().msgs[1]).toMatchObject({
      summaryMode: true,
      processTurnCount: 3,
      content: 'conclusion 4',
    })

    // Tail append grew total 10 -> 12 & changed revision -> keeps loaded turns non-destructively
    await useChatStore.getState().loadOlderHistory()
    expect(getHistory).toHaveBeenCalledTimes(2)
    expect(useChatStore.getState().msgs.map((m) => m.ordinal)).toEqual([4, 5, 8, 9])

    // Disjoint jump to ordinal 0 replaces the archive window contiguously and exposes historyAfter
    const jumped = await useChatStore.getState().loadHistoryRange(0)
    expect(jumped).toBe(true)
    expect(useChatStore.getState().msgs.map((m) => m.ordinal)).toEqual([0, 1])
    expect(useChatStore.getState().historyHasMore).toBe(false)
    expect(useChatStore.getState().historyHasMoreAfter).toBe(true)
    expect(useChatStore.getState().historyAfter).toBe(2)
  })

  it('keeps chatStore history contiguous and bounded across repeated far jumps with bidirectional paging', async () => {
    vi.spyOn(api, 'getSessionMessages').mockImplementation(async (_sid, opts = {}) => {
      const turns = opts.turns ?? 60
      const start = opts.start !== undefined ? opts.start : Math.max(0, 1000 - turns * 2)
      const end = Math.min(1000, start + turns * 2)
      const items = Array.from({ length: end - start }, (_, idx) => {
        const ord = start + idx
        return {
          id: `m-${ord}`,
          role: (ord % 2 === 0 ? 'user' : 'assistant') as 'user' | 'assistant',
          content: `msg-${ord}`,
          ordinal: ord,
          summary_mode: ord % 2 === 1,
          process_turn_count: 1,
        }
      })
      return {
        session_id: 'session-bounded',
        archive_bound: true,
        revision: 'rev-1000',
        total: 1000,
        has_more: start > 0,
        next_before: start > 0 ? start : null,
        next_after: end < 1000 ? end : null,
        items,
      }
    })

    useChatStore.getState().start('session-bounded')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    expect(useChatStore.getState().msgs).toHaveLength(120)
    expect(useChatStore.getState().historyHasMoreAfter).toBe(false)

    // Jump across 6 far-apart regions: window stays strictly contiguous and bounded (<= MAX_ACTIVE_SESSION_MSGS)
    for (const targetOrd of [0, 200, 400, 600, 100, 0]) {
      await useChatStore.getState().loadHistoryRange(targetOrd, 60)
      const st = useChatStore.getState()
      expect(st.msgs.length).toBeLessThanOrEqual(300)
      const ords = st.msgs.map((m) => m.ordinal!)
      for (let i = 1; i < ords.length; i += 1) {
        expect(ords[i] - ords[i - 1]).toBe(1)
      }
    }

    // Step 5 loaded [100..219], Step 6 loaded [0..119] -> overlapping merge yields contiguous [0..219]
    expect(useChatStore.getState().historyHasMore).toBe(false)
    expect(useChatStore.getState().historyHasMoreAfter).toBe(true)
    expect(useChatStore.getState().historyAfter).toBe(220)

    // Forward auto-paging loads [220..339] and trims prefix to stay within MAX_ACTIVE_SESSION_MSGS (300)
    await useChatStore.getState().loadNewerHistory()
    expect(useChatStore.getState().msgs.length).toBeLessThanOrEqual(300)
    expect(useChatStore.getState().msgs.at(-1)?.ordinal).toBe(339)
    expect(useChatStore.getState().historyHasMore).toBe(true)
    expect(useChatStore.getState().historyAfter).toBe(340)

    // Jump back to latest tail restores historyHasMoreAfter=false
    await useChatStore.getState().loadLatestHistory()
    expect(useChatStore.getState().historyHasMoreAfter).toBe(false)
    expect(useChatStore.getState().msgs[0].ordinal).toBe(880)
    expect(useChatStore.getState().msgs.at(-1)?.ordinal).toBe(999)
  })
})


describe('chat_error_retry notice bubble reuse', () => {
  beforeEach(() => {
    FakeWebSocket.instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    useChatStore.setState({
      msgs: [],
      conn: 'connecting',
      streaming: false,
      historyStatus: 'idle',
      historyError: null,
      historyRevision: null,
      historyHasMore: false,
      historyBefore: null,
      olderHistoryStatus: 'idle',
      olderHistoryError: null,
      sock: null,
      sessionId: null,
      sessionViews: {},
    })
  })

  afterEach(() => {
    useChatStore.getState().teardown()
    vi.unstubAllGlobals()
  })

  function notices() {
    return useChatStore.getState().msgs.filter((m) => m.recoveryNotice !== undefined)
  }

  it('reuses one bubble across multiple live retries instead of appending', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-retry',
      archive_bound: true,
      revision: 'r1',
      items: [],
    })
    useChatStore.getState().start('session-retry')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    const sock = FakeWebSocket.instances.at(-1)!
    sock.emit({ type: 'started', stream_id: 'r-a1', source: 'chat_error_retry', logical_id: 'turn-1', retry_attempt: 1, retry_max: 3, retry_reason: 'timeout' } as never)
    sock.emit({ type: 'done', stream_id: 'r-a1', source: 'chat_error_retry', logical_id: 'turn-1', retry_attempt: 1, retry_max: 3, content: '' } as never)
    sock.emit({ type: 'retry', stream_id: 'turn-1', source: 'chat_error_retry', logical_id: 'turn-1', attempt: 2, max_attempts: 3, retry_reason: 'timeout' } as never)
    sock.emit({ type: 'started', stream_id: 'r-a2', source: 'chat_error_retry', logical_id: 'turn-1', retry_attempt: 2, retry_max: 3, retry_reason: 'timeout' } as never)
    sock.emit({ type: 'retry_exhausted', stream_id: 'turn-1', source: 'chat_error_retry', logical_id: 'turn-1', max_attempts: 3, retry_reason: 'timeout' } as never)

    const list = notices()
    expect(list).toHaveLength(1)
    expect(list[0].logicalId).toBe('turn-1')
    expect(list[0].recoveryNotice).toContain('上限（3/3）')
    expect(list[0].recoveryNotice).toContain('timeout')
  })

  it('flags retryPending during the backoff window so the stop action stays available', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-retry',
      archive_bound: true,
      revision: 'r1',
      items: [],
    })
    useChatStore.getState().start('session-retry')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    const sock = FakeWebSocket.instances.at(-1)!
    // Backoff scheduled while the run itself is already terminal: the
    // coordinator reports idle, but the stop button must stay usable.
    sock.emit({ type: 'retry_scheduled', stream_id: 'turn-p', source: 'user', logical_id: 'turn-p', attempt: 1, max_attempts: 3, delay_seconds: 4, retry_reason: 'timeout' } as never)
    expect(useChatStore.getState().retryPending).toBe(true)
    expect(useChatStore.getState().streaming).toBe(false)

    // Resubmit begins -> the pending flag clears as the stream goes live.
    sock.emit({ type: 'retry', stream_id: 'turn-p', source: 'user', logical_id: 'turn-p', attempt: 1, max_attempts: 3, retry_reason: 'timeout' } as never)
    sock.emit({ type: 'started', stream_id: 'r-p1', source: 'chat_error_retry', logical_id: 'turn-p', retry_attempt: 1, retry_max: 3, retry_reason: 'timeout' } as never)
    expect(useChatStore.getState().retryPending).toBe(false)

    // Aborting during a later backoff window also clears the flag.
    sock.emit({ type: 'done', stream_id: 'r-p1', source: 'chat_error_retry', logical_id: 'turn-p', retry_attempt: 1, retry_max: 3, content: '' } as never)
    sock.emit({ type: 'retry_scheduled', stream_id: 'turn-p', source: 'user', logical_id: 'turn-p', attempt: 2, max_attempts: 3, delay_seconds: 8, retry_reason: 'timeout' } as never)
    expect(useChatStore.getState().retryPending).toBe(true)
    sock.emit({ type: 'aborted', stream_id: 'r-p1', source: 'chat_error_retry', logical_id: 'turn-p' } as never)
    expect(useChatStore.getState().retryPending).toBe(false)
  })

  it('shows one countdown bubble for retry_scheduled and rewrites it when the retry starts', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-sched',
      archive_bound: true,
      revision: 'c1',
      items: [],
    })
    useChatStore.getState().start('session-sched')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    const sock = FakeWebSocket.instances.at(-1)!
    sock.emit({ type: 'retry_scheduled', stream_id: 'turn-9', source: 'user', logical_id: 'turn-9', attempt: 1, max_attempts: 3, delay_seconds: 4, retry_reason: 'timeout' } as never)
    let list = notices()
    expect(list).toHaveLength(1)
    expect(list[0].logicalId).toBe('turn-9')
    expect(list[0].recoveryNotice).toContain('约 4s')
    expect(list[0].recoveryNotice).toContain('（1/3）')

    sock.emit({ type: 'retry', stream_id: 'turn-9', source: 'user', logical_id: 'turn-9', attempt: 1, max_attempts: 3, retry_reason: 'timeout' } as never)
    sock.emit({ type: 'started', stream_id: 'r-a9', source: 'chat_error_retry', logical_id: 'turn-9', retry_attempt: 1, retry_max: 3, retry_reason: 'timeout' } as never)
    list = notices()
    expect(list).toHaveLength(1)
    expect(list[0].recoveryNotice).not.toContain('约 4s')
  })

  it('merges same-turn retry streams from a snapshot into a single bubble', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-snap',
      archive_bound: true,
      revision: 's1',
      items: [],
    })
    useChatStore.getState().start('session-snap')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    FakeWebSocket.instances.at(-1)!.emit({
      type: 'snapshot',
      streams: [
        { stream_id: 'q1', source: 'webui', query: 'hello', content: 'world', done: true, started_at: 1_000, finished_at: 2_000 },
        { stream_id: 'sr-a1', source: 'chat_error_retry', query: '', content: '', done: true, started_at: 3_000, finished_at: 4_000, logical_id: 'turn-9', retry_attempt: 1, retry_max: 3, retry_reason: 'connection' },
        { stream_id: 'sr-a2', source: 'chat_error_retry', query: '', content: '', done: false, started_at: 5_000, finished_at: 0, logical_id: 'turn-9', retry_attempt: 2, retry_max: 3, retry_reason: 'connection' },
      ],
    } as never)

    // Snapshot application is deferred past the next paint in the store.
    await vi.waitFor(() => expect(notices()).toHaveLength(1))
    const list = notices()
    expect(list).toHaveLength(1)
    expect(list[0].logicalId).toBe('turn-9')
    expect(list[0].recoveryNotice).toContain('进行中（2/3 · connection）')
    // The ongoing retry is a segment inside the same logical answer.
    expect(
      useChatStore.getState().msgs.some((m) => m.logicalId === 'turn-9' && m.streaming && m.segments?.some((p) => p.streamId === 'sr-a2')),
    ).toBe(true)
  })

  it('keeps separate bubbles for different logical turns', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-two',
      archive_bound: true,
      revision: 't1',
      items: [],
    })
    useChatStore.getState().start('session-two')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    const sock = FakeWebSocket.instances.at(-1)!
    sock.emit({ type: 'retry', stream_id: 't-a', source: 'chat_error_retry', logical_id: 'turn-a', attempt: 1, max_attempts: 3, retry_reason: 'server' } as never)
    sock.emit({ type: 'retry', stream_id: 't-b', source: 'chat_error_retry', logical_id: 'turn-b', attempt: 1, max_attempts: 3, retry_reason: 'ssl' } as never)

    const list = notices()
    expect(list.map((m) => m.logicalId)).toEqual(['turn-a', 'turn-b'])
  })
})


describe('pushSystem stable bubbles', () => {
  it('reuses one bubble per stableKey while plain pushes keep appending', () => {
    useChatStore.setState({ msgs: [] })
    const { pushSystem } = useChatStore.getState()
    pushSystem('_已切换到 [1] gpt-x_', noticeKeys.llmSwitch)
    pushSystem('_已切换到 [2] claude-y_', noticeKeys.llmSwitch)
    pushSystem('_一次性提示，不合并_')
    pushSystem('_切换项目失败：boom_', noticeKeys.projectSwitchFail)
    pushSystem('_再次切换项目失败：bam_', noticeKeys.projectSwitchFail)

    const msgs = useChatStore.getState().msgs
    expect(msgs).toHaveLength(3)
    expect(msgs.map((m) => m.streamId)).toEqual(['sys:llm-switch', undefined, 'sys:project-switch-fail'])
    expect(msgs[0].content).toBe('_已切换到 [2] claude-y_')
    expect(msgs[0].source).toBe('system')
    expect(msgs[2].content).toBe('_再次切换项目失败：bam_')
  })
})

describe('manual stop projection', () => {
  const streamingMsg = {
    role: 'assistant' as const,
    content: '🛠️ Tool: `code_run`  📥 args:\n````text\n{"cwd":"."}\n````',
    streamId: 's1',
    source: 'webui' as const,
    streaming: true,
    timestamp: 1,
    finishedAt: null,
  }

  it('marks the stopped fact without touching content', () => {
    const afterAbort = applyEvent([streamingMsg], { type: 'aborted' } as never)
    expect(afterAbort).toHaveLength(1)
    expect(afterAbort[0].streaming).toBe(false)
    // stopped 是字段不是内容修饰：content 保持服务端原文
    expect(afterAbort[0].stopped).toBe(true)
    expect(afterAbort[0].content).toBe(streamingMsg.content)
    // 重复 aborted 幂等
    const again = applyEvent(afterAbort, { type: 'aborted' } as never)
    expect(again[0].content).toBe(afterAbort[0].content)
    expect(again[0].stopped).toBe(true)
  })

  it('suppresses the stream_error aftermath right after a manual abort', () => {
    const afterAbort = applyEvent([streamingMsg], { type: 'aborted' } as never)
    const afterError = applyEvent(afterAbort, { type: 'error', stream_id: 's1', code: 'stream_error', detail: 'connection closed' } as never)
    expect(afterError).toHaveLength(1)
    expect(afterError.some((m) => m.content.includes('运行错误'))).toBe(false)
  })

  it('replaces content wholesale on the late done and keeps the stopped flag', () => {
    const afterAbort = applyEvent([streamingMsg], { type: 'aborted' } as never)
    // done 的 content 是服务端全量最终文本：整体替换（回归：cf签到 停止后
    // 补发 done 把内容翻倍，气泡里出现两个 Turn 1）
    const afterDone = applyEvent(afterAbort, { type: 'done', stream_id: 's1', source: 'webui', content: '最终全量内容' } as never)
    expect(afterDone[0].content).toBe('最终全量内容')
    expect(afterDone[0].stopped).toBe(true)
  })

  it('does not resurrect a stopped bubble when a stray next arrives', () => {
    const afterAbort = applyEvent([streamingMsg], { type: 'aborted' } as never)
    const afterStrayNext = applyEvent(afterAbort, { type: 'next', stream_id: 's1', source: 'webui', content: '迟到的累计内容' } as never)
    expect(afterStrayNext[0].streaming).toBe(false)
    expect(afterStrayNext[0].stopped).toBe(true)
    expect(afterStrayNext[0].content).toBe('迟到的累计内容')
  })

  it('still surfaces genuine errors when no abort happened', () => {
    // 用全新 stream：别的流被手动停过不影响这里的真错误
    const afterError = applyEvent([{ ...streamingMsg, streamId: 'fresh-1' }], { type: 'error', stream_id: 'fresh-1', code: 'llm_refused', detail: 'boom' } as never)
    expect(afterError.some((m) => m.content.includes('运行错误（llm_refused）'))).toBe(true)
  })
})

describe('chatStore viewport resume handoff', () => {
  beforeEach(() => {
    FakeWebSocket.instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket)
    useChatStore.setState({
      msgs: [],
      conn: 'connecting',
      streaming: false,
      historyStatus: 'idle',
      historyError: null,
      historyRevision: null,
      historyHasMore: false,
      historyBefore: null,
      olderHistoryStatus: 'idle',
      olderHistoryError: null,
      sock: null,
      sessionId: null,
      sessionViews: {},
      resumePolicy: 'open-latest',
      projectionReady: false,
    })
  })

  afterEach(() => {
    useChatStore.getState().teardown()
    vi.unstubAllGlobals()
  })

  it('parks a running session as follow-latest and re-gates it on the next replay_done', async () => {
    vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({
        session_id: 'session-a', archive_bound: true, revision: 'a1',
        items: [{ id: 'a-message', role: 'assistant', content: 'cached A', ordinal: 1 }],
      })
      .mockResolvedValueOnce({
        session_id: 'session-b', archive_bound: true, revision: 'b1',
        items: [{ id: 'b-message', role: 'assistant', content: 'cached B', ordinal: 1 }],
      })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    const socketA = FakeWebSocket.instances.at(-1)!
    socketA.emit({ type: 'replay_done' })
    await vi.waitFor(() => expect(useChatStore.getState().projectionReady).toBe(true))
    socketA.emit({ type: 'next', stream_id: 'a-live', content: 'running answer' })
    await vi.waitFor(() => expect(useChatStore.getState().streaming).toBe(true))

    useChatStore.getState().start('session-b')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    expect(useChatStore.getState().sessionViews['session-a']).toMatchObject({
      resumePolicy: 'follow-latest',
      streaming: true,
      projectionReady: true,
    })

    useChatStore.getState().start('session-a')
    expect(useChatStore.getState()).toMatchObject({
      sessionId: 'session-a',
      resumePolicy: 'follow-latest',
      projectionReady: false,
    })

    const resumed = FakeWebSocket.instances.at(-1)!
    expect(resumed.url).toContain('session-a')
    resumed.emit({ type: 'replay_done' })
    await vi.waitFor(() => expect(useChatStore.getState().projectionReady).toBe(true))
  })

  it('clears the cursor and the projection barrier on resync_required', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-a', archive_bound: true, revision: 'a1', items: [],
    })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    const first = FakeWebSocket.instances.at(-1)!
    first.emit({ type: 'next', stream_id: 'a-live', content: 'live', event_id: 7, epoch: 'e1' })
    await vi.waitFor(() => expect(useChatStore.getState().msgs.some((m) => m.content === 'live')).toBe(true))
    first.emit({ type: 'replay_done' })
    await vi.waitFor(() => expect(useChatStore.getState().projectionReady).toBe(true))

    const before = FakeWebSocket.instances.length
    first.emit({ type: 'resync_required' })
    await vi.waitFor(() => expect(FakeWebSocket.instances.length).toBeGreaterThan(before))
    expect(useChatStore.getState().projectionReady).toBe(false)

    const reconnected = FakeWebSocket.instances.at(-1)!
    expect(reconnected.url).not.toContain('after_event_id')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    reconnected.emit({ type: 'replay_done' })
    await vi.waitFor(() => expect(useChatStore.getState().projectionReady).toBe(true))
  })

  it('parks a settled session as restore-position for its next visit', async () => {
    vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({
        session_id: 'session-a', archive_bound: true, revision: 'a1',
        items: [{ id: 'a-message', role: 'assistant', content: 'cached A', ordinal: 1 }],
      })
      .mockResolvedValueOnce({
        session_id: 'session-b', archive_bound: true, revision: 'b1',
        items: [{ id: 'b-message', role: 'assistant', content: 'cached B', ordinal: 1 }],
      })

    useChatStore.getState().start('session-a')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    useChatStore.getState().start('session-b')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    expect(useChatStore.getState().sessionViews['session-a']).toMatchObject({
      resumePolicy: 'restore-position',
    })

    useChatStore.getState().start('session-a')
    expect(useChatStore.getState()).toMatchObject({
      sessionId: 'session-a',
      resumePolicy: 'restore-position',
      projectionReady: false,
    })
  })

  it('caps parked streaming sessionViews at MAX_CACHED_SESSION_VIEWS and settles finished background views', async () => {
    vi.spyOn(api, 'getSessionMessages').mockImplementation(async (sessionId) => ({
      session_id: sessionId,
      archive_bound: true,
      revision: `${sessionId}-rev`,
      items: [],
    }))

    for (const sessionId of ['s1', 's2', 's3', 's4', 's5']) {
      useChatStore.getState().start(sessionId)
      await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
      const sock = FakeWebSocket.instances.at(-1)!
      sock.emit({ type: 'next', stream_id: `${sessionId}-live`, run_id: `${sessionId}-run`, content: 'chunk' })
      await vi.waitFor(() => expect(useChatStore.getState().streaming).toBe(true))
      await new Promise((resolve) => setTimeout(resolve, 2))
    }

    const viewsBeforeSettle = useChatStore.getState().sessionViews
    expect(Object.keys(viewsBeforeSettle)).toEqual(['s4', 's3'])
    expect(viewsBeforeSettle.s4.streaming).toBe(true)

    const runtime = { type: 'session_runtime', session_id: 's4' } as const
    useChatStore.getState().settleInactiveSessionView({
      ...runtime, status: 'error', run_id: 's4-run', stream_id: 's4-live', error: 'abort_timeout',
    })
    expect(useChatStore.getState().sessionViews.s4.streaming).toBe(true)
    useChatStore.getState().settleInactiveSessionView({
      ...runtime, status: 'idle', run_id: null, stream_id: null,
      completed_run_id: 'different-run', outcome: 'failed',
    })
    expect(useChatStore.getState().sessionViews.s4.streaming).toBe(true)
    useChatStore.getState().settleInactiveSessionView({
      ...runtime, status: 'idle', run_id: null, stream_id: null,
      completed_run_id: 's4-run', outcome: 'failed', error: 'run failed',
    })
    const settled = useChatStore.getState().sessionViews.s4
    expect(settled.streaming).toBe(false)
    expect(settled.msgs.find((message) => message.runId === 's4-run')).toMatchObject({ streaming: false })
  })

  it('accepts replayed chat:done conclusion after a parked session finishes in the background', async () => {
    vi.spyOn(api, 'getSessionMessages').mockImplementation(async (sessionId) => ({
      session_id: sessionId,
      archive_bound: true,
      revision: `${sessionId}-rev`,
      items: [],
    }))

    useChatStore.getState().start('s1')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    const s1Sock = FakeWebSocket.instances.at(-1)!
    s1Sock.emit({ type: 'replay_done', session_id: 's1', event_id: 10, epoch: 'e1' })
    s1Sock.emit({
      type: 'started',
      stream_id: 'st-1',
      run_id: 'run-1',
      logical_id: 'st-1',
      source: 'webui',
      query: '文件在哪里',
      event_id: 11,
      epoch: 'e1',
    })
    s1Sock.emit({
      type: 'next',
      stream_id: 'st-1',
      run_id: 'run-1',
      logical_id: 'st-1',
      source: 'webui',
      content: '\n**LLM Running (Turn 1) ...**\n\n',
      event_id: 12,
      epoch: 'e1',
    })
    await vi.waitFor(() => expect(useChatStore.getState().streaming).toBe(true))

    // User switches away before the reply finishes, parking s1 in sessionViews.
    useChatStore.getState().start('s2')
    await vi.waitFor(() => expect(useChatStore.getState().sessionId).toBe('s2'))
    expect(useChatStore.getState().sessionViews.s1?.streaming).toBe(true)

    // The background run finishes and broadcasts global session:runtime (idle).
    useChatStore.getState().settleInactiveSessionView({
      type: 'session_runtime',
      session_id: 's1',
      status: 'idle',
      run_id: null,
      stream_id: null,
      completed_run_id: 'run-1',
      outcome: 'completed',
    })
    const parked = useChatStore.getState().sessionViews.s1
    expect(parked.streaming).toBe(false)
    expect(parked.msgs.find((m) => m.runId === 'run-1' && m.role === 'assistant')?.outcome).toBeUndefined()

    // Switching back resumes the cached view and replays chat:done before snapshot.
    useChatStore.getState().start('s1')
    const s1Reconnect = FakeWebSocket.instances.at(-1)!
    const finalText = '\n**LLM Running (Turn 1) ...**\n\n <summary>已定位文件。</summary>\n\n完整路径：`D:\\study\\GA\\temp\\pelican.html`\n\n'
    s1Reconnect.emit({
      type: 'done',
      stream_id: 'st-1',
      run_id: 'run-1',
      logical_id: 'st-1',
      source: 'webui',
      content: finalText,
      turn_segs: [finalText],
      event_id: 15,
      epoch: 'e1',
    })
    s1Reconnect.emit({
      type: 'snapshot',
      session_id: 's1',
      status: 'idle',
      run_id: null,
      stream_id: null,
      completed_run_id: 'run-1',
      outcome: 'completed',
      runtime: {
        session_id: 's1',
        status: 'idle',
        run_id: null,
        stream_id: null,
        completed_run_id: 'run-1',
        outcome: 'completed',
      },
      streams: [],
      active_message: null,
      epoch: 'e1',
    })
    s1Reconnect.emit({ type: 'replay_done', session_id: 's1', event_id: 16, epoch: 'e1' })

    const assistant = useChatStore.getState().msgs.find((m) => m.runId === 'run-1' && m.role === 'assistant')
    expect(assistant).toMatchObject({
      content: finalText,
      turnSegments: [finalText],
      streaming: false,
      outcome: 'completed',
      stopped: false,
    })
  })

  it('preserves partial replayed chat:done content when a parked run is cancelled in the background', async () => {
    vi.spyOn(api, 'getSessionMessages').mockImplementation(async (sessionId) => ({
      session_id: sessionId,
      archive_bound: true,
      revision: `${sessionId}-rev`,
      items: [],
    }))

    useChatStore.getState().start('s1')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))
    const s1Sock = FakeWebSocket.instances.at(-1)!
    s1Sock.emit({ type: 'replay_done', session_id: 's1', event_id: 20, epoch: 'e1' })
    s1Sock.emit({
      type: 'started',
      stream_id: 'st-cancel',
      run_id: 'run-cancel',
      logical_id: 'st-cancel',
      source: 'webui',
      query: '长任务',
      event_id: 21,
      epoch: 'e1',
    })
    await vi.waitFor(() => expect(useChatStore.getState().streaming).toBe(true))

    useChatStore.getState().start('s2')
    await vi.waitFor(() => expect(useChatStore.getState().sessionId).toBe('s2'))

    useChatStore.getState().settleInactiveSessionView({
      type: 'session_runtime',
      session_id: 's1',
      status: 'idle',
      run_id: null,
      stream_id: null,
      completed_run_id: 'run-cancel',
      outcome: 'cancelled',
    })

    useChatStore.getState().start('s1')
    const s1Reconnect = FakeWebSocket.instances.at(-1)!
    const partialText = '\n**LLM Running (Turn 1) ...**\n\n <summary>已中断前完成第一步。</summary>\n\n部分结果'
    s1Reconnect.emit({
      type: 'done',
      stream_id: 'st-cancel',
      run_id: 'run-cancel',
      logical_id: 'st-cancel',
      source: 'webui',
      content: partialText,
      turn_segs: [partialText],
      event_id: 22,
      epoch: 'e1',
    })
    s1Reconnect.emit({
      type: 'snapshot',
      session_id: 's1',
      status: 'idle',
      run_id: null,
      stream_id: null,
      completed_run_id: 'run-cancel',
      outcome: 'cancelled',
      runtime: {
        session_id: 's1',
        status: 'idle',
        run_id: null,
        stream_id: null,
        completed_run_id: 'run-cancel',
        outcome: 'cancelled',
      },
      streams: [],
      active_message: null,
      epoch: 'e1',
    })

    const assistant = useChatStore.getState().msgs.find((m) => m.runId === 'run-cancel' && m.role === 'assistant')
    expect(assistant).toMatchObject({
      content: partialText,
      turnSegments: [partialText],
      streaming: false,
      outcome: 'cancelled',
      stopped: true,
    })
  })

  it('reconstructs incremental delta frames seeded from snapshot and cumulative next', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-delta',
      archive_bound: true,
      revision: 'r1',
      items: [],
    })
    useChatStore.getState().start('session-delta')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    const sock = FakeWebSocket.instances.at(-1)!
    expect(sock.url).toContain('delta=1')
    sock.emit({
      type: 'snapshot',
      session_id: 'session-delta',
      status: 'running',
      run_id: 'run-d',
      stream_id: 's-d',
      streams: [{ stream_id: 's-d', run_id: 'run-d', source: 'webui', query: 'hi', content: 'Hel', turn_segs: ['Hel'], done: false, started_at: 1, finished_at: 0 }],
      epoch: 'e1',
    })
    sock.emit({ type: 'next', stream_id: 's-d', run_id: 'run-d', delta: 'lo ', base_len: 3 })
    sock.emit({ type: 'next', stream_id: 's-d', run_id: 'run-d', delta: 'world', base_len: 6, turn_segs: ['Hello ', 'world'] })
    sock.emit({ type: 'done', stream_id: 's-d', run_id: 'run-d', content: 'Hello world!', turn_segs: ['Hello ', 'world!'] })

    await vi.waitFor(() => {
      const assistant = useChatStore.getState().msgs.find((m) => m.role === 'assistant')
      expect(assistant?.content).toBe('Hello world!')
      expect(assistant?.streaming).toBe(false)
      expect(assistant?.turnSegments).toEqual(['Hello ', 'world!'])
    })
  })

  it('does not lock a running session into stopped summary mode when view=summary reports a dangling tool turn', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-summary-live',
      archive_bound: true,
      revision: 'r1',
      items: [
        { id: 'u1', role: 'user', content: '检查更新', ordinal: 0, run_id: 'run-live', timestamp: '2026-12-14T11:17:20' },
        {
          id: 'a1',
          role: 'assistant',
          content: '正在读取源码',
          ordinal: 1,
          run_id: 'run-live',
          outcome: null,
          summary_mode: true,
          stopped: true,
          process_turns: [{ turn: 1, summary: '正在读取源码' }],
          process_turn_count: 1,
          timestamp: '2026-12-14T11:17:25',
        },
      ],
    } as never)

    useChatStore.getState().start('session-summary-live')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    // Even before live chunks arrive, dangling archive heuristic must not claim manual stop.
    let assistant = useChatStore.getState().msgs.find((m) => m.role === 'assistant')
    expect(assistant?.stopped).toBe(false)
    expect(assistant?.summaryDangling).toBe(true)

    const sock = FakeWebSocket.instances.at(-1)!
    const turn1 = '**LLM Running (Turn 1) ...**\n<summary>正在读取源码</summary>\n🛠️ Tool: `file_read`\n'
    const turn2 = '**LLM Running (Turn 2) ...**\n<summary>输出结论</summary>\n完整分析内容。'
    sock.emit({
      type: 'snapshot',
      session_id: 'session-summary-live',
      status: 'running',
      run_id: 'run-live',
      stream_id: 's-live',
      runtime: { session_id: 'session-summary-live', status: 'running', run_id: 'run-live', stream_id: 's-live' },
      streams: [{ stream_id: 's-live', run_id: 'run-live', source: 'webui', query: '检查更新', content: turn1, turn_segs: [turn1], done: false, started_at: 1, finished_at: 0 }],
      epoch: 'e1',
    })
    sock.emit({
      type: 'next',
      stream_id: 's-live',
      run_id: 'run-live',
      delta: turn2,
      base_len: turn1.length,
      turn_segs: [turn1, turn2],
    })

    await vi.waitFor(() => {
      assistant = useChatStore.getState().msgs.find((m) => m.role === 'assistant')
      expect(assistant?.streaming).toBe(true)
      expect(assistant?.stopped).toBe(false)
      expect(assistant?.summaryMode).toBeUndefined()
      expect(assistant?.summaryDangling).toBeUndefined()
      expect(assistant?.content).toBe(turn1 + turn2)
      expect(assistant?.content).not.toMatch(/^正在读取源码/)
    })
  })

  it('drops stale non-history turns on rewound reload so rewritten archive history never duplicates or scrambles', async () => {
    const getMessages = vi.spyOn(api, 'getSessionMessages')
      .mockResolvedValueOnce({
        session_id: 'session-rw',
        archive_bound: true,
        revision: 'rev-1',
        items: [
          { id: 'u0', role: 'user', content: 'old question', ordinal: 0, timestamp: '2026-12-10T10:00:00' },
          { id: 'a0', role: 'assistant', content: 'old answer', ordinal: 1, timestamp: '2026-12-10T10:00:05' },
        ],
      })
      .mockResolvedValueOnce({
        session_id: 'session-rw',
        archive_bound: true,
        revision: 'rev-2',
        // Rewritten archive stamps all remaining turns with rewind time and drops invalidated run_id.
        items: [
          { id: 'u0', role: 'user', content: 'old question', ordinal: 0, timestamp: '2026-12-14T10:29:17' },
          { id: 'a0', role: 'assistant', content: 'old answer', ordinal: 1, timestamp: '2026-12-14T10:29:17' },
          { id: 'u1', role: 'user', content: 'kept session turn', ordinal: 2, timestamp: '2026-12-14T10:29:17' },
          { id: 'a1', role: 'assistant', content: 'kept session reply', ordinal: 3, timestamp: '2026-12-14T10:29:17' },
        ],
      })

    useChatStore.getState().start('session-rw')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    const sock = FakeWebSocket.instances.at(-1)!
    // Two live turns completed in this session; rewind drops only the second (`s2`).
    sock.emit({ type: 'started', stream_id: 's1', run_id: 'run-1', source: 'webui', query: 'kept session turn', ts: 1700000000 })
    sock.emit({ type: 'done', stream_id: 's1', run_id: 'run-1', source: 'webui', content: 'kept session reply' })
    sock.emit({ type: 'started', stream_id: 's2', run_id: 'run-2', source: 'webui', query: 'dropped turn', ts: 1700000100 })
    sock.emit({ type: 'done', stream_id: 's2', run_id: 'run-2', source: 'webui', content: 'dropped reply' })

    const beforeRewindVersion = useChatStore.getState().rewindVersion
    sock.emit({ type: 'rewound', session_id: 'session-rw', removed_sids: ['s2'], kept: 2, history_lines: 4, event_id: 50, epoch: 'e1' })
    useChatStore.getState().pushSystem('_已回退 1 轮（保留 2 轮）。_', noticeKeys.rollback)

    await vi.waitFor(() => {
      expect(getMessages).toHaveBeenCalledTimes(2)
      expect(useChatStore.getState().historyStatus).toBe('ready')
      expect(useChatStore.getState().historyRevision).toBe('rev-2')
    })

    const state = useChatStore.getState()
    expect(state.rewindVersion).toBeGreaterThan(beforeRewindVersion)
    expect(state.msgs.map((m) => m.content)).toEqual([
      'old question',
      'old answer',
      'kept session turn',
      'kept session reply',
      '_已回退 1 轮（保留 2 轮）。_',
    ])
  })

  it('reconnects to self-heal if a delta frame base_len drifts instead of freezing', async () => {
    vi.spyOn(api, 'getSessionMessages').mockResolvedValue({
      session_id: 'session-drift',
      archive_bound: true,
      revision: 'r1',
      items: [],
    })
    useChatStore.getState().start('session-drift')
    await vi.waitFor(() => expect(useChatStore.getState().historyStatus).toBe('ready'))

    const firstSock = FakeWebSocket.instances.at(-1)!
    firstSock.emit({
      type: 'snapshot',
      session_id: 'session-drift',
      status: 'running',
      run_id: 'run-drift',
      stream_id: 's-drift',
      streams: [{ stream_id: 's-drift', run_id: 'run-drift', source: 'webui', query: 'hi', content: '🛠️ abc', done: false, started_at: 1, finished_at: 0 }],
      epoch: 'e1',
    })
    const beforeCount = FakeWebSocket.instances.length
    // Intentional wrong base_len (simulating drift) must trigger reconnect rather than silent freeze.
    firstSock.emit({ type: 'next', stream_id: 's-drift', run_id: 'run-drift', delta: 'def', base_len: 999 })
    expect(FakeWebSocket.instances.length).toBe(beforeCount + 1)
  })

  it('keeps aborted snapshots non-streaming across streams, active_message, and repeated merges', () => {
    const streamSnap = mergeSessionSnapshot([], {
      type: 'snapshot',
      session_id: 's-abort',
      status: 'error',
      run_id: 'run-abort',
      stream_id: 's-main',
      streams: [{
        stream_id: 's-main',
        run_id: 'run-abort',
        source: 'webui',
        query: 'stop now',
        content: 'partial reply',
        done: false,
        aborted: true,
        started_at: 100,
        finished_at: 0,
      }],
    })
    const streamReply = streamSnap.find((m) => m.role === 'assistant')
    expect(streamReply).toMatchObject({
      content: 'partial reply',
      streaming: false,
      stopped: true,
    })

    const activeSnap = mergeSessionSnapshot([], {
      type: 'snapshot',
      session_id: 's-abort',
      status: 'aborting',
      run_id: 'run-abort-2',
      stream_id: 's-active',
      active_message: {
        stream_id: 's-active',
        run_id: 'run-abort-2',
        source: 'webui',
        content: 'still unwinding',
        done: false,
        aborted: true,
      },
    })
    const activeReply = activeSnap.find((m) => m.role === 'assistant')
    expect(activeReply).toMatchObject({
      content: 'still unwinding',
      streaming: false,
      stopped: true,
    })

    // A later un-annotated snapshot chunk for the already stopped turn must not flip it back to streaming.
    const reMerged = mergeSessionSnapshot(streamSnap, {
      type: 'snapshot',
      session_id: 's-abort',
      status: 'error',
      run_id: 'run-abort',
      stream_id: 's-main',
      streams: [{
        stream_id: 's-main',
        run_id: 'run-abort',
        source: 'webui',
        query: 'stop now',
        content: 'partial reply',
        done: false,
        started_at: 100,
        finished_at: 0,
      }],
    })
    expect(reMerged.find((m) => m.role === 'assistant')).toMatchObject({
      streaming: false,
      stopped: true,
    })
  })
})


describe('native realtime turn structure', () => {
  const first = 'Turn 88 is literal\nfirst body';
  const second = '\nsecond body';
  const content = first + second;
  const event = { type: 'next', stream_id: 'native-physical', run_id: 'native-run', content, turn_segs: [first, second] } as const;

  it('preserves trusted native boundaries on cumulative replay and done', () => {
    const one = applyEvent([], event as never);
    const replay = applyEvent(one, event as never);
    const done = applyEvent(replay, { ...event, type: 'done' } as never);
    expect(done).toHaveLength(1);
    expect(done[0].content).toBe(content);
    expect(done[0].turnSegments).toEqual([first, second]);
    expect(done[0].segments).toHaveLength(1);
    expect(done[0].streaming).toBe(false);
  });

  it('adopts active archive content without duplicating a physical stream', () => {
    const history = historyToMessages([{ id: 'archive-native', role: 'assistant', ordinal: 0,
      content: first, turn_segs: [first], run_id: 'native-run', timestamp: null } as never]);
    const merged = applyEvent(history, event as never);
    expect(merged).toHaveLength(1);
    expect(merged[0].content).toBe(content);
    expect(merged[0].turnSegments).toEqual([first, second]);
    expect(merged[0].segments).toHaveLength(1);
  });

  it('never lets queued live frames override terminal archive boundaries', () => {
    const history = historyToMessages([{ id: 'archive-final', role: 'assistant', ordinal: 0,
      content, turn_segs: [first, second], run_id: 'native-run', outcome: 'completed', timestamp: null } as never]);
    const merged = applyEvent(history, { ...event, content: first, turn_segs: [first] } as never);
    expect(merged).toEqual(history);
  });
});
