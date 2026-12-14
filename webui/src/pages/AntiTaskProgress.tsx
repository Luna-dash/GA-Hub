import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import type { components } from '@/api/generated/schema'
import { ChevronRight } from 'lucide-react'
import clsx from 'clsx'
import { CollapseToLatestButton } from '@/components/CollapseToLatestButton'
import { useConversationCollapse } from '@/components/ConversationCollapse'
import { PathLink } from '@/components/FileCitation'
import { AntiDiffView } from '@/components/AntiDiffView'
import { AntiTaskChecklistDock } from '@/components/AntiTaskChecklistDock'
import { AntiThoughtModeControls, AntiThoughtView, AntiLiveThoughtTicker } from '@/components/AntiThoughtView'

type Step = components['schemas']['AntiStep']
export type AntiTaskStep = components['schemas']['AntiTaskStep']
export type AntiTaskChecklistState = { steps: AntiTaskStep[]; focus: string | null }
export type AntiContextWindowState = { used: number; size: number }
export interface AntiCompactPhaseState {
  phase: string
  detail: string
  state: string
}
export interface AntiTaskProgressMeta {
  stepCount: number
  loaded: boolean
  isError: boolean
  liveProgressCount: number
}
export type AntiEvent =
  | (Omit<components['schemas']['AntiMessageDelta'], 'step'> & { step?: Step | null })
  | (Omit<components['schemas']['AntiStepUpdate'], 'step'> & { step: Step })
  | components['schemas']['AntiStepsUpdate']
  | components['schemas']['AntiContextUpdate']

export const WAIT_BANNER_TOOL_DELAY_MS = 60_000
export const WAIT_BANNER_SLOW_START_DELAY_MS = 20_000

export interface AntiLiveWaitState {
  kind: 'schedule' | 'task' | 'tool' | 'queued' | 'subagent' | 'subagent_blocked'
  title: string
  detail: string
  waitUntilMs: number | null
  source: 'heartbeat' | 'tool' | 'run'
  key?: string
  promoteAfterMs?: number
}

type TimelineStep = Omit<Step, 'text_delta'> & { description: string; image_path?: string | null }

const toolLabels = new Map([
  ['view_file', '读取文件'], ['list_dir', '查看目录'], ['grep_search', '搜索内容'],
  ['find_by_name', '查找文件'], ['run_command', '运行命令'],
  ['replace_file_content', '修改文件'], ['multi_replace_file_content', '批量修改文件'],
  ['write_to_file', '写入文件'], ['runtime_notice', '运行时提示'],
  ['user_steer', '运行中插话纠偏'],
  ['agy_wait', '后台等待'],
  ['schedule', '定时调度'],
  ['manage_task', '后台任务'],
  ['invoke_subagent', '子智能体'],
  ['start_subagent', '子智能体'],
  ['send_message', '子智能体通信'],
  ['command_status', '命令状态'],
  ['compact', '上下文压缩'],
])

function stepLabel(step: TimelineStep) {
  if (step.tool) return toolLabels.get(step.tool) ?? step.tool
  switch (step.kind) {
    case 'thought': return '思考过程'
    case 'planner_response': return '任务计划'
    case 'agent_response': return '生成回复'
    case 'tool_call': return '调用工具'
    case 'user_steer': return '运行中插话纠偏'
    default: return step.kind
  }
}

function stepStatus(state: string) {
  switch (state) {
    case 'ACTIVE': return '进行中'
    case 'DONE': return '已完成'
    case 'FAILED': case 'ERROR': return '失败'
    case 'CANCELLED': case 'CANCELED': return '已取消'
    default: return state
  }
}

type ReplySegment = {
  index: number
  chunks: string[]
  followedByActivity: boolean
  joinedText?: string
  dirty?: boolean
}

function resolveSegmentText(seg: ReplySegment): string {
  if (!seg.dirty && seg.joinedText !== undefined) return seg.joinedText
  const joined = seg.chunks.join('')
  seg.joinedText = joined
  seg.dirty = false
  return joined
}

type EventsAccumulator = {
  count: number
  firstEvent: AntiEvent | undefined
  lastEvent: AntiEvent | undefined
  steps: Map<number, TimelineStep>
  replySegments: ReplySegment[]
  replyByIndex: Map<number, ReplySegment>
  checklist: AntiTaskChecklistState | null
  contextWindow: AntiContextWindowState | null
}

function createEventsAccumulator(): EventsAccumulator {
  return {
    count: 0,
    firstEvent: undefined,
    lastEvent: undefined,
    steps: new Map<number, TimelineStep>(),
    replySegments: [],
    replyByIndex: new Map<number, ReplySegment>(),
    checklist: null,
    contextWindow: null,
  }
}

function applyEventToAccumulator(acc: EventsAccumulator, event: AntiEvent) {
  if (event.type === 'steps.update') {
    acc.checklist = {
      steps: Array.isArray(event.steps) ? event.steps : [],
      focus: typeof event.focus === 'string' && event.focus.trim() ? event.focus.trim() : null,
    }
    return
  }
  if (event.type === 'context.update') {
    if (typeof event.used === 'number' && typeof event.size === 'number' && event.size > 0) {
      acc.contextWindow = { used: event.used, size: event.size }
    }
    return
  }
  if (event.type === 'message.delta') {
    const segIdx = event.step?.index ?? Number.MAX_SAFE_INTEGER
    let seg = acc.replyByIndex.get(segIdx)
    if (!seg) {
      for (const prev of acc.replySegments) {
        if (!prev.followedByActivity && prev.index < segIdx) {
          prev.followedByActivity = true
        }
      }
      seg = { index: segIdx, chunks: [], followedByActivity: false }
      acc.replyByIndex.set(segIdx, seg)
      acc.replySegments.push(seg)
    }
    seg.chunks.push(event.text)
    seg.dirty = true
  }
  if (!event.step) return
  if (
    event.step.kind === 'thought'
    || (event.step.kind === 'tool_call' && event.step.tool !== 'agy_wait' && event.step.tool !== 'compact_phase')
    || event.step.kind === 'user_steer'
  ) {
    for (const seg of acc.replySegments) {
      if (!seg.followedByActivity && seg.index < event.step.index) {
        seg.followedByActivity = true
      }
    }
  }
  const { text_delta, ...update } = event.step
  const previous = acc.steps.get(update.index)
  acc.steps.set(update.index, {
    ...previous,
    ...update,
    description: (previous?.description ?? '') + (text_delta ?? ''),
    command: update.command ?? previous?.command,
    cwd: update.cwd ?? previous?.cwd,
    output: update.output ?? previous?.output,
    exit_code: update.exit_code ?? previous?.exit_code,
    diff: update.diff ?? previous?.diff,
    diff_omitted: update.diff_omitted ?? previous?.diff_omitted,
    detail: update.detail ?? previous?.detail,
    image_path: update.image_path ?? previous?.image_path,
    thought_ticker: update.thought_ticker ?? previous?.thought_ticker,
    thought_summary: update.thought_summary ?? previous?.thought_summary,
  })
}

function snapshotAccumulator(acc: EventsAccumulator) {
  const progressMessages: string[] = []
  let partial = ''
  for (const seg of acc.replySegments) {
    const text = resolveSegmentText(seg)
    if (seg.followedByActivity) {
      const trimmed = text.trim()
      if (trimmed) progressMessages.push(trimmed)
    } else {
      partial += text
    }
  }
  return {
    steps: [...acc.steps.values()],
    partial,
    progressMessages,
    checklist: acc.checklist,
    contextWindow: acc.contextWindow,
  }
}

function collectEventsIncremental(acc: EventsAccumulator, events: AntiEvent[] = []) {
  const canAppend =
    acc.count > 0
    && events.length >= acc.count
    && events[0] === acc.firstEvent
    && events[acc.count - 1] === acc.lastEvent
  let start = 0
  if (canAppend) {
    start = acc.count
  } else {
    acc.steps.clear()
    acc.replySegments.length = 0
    acc.replyByIndex.clear()
    acc.checklist = null
    acc.contextWindow = null
  }
  for (let i = start; i < events.length; i += 1) {
    applyEventToAccumulator(acc, events[i])
  }
  acc.count = events.length
  acc.firstEvent = events[0]
  acc.lastEvent = events.length > 0 ? events[events.length - 1] : undefined
  return snapshotAccumulator(acc)
}

function classifyWaitTool(step: TimelineStep): AntiLiveWaitState | null {
  const tool = (step.tool || '').trim().toLowerCase()
  const key = `tool:${step.index}`
  if (tool.includes('schedule')) {
    return {
      kind: 'schedule',
      title: '正在设置定时等待',
      detail: step.detail?.trim() || '等待后台定时器唤醒…',
      waitUntilMs: null,
      source: 'tool',
      key,
      promoteAfterMs: WAIT_BANNER_TOOL_DELAY_MS,
    }
  }
  if (tool.includes('subagent')) {
    return {
      kind: 'task',
      title: '等待子智能体返回',
      detail: step.detail?.trim() || '子智能体正在执行后台任务…',
      waitUntilMs: null,
      source: 'tool',
      key,
      promoteAfterMs: WAIT_BANNER_TOOL_DELAY_MS,
    }
  }
  if (tool.includes('run_command') || tool.includes('command_status') || step.kind === 'execute' || Boolean(step.command)) {
    return {
      kind: 'tool',
      title: '正在执行命令',
      detail: step.command?.trim() || step.detail?.trim() || '等待命令执行完成…',
      waitUntilMs: null,
      source: 'tool',
      key,
      promoteAfterMs: WAIT_BANNER_TOOL_DELAY_MS,
    }
  }
  return null
}

export function deriveLiveWaitState(steps: TimelineStep[]): AntiLiveWaitState | null {
  // 1. Explicit active `agy_wait` heartbeat takes highest precedence; if closed (`DONE`) or superseded by newer live output, it disappears cleanly.
  for (let i = steps.length - 1; i >= 0; i -= 1) {
    const step = steps[i]
    if (step.tool !== 'agy_wait') continue
    if (step.state !== 'ACTIVE') break
    const hasNewerStreaming = steps
      .slice(i + 1)
      .some(later => later.state === 'ACTIVE' && (later.kind === 'thought' || later.kind === 'agent_response'))
    if (hasNewerStreaming) return null
    const kind: AntiLiveWaitState['kind'] =
      step.wait_kind === 'schedule' ? 'schedule'
        : step.wait_kind === 'subagent_blocked' ? 'subagent_blocked'
        : step.wait_kind === 'subagent' ? 'subagent'
        : step.wait_kind === 'task' ? 'task'
        : 'tool'
    const title =
      kind === 'schedule' ? '定时唤醒等待'
        : kind === 'subagent_blocked' ? '子智能体疑似阻塞'
        : kind === 'subagent' ? '子智能体运行中'
        : kind === 'task' ? '后台任务等待'
        : '后台工具等待'
    const waitUntilMs =
      typeof step.wait_until === 'number' && Number.isFinite(step.wait_until)
        ? step.wait_until * 1000
        : null
    return {
      kind,
      title,
      detail: step.detail?.trim() || '正在等待后台任务完成…',
      waitUntilMs,
      source: 'heartbeat',
      key: `heartbeat:${step.index}`,
      promoteAfterMs: 0,
    }
  }

  // 2. Fallback: if a blocking wait/exec tool is currently ACTIVE and no newer thought/reply is streaming,
  // keep scanning across parallel active tools (do not bail out on concurrent read/search calls).
  for (let i = steps.length - 1; i >= 0; i -= 1) {
    const step = steps[i]
    if (step.tool === 'agy_wait' || step.tool === 'compact_phase') continue
    if (step.state === 'ACTIVE' && (step.kind === 'thought' || step.kind === 'agent_response')) {
      return null
    }
    if (step.state === 'ACTIVE') {
      const classified = classifyWaitTool(step)
      if (classified) return classified
    }
  }
  return null
}

export function deriveCompactPhaseState(steps: TimelineStep[]): AntiCompactPhaseState | null {
  for (let i = steps.length - 1; i >= 0; i -= 1) {
    const step = steps[i]
    if (step.tool !== 'compact_phase' && step.tool !== 'compact') continue
    return {
      phase: step.wait_kind || (step.tool === 'compact' ? 'compacting' : 'preparing'),
      detail: step.detail?.trim() || '',
      state: step.state || 'ACTIVE',
    }
  }
  return null
}

export function usePromotedWaitState(
  wait: AntiLiveWaitState | null,
  startedAtMs?: number | null,
): AntiLiveWaitState | null {
  const waitKey = wait ? (wait.key ?? `${wait.source}:${wait.kind}`) : null
  const thresholdMs = wait ? Math.max(0, wait.promoteAfterMs ?? 0) : 0
  const stableStartedAtMs =
    typeof startedAtMs === 'number' && Number.isFinite(startedAtMs) ? startedAtMs : null

  const [promotedKey, setPromotedKey] = useState<string | null>(() => {
    if (!waitKey) return null
    if (thresholdMs <= 0) return waitKey
    if (stableStartedAtMs !== null && Date.now() - stableStartedAtMs >= thresholdMs) return waitKey
    return null
  })

  useEffect(() => {
    if (!waitKey) {
      setPromotedKey(null)
      return
    }
    const elapsedMs = stableStartedAtMs !== null ? Math.max(0, Date.now() - stableStartedAtMs) : 0
    const remainingMs = thresholdMs <= 0
      ? 0
      : stableStartedAtMs !== null
        ? Math.min(thresholdMs, Math.max(0, thresholdMs - elapsedMs))
        : thresholdMs
    if (remainingMs <= 0) {
      setPromotedKey(waitKey)
      return
    }
    setPromotedKey(prev => (prev === waitKey ? prev : null))
    const timer = window.setTimeout(() => setPromotedKey(waitKey), remainingMs)
    return () => window.clearTimeout(timer)
  }, [waitKey, thresholdMs, stableStartedAtMs])

  if (!wait || !waitKey) return null
  if (thresholdMs <= 0 || promotedKey === waitKey) return wait
  if (stableStartedAtMs !== null && Date.now() - stableStartedAtMs >= thresholdMs) return wait
  return null
}

function splitDescriptionParagraphs(text: string): string[] {
  return text
    .replace(/\r\n?/g, '\n')
    .trim()
    .split(/\n[ \t]*\n+/)
    .map(paragraph => paragraph.trim())
    .filter(Boolean)
}

function isRedundantDetail(label: string, detail: string): boolean {
  const normLabel = label.trim().replace(/\\/g, '/').replace(/[`'"]/g, ' ').toLowerCase()
  const normDetail = detail.trim().replace(/\\/g, '/').toLowerCase()
  if (!normLabel || !normDetail) return false
  if (normLabel === normDetail || normLabel.includes(normDetail)) return true
  if (normLabel.endsWith('...')) {
    const prefix = normLabel.slice(0, -3).trim()
    const lastSpace = prefix.lastIndexOf(' ')
    const pathPart = lastSpace >= 0 ? prefix.slice(lastSpace + 1) : prefix
    if (pathPart.length >= 6 && normDetail.startsWith(pathPart)) return true
  }
  const base = normDetail.split('/').filter(Boolean).pop() ?? ''
  if (base.length >= 3 && (
    normLabel === base
    || normLabel.endsWith(`/${base}`)
    || normLabel.endsWith(` ${base}`)
    || normLabel.includes(`/${base}`)
    || normLabel.includes(` ${base}`)
    || (base.includes('.') && normLabel.includes(base))
  )) {
    return true
  }
  return false
}

function TerminalOutputPre({ output, active }: { output: string; active: boolean }) {
  const preRef = useRef<HTMLPreElement>(null)
  useEffect(() => {
    if (active && preRef.current) {
      preRef.current.scrollTop = preRef.current.scrollHeight
    }
  }, [active, output])
  return (
    <pre
      ref={preRef}
      data-live-terminal-output={active ? 'streaming' : 'settled'}
      className="mt-1 max-h-40 overflow-auto rounded bg-bg-soft p-2 font-mono text-[11px] text-ink-muted whitespace-pre-wrap break-all"
    >
      {output}
    </pre>
  )
}

function sameContextWindow(a: AntiContextWindowState | null, b: AntiContextWindowState | null): boolean {
  if (a === b) return true
  if (!a || !b) return false
  return a.used === b.used && a.size === b.size
}

function sameCompactPhase(a: AntiCompactPhaseState | null, b: AntiCompactPhaseState | null): boolean {
  if (a === b) return true
  if (!a || !b) return false
  return a.phase === b.phase && a.detail === b.detail && a.state === b.state
}

function sameLiveWait(a: AntiLiveWaitState | null, b: AntiLiveWaitState | null): boolean {
  if (a === b) return true
  if (!a || !b) return false
  return (
    a.kind === b.kind
    && a.title === b.title
    && a.detail === b.detail
    && a.waitUntilMs === b.waitUntilMs
    && a.source === b.source
    && a.key === b.key
    && a.promoteAfterMs === b.promoteAfterMs
  )
}

function sameChecklist(a: AntiTaskChecklistState | null, b: AntiTaskChecklistState | null): boolean {
  if (a === b) return true
  if (!a || !b) return false
  if (a.focus !== b.focus || a.steps.length !== b.steps.length) return false
  for (let i = 0; i < a.steps.length; i += 1) {
    if (a.steps[i].title !== b.steps[i].title || a.steps[i].status !== b.steps[i].status) {
      return false
    }
  }
  return true
}

function sameProcessMeta(a: AntiTaskProgressMeta | null, b: AntiTaskProgressMeta): boolean {
  if (!a) return false
  return (
    a.stepCount === b.stepCount
    && a.loaded === b.loaded
    && a.isError === b.isError
    && a.liveProgressCount === b.liveProgressCount
  )
}

export const AntiTaskProgress = memo(function AntiTaskProgress({ active, runKey, loadEvents, streamUrl, fallbackChecklist, processOpen, onProcessOpenChange, hideProcessSummary = false, hideProcessChrome = false, checklistExpanded, onChecklistExpandedChange, onBeforeExpand, onProcessMetaChange, onEventsChanged, onApprovalRequested, onStreamEnded, onWaitStateChange, onChecklistChange, onContextChange, onCompactPhaseChange, inlineLiveThought = false, renderBeforeProcess, children }: {
  active: boolean
  runKey: string
  loadEvents: (signal: AbortSignal) => Promise<AntiEvent[]>
  streamUrl?: string
  fallbackChecklist?: AntiTaskChecklistState | null
  processOpen?: boolean
  onProcessOpenChange?: (open: boolean) => void
  hideProcessSummary?: boolean
  hideProcessChrome?: boolean
  checklistExpanded?: boolean
  onChecklistExpandedChange?: (open: boolean) => void
  onBeforeExpand?: () => void
  onProcessMetaChange?: (meta: AntiTaskProgressMeta) => void
  onEventsChanged: () => void
  onApprovalRequested?: () => void
  onStreamEnded?: () => void
  onWaitStateChange?: (wait: AntiLiveWaitState | null) => void
  onChecklistChange?: (checklist: AntiTaskChecklistState | null) => void
  onContextChange?: (ctx: AntiContextWindowState | null) => void
  onCompactPhaseChange?: (phase: AntiCompactPhaseState | null) => void
  inlineLiveThought?: boolean
  renderBeforeProcess?: (
    partial: string,
    progressMessages: string[],
    liveWait: AntiLiveWaitState | null,
    awaitingFirstActivity: boolean,
    hasVisibleSteps: boolean,
  ) => ReactNode
  children?: (
    partial: string,
    progressMessages: string[],
    liveWait: AntiLiveWaitState | null,
    awaitingFirstActivity: boolean,
    hasVisibleSteps: boolean,
    hasVisibleChecklist: boolean,
    liveThoughtTicker: ReactNode,
  ) => ReactNode
}) {
  const [internalOpen, setInternalOpen] = useState(false)
  const isControlledOpen = processOpen !== undefined
  const open = isControlledOpen ? processOpen : internalOpen
  const onProcessOpenChangeRef = useRef(onProcessOpenChange)
  onProcessOpenChangeRef.current = onProcessOpenChange
  const setOpen = useCallback((next: boolean) => {
    if (!isControlledOpen) setInternalOpen(next)
    onProcessOpenChangeRef.current?.(next)
  }, [isControlledOpen])
  const [collapseVersion, setCollapseVersion] = useState(0)
  const detailsRef = useRef<HTMLDetailsElement>(null)
  const latestRef = useRef<HTMLDivElement>(null)
  const collapseProcess = useCallback(() => {
    if (detailsRef.current) detailsRef.current.open = false
    setOpen(false)
    setCollapseVersion(value => value + 1)
  }, [setOpen])
  useEffect(() => {
    if (!hideProcessSummary && detailsRef.current && detailsRef.current.open !== open) {
      detailsRef.current.open = open
    }
  }, [hideProcessSummary, open])
  const conversationManaged = useConversationCollapse(open, collapseProcess)
  useLayoutEffect(() => {
    if (collapseVersion && !conversationManaged) {
      latestRef.current?.scrollIntoView?.({ block: 'nearest', behavior: 'instant' })
    }
  }, [collapseVersion, conversationManaged])
  const [startedLive] = useState(active)
  const [streamEvents, setStreamEvents] = useState<AntiEvent[]>([])
  const [streamConnected, setStreamConnected] = useState(false)
  const [expandedCodeSteps, setExpandedCodeSteps] = useState<Record<number, boolean>>({})
  const [expandedDiffSteps, setExpandedDiffSteps] = useState<Record<number, boolean>>({})
  const prevRunKeyRef = useRef(runKey)
  const lastEventsRef = useRef<AntiEvent[] | undefined>(undefined)
  const lastEmittedChecklistRef = useRef<AntiTaskChecklistState | null>(null)
  const lastEmittedContextRef = useRef<AntiContextWindowState | null>(null)
  const lastEmittedWaitRef = useRef<AntiLiveWaitState | null>(null)
  const lastEmittedCompactPhaseRef = useRef<AntiCompactPhaseState | null>(null)
  const lastEmittedMetaRef = useRef<AntiTaskProgressMeta | null>(null)
  useEffect(() => {
    setExpandedCodeSteps({})
    setExpandedDiffSteps({})
    if (prevRunKeyRef.current !== runKey) {
      prevRunKeyRef.current = runKey
      lastEventsRef.current = undefined
      lastEmittedChecklistRef.current = null
      lastEmittedContextRef.current = null
      lastEmittedWaitRef.current = null
      lastEmittedCompactPhaseRef.current = null
      lastEmittedMetaRef.current = null
      setStreamEvents([])
      setStreamConnected(false)
    }
  }, [runKey])
  const toggleStepCode = useCallback((index: number) => {
    setExpandedCodeSteps(prev => {
      const opening = !prev[index]
      if (opening) onBeforeExpandRef.current?.()
      return { ...prev, [index]: opening }
    })
  }, [])
  const toggleStepDiff = useCallback((index: number) => {
    setExpandedDiffSteps(prev => {
      const opening = !prev[index]
      if (opening) onBeforeExpandRef.current?.()
      return { ...prev, [index]: opening }
    })
  }, [])
  const onEventsChangedRef = useRef(onEventsChanged)
  const onApprovalRequestedRef = useRef(onApprovalRequested)
  const onStreamEndedRef = useRef(onStreamEnded)
  const onWaitStateChangeRef = useRef(onWaitStateChange)
  const onChecklistChangeRef = useRef(onChecklistChange)
  const onChecklistExpandedChangeRef = useRef(onChecklistExpandedChange)
  const onBeforeExpandRef = useRef(onBeforeExpand)
  const onContextChangeRef = useRef(onContextChange)
  const onCompactPhaseChangeRef = useRef(onCompactPhaseChange)
  const onProcessMetaChangeRef = useRef(onProcessMetaChange)
  onEventsChangedRef.current = onEventsChanged
  onApprovalRequestedRef.current = onApprovalRequested
  onStreamEndedRef.current = onStreamEnded
  onWaitStateChangeRef.current = onWaitStateChange
  onChecklistChangeRef.current = onChecklistChange
  onChecklistExpandedChangeRef.current = onChecklistExpandedChange
  onBeforeExpandRef.current = onBeforeExpand
  onContextChangeRef.current = onContextChange
  onCompactPhaseChangeRef.current = onCompactPhaseChange
  onProcessMetaChangeRef.current = onProcessMetaChange

  const streamEventsRef = useRef<AntiEvent[]>(streamEvents)
  streamEventsRef.current = streamEvents

  useEffect(() => {
    setStreamConnected(false)
    if (!active || !streamUrl || typeof EventSource === 'undefined') return
    let disposed = false
    let serverDone = false
    let source: EventSource | null = null
    let reconnectTimer: number | null = null
    let reconnectAttempts = 0
    const pending: AntiEvent[] = []
    let flushTimer: number | null = null
    let flushRafId: number | null = null
    let lastFlushAt = 0
    let maxStreamSeq = streamEventsRef.current.reduce(
      (max, item) => Math.max(max, Number(item.seq ?? 0)),
      0,
    )
    let activeSegIdx: number | null = null
    let activeSegChars = 0

    const clearPendingFlushSchedule = () => {
      if (flushTimer !== null) {
        window.clearTimeout(flushTimer)
        flushTimer = null
      }
      if (flushRafId !== null && typeof window.cancelAnimationFrame === 'function') {
        window.cancelAnimationFrame(flushRafId)
        flushRafId = null
      }
    }

    const flush = () => {
      clearPendingFlushSchedule()
      if (pending.length === 0) return
      const batch = pending.splice(0, pending.length)
      lastFlushAt = performance.now()
      const fresh: AntiEvent[] = []
      for (const item of batch) {
        const seq = Number(item.seq ?? 0)
        if (seq === 0 || seq > maxStreamSeq) {
          if (seq > maxStreamSeq) maxStreamSeq = seq
          if (item.type === 'message.delta') {
            const segIdx = item.step?.index ?? -1
            if (segIdx !== activeSegIdx) {
              activeSegIdx = segIdx
              activeSegChars = 0
            }
            activeSegChars += item.text.length
          } else if (
            item.type === 'step.update'
            && item.step
            && (item.step.kind === 'thought' || (item.step.kind === 'tool_call' && item.step.tool !== 'agy_wait') || item.step.kind === 'user_steer')
          ) {
            activeSegIdx = null
            activeSegChars = 0
          }
          fresh.push(item)
        }
      }
      if (fresh.length === 0) return
      setStreamEvents((old) => {
        if (old.length === 0) return fresh
        let oldMaxSeq = 0
        for (const item of old) {
          const s = Number(item.seq ?? 0)
          if (s > oldMaxSeq) oldMaxSeq = s
        }
        const deduped = fresh.filter((item) => {
          const s = Number(item.seq ?? 0)
          return s === 0 || s > oldMaxSeq
        })
        return deduped.length === 0 ? old : [...old, ...deduped]
      })
    }

    const resolveFlushWindowMs = () => {
      if (activeSegChars <= 2400) return 16
      if (activeSegChars <= 12000) return 48
      return 96
    }

    const scheduleFlush = (delayMs: number) => {
      if (flushTimer !== null || flushRafId !== null) return
      const visible = typeof document === 'undefined' || document.visibilityState !== 'hidden'
      if (delayMs <= 16 && visible && typeof window.requestAnimationFrame === 'function') {
        flushRafId = window.requestAnimationFrame(() => {
          flushRafId = null
          flush()
        })
      } else {
        flushTimer = window.setTimeout(flush, Math.max(16, delayMs))
      }
    }

    const onPayload = (raw: string) => {
      try {
        const parsed = JSON.parse(raw) as AntiEvent | { type?: string }
        if (parsed && (parsed.type === 'message.delta' || parsed.type === 'step.update' || parsed.type === 'steps.update' || parsed.type === 'context.update')) {
          reconnectAttempts = 0
          pending.push(parsed as AntiEvent)
          const elapsed = performance.now() - lastFlushAt
          const flushWindowMs = resolveFlushWindowMs()
          if (parsed.type === 'steps.update' || parsed.type === 'context.update' || (elapsed >= flushWindowMs && flushTimer === null && flushRafId === null)) {
            flush()
          } else {
            scheduleFlush(flushWindowMs - elapsed)
          }
        }
      } catch {
        // Ignore malformed or keepalive SSE frames; polling fallback recovers full state.
      }
    }
    const handleEvent = (event: MessageEvent<string>) => onPayload(event.data)
    const handleApprovalEvent = () => {
      reconnectAttempts = 0
      flush()
      onApprovalRequestedRef.current?.()
    }
    const handleDoneEvent = () => {
      serverDone = true
      flush()
      setStreamConnected(false)
      if (reconnectTimer !== null) {
        window.clearTimeout(reconnectTimer)
        reconnectTimer = null
      }
      source?.close()
      source = null
      onStreamEndedRef.current?.()
    }

    const buildConnectUrl = () => {
      if (maxStreamSeq <= 0) return streamUrl
      const sep = streamUrl.includes('?') ? '&' : '?'
      return `${streamUrl}${sep}after=${maxStreamSeq}`
    }

    const connect = () => {
      if (disposed || serverDone) return
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      const next = new EventSource(buildConnectUrl())
      source = next
      next.onopen = () => {
        setStreamConnected(true)
      }
      next.onmessage = handleEvent
      next.addEventListener('message.delta', handleEvent as EventListener)
      next.addEventListener('step.update', handleEvent as EventListener)
      next.addEventListener('steps.update', handleEvent as EventListener)
      next.addEventListener('context.update', handleEvent as EventListener)
      next.addEventListener('approval.requested', handleApprovalEvent as EventListener)
      next.addEventListener('approval.queue_updated', handleApprovalEvent as EventListener)
      next.addEventListener('done', handleDoneEvent as EventListener)
      next.onerror = () => {
        flush()
        setStreamConnected(false)
        next.close()
        if (source === next) source = null
        if (disposed || serverDone) return
        if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
        // Notify parent immediately on first disconnect so terminal runs settle promptly,
        // while scheduling bounded reconnects in case of transient network hiccups while active.
        if (reconnectAttempts === 0) {
          onStreamEndedRef.current?.()
        }
        if (reconnectAttempts < 3) {
          const delayMs = Math.min(4000, 1000 * (2 ** reconnectAttempts))
          reconnectAttempts += 1
          reconnectTimer = window.setTimeout(connect, delayMs)
        }
      }
    }

    const handleVisibilityChange = () => {
      if (disposed) return
      if (document.visibilityState === 'hidden') {
        flush()
        if (reconnectTimer !== null) {
          window.clearTimeout(reconnectTimer)
          reconnectTimer = null
        }
        if (source) {
          source.close()
          source = null
        }
        setStreamConnected(false)
      } else if (!source) {
        reconnectAttempts = 0
        connect()
      }
    }

    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', handleVisibilityChange)
    }
    connect()

    return () => {
      disposed = true
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', handleVisibilityChange)
      }
      clearPendingFlushSchedule()
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
      setStreamConnected(false)
      source?.close()
    }
  }, [active, runKey, streamUrl])

  const { data, isPending, isError, refetch } = useQuery({
    queryKey: ['anti-run-events', runKey, active ? 'active' : 'terminal'],
    queryFn: ({ signal }) => loadEvents(signal),
    enabled: active || startedLive || open,
    refetchInterval: active && !streamConnected ? 900 : false,
    staleTime: Infinity,
    placeholderData: keepPreviousData,
    retry: false,
  })
  // When SSE falls back to HTTP polling (which only reads persisted run_events),
  // keep polling approval/live state so pending approval prompts never go blind.
  useEffect(() => {
    if (!active || streamConnected) return
    const timer = window.setInterval(() => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      onApprovalRequestedRef.current?.()
    }, 2500)
    return () => window.clearInterval(timer)
  }, [active, streamConnected])
  if (data && data.length > 0) {
    lastEventsRef.current = data
  }
  // Release transient SSE streamEvents once the run completes and settled history has loaded
  // so completed live turns do not retain duplicate event arrays in JS heap permanently.
  useEffect(() => {
    if (!active && data && data.length > 0 && streamEvents.length > 0) {
      setStreamEvents([])
    }
  }, [active, data, streamEvents.length])
  // Keep streamEvents or last settled events visible across active -> terminal queryKey swap
  // so the timeline never flashes "此轮没有步骤记录" while the final HTTP log is loading.
  const effectiveData = data ?? lastEventsRef.current
  const events = streamEvents.length >= (effectiveData?.length ?? 0) && streamEvents.length > 0
    ? streamEvents
    : effectiveData
  useEffect(() => {
    if (active) onEventsChangedRef.current()
  }, [events, active])
  const eventsAccRef = useRef<EventsAccumulator | null>(null)
  if (eventsAccRef.current === null) {
    eventsAccRef.current = createEventsAccumulator()
  }
  const { steps, partial, progressMessages, checklist, contextWindow } = useMemo(
    () => collectEventsIncremental(eventsAccRef.current!, events),
    [events],
  )
  const visibleSteps = useMemo(
    () => steps.filter(step => step.tool !== 'agy_wait' && step.tool !== 'compact_phase'),
    [steps],
  )
  const hasVisibleSteps = visibleSteps.length > 0
  const latest = visibleSteps.at(-1)
  const effectiveChecklist = checklist ?? ((!isPending && data !== undefined) ? null : (fallbackChecklist ?? null))
  const hasVisibleChecklist = Boolean(effectiveChecklist && effectiveChecklist.steps.length > 0)
  const isChecklistControlled = checklistExpanded !== undefined
  const showChecklistSection = hasVisibleChecklist && (!isChecklistControlled || Boolean(checklistExpanded))
  useEffect(() => {
    const next = hasVisibleChecklist && effectiveChecklist ? effectiveChecklist : null
    if (!sameChecklist(lastEmittedChecklistRef.current, next)) {
      lastEmittedChecklistRef.current = next
      onChecklistChangeRef.current?.(next)
    }
  }, [effectiveChecklist, hasVisibleChecklist])
  const stepsLoaded = Boolean(!isPending && (data !== undefined || lastEventsRef.current !== undefined))
  useEffect(() => {
    if (!active) {
      lastEmittedContextRef.current = null
      return
    }
    if (contextWindow && !sameContextWindow(lastEmittedContextRef.current, contextWindow)) {
      lastEmittedContextRef.current = contextWindow
      onContextChangeRef.current?.(contextWindow)
    }
  }, [active, contextWindow])
  const rawLiveWait = useMemo(() => (active ? deriveLiveWaitState(steps) : null), [active, steps])
  useEffect(() => {
    if (!sameLiveWait(lastEmittedWaitRef.current, rawLiveWait)) {
      lastEmittedWaitRef.current = rawLiveWait
      onWaitStateChangeRef.current?.(rawLiveWait)
    }
  }, [rawLiveWait])
  const compactPhase = useMemo(() => (active ? deriveCompactPhaseState(steps) : null), [active, steps])
  useEffect(() => {
    if (!sameCompactPhase(lastEmittedCompactPhaseRef.current, compactPhase)) {
      lastEmittedCompactPhaseRef.current = compactPhase
      onCompactPhaseChangeRef.current?.(compactPhase)
    }
  }, [compactPhase])
  const promotedLiveWait = usePromotedWaitState(rawLiveWait)
  const foregroundLiveWait = useMemo(
    () => (promotedLiveWait ? { ...promotedLiveWait, promoteAfterMs: 0 } : null),
    [promotedLiveWait],
  )
  const awaitingFirstActivity = Boolean(
    active
    && (!isPending || streamEvents.length > 0)
    && steps.length === 0
    && !partial.trim()
    && progressMessages.length === 0,
  )

  useEffect(() => {
    const nextMeta: AntiTaskProgressMeta = {
      stepCount: visibleSteps.length,
      loaded: stepsLoaded,
      isError,
      liveProgressCount: progressMessages.length,
    }
    if (!sameProcessMeta(lastEmittedMetaRef.current, nextMeta)) {
      lastEmittedMetaRef.current = nextMeta
      onProcessMetaChangeRef.current?.(nextMeta)
    }
  }, [visibleSteps.length, stepsLoaded, isError, progressMessages.length])

  const stepsBody = open ? (
    <>
      {isError && <p role="alert">执行记录加载失败。<button type="button" className="ga-btn-link ml-2" onClick={() => void refetch()}>重试</button></p>}
      {visibleSteps.length > 0 ? <ol className="space-y-2" aria-label="任务步骤">
        {visibleSteps.map(step => {
          const label = stepLabel(step)
          const isNotice = step.tool === 'runtime_notice'
          const isSteer = step.kind === 'user_steer'
          const isLiveOutput = step.state === 'ACTIVE' && Boolean(step.output)
          const hasCodeBlock = Boolean(step.command || step.output)
          const codeOpen = Boolean(expandedCodeSteps[step.index])
          const hasDiffPreview = Boolean(step.diff || step.diff_omitted)
          const diffOpen = Boolean(expandedDiffSteps[step.index])
          const showDetail = Boolean(
            step.detail
            && !(step.image_path && step.detail === step.image_path)
            && (isNotice || (!step.command && !isRedundantDetail(label, step.detail))),
          )
          const descriptionParagraphs = step.description ? splitDescriptionParagraphs(step.description) : []
          return <li
            key={step.index}
            data-step-kind={step.kind}
            className={clsx(
              'pl-2.5 [overflow-wrap:anywhere]',
              isSteer ? 'rounded-r-lg border-l-2 border-accent bg-accent-soft/25 py-1 pr-2' : 'border-l-2 border-accent/25',
            )}
          >
            <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
              {hasCodeBlock && (
                <button
                  type="button"
                  data-step-code-toggle
                  aria-expanded={codeOpen}
                  aria-label={codeOpen ? `收起${label}代码框` : `展开${label}代码框`}
                  title={codeOpen ? '收起代码框' : '展开代码框'}
                  onClick={() => toggleStepCode(step.index)}
                  className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded text-ink-faint transition-colors hover:bg-bg-soft hover:text-ink"
                >
                  <ChevronRight
                    size={12}
                    className={clsx('transition-transform duration-150', codeOpen && 'rotate-90')}
                    aria-hidden="true"
                  />
                </button>
              )}
              <span className="font-medium text-ink" title={step.command || step.detail || step.tool || undefined}>{label}</span>
              {step.state && <span>{stepStatus(step.state)}</span>}
              {isLiveOutput && (
                <span className="rounded bg-accent-soft px-1.5 py-0.5 text-[10px] font-medium text-accent">
                  实时输出
                </span>
              )}
              {hasDiffPreview && (
                <button
                  type="button"
                  data-step-diff-toggle
                  aria-expanded={diffOpen}
                  onClick={() => toggleStepDiff(step.index)}
                  className="rounded border border-line/70 bg-bg-soft px-1.5 py-0.5 text-[10px] font-medium text-ink-muted transition-colors hover:border-accent/45 hover:text-ink"
                >
                  {diffOpen ? '收起 Diff' : '查看 Diff'}
                </button>
              )}
              {typeof step.exit_code === 'number' && <span className={step.exit_code === 0 ? 'text-status-success' : 'text-status-danger'}>exit {step.exit_code}</span>}
              {typeof step.duration_seconds === 'number' && <span>{step.duration_seconds.toLocaleString(undefined, { maximumFractionDigits: 2 })} 秒</span>}
              {step.kind === 'thought' && step.description && <AntiThoughtModeControls text={step.description} />}
            </div>
            {codeOpen && step.command && (
              <div data-step-command className="mt-1 rounded bg-bg-soft px-2 py-1 font-mono text-[11px] text-ink">
                {step.cwd && (
                  <div data-step-cwd className="mb-0.5 truncate text-[10px] text-ink-faint" title={step.cwd}>
                    cwd: {step.cwd}
                  </div>
                )}
                <div>{step.command}</div>
              </div>
            )}
            {showDetail && !isSteer && (
              <div
                data-step-detail
                className={clsx('mt-0.5 text-[11px]', isNotice ? 'text-status-warning' : 'text-ink-muted')}
              >
                {step.detail}
              </div>
            )}
            {step.image_path && (
              <div
                data-step-image-path
                className="mt-0.5 font-mono text-[11px] text-ink-muted"
              >
                图片路径：<PathLink path={step.image_path} display={step.image_path} />
              </div>
            )}
            {step.kind === 'thought' ? (
              step.description && (
                <AntiThoughtView
                  description={step.description}
                  active={step.state === 'ACTIVE'}
                  summary={step.thought_summary}
                />
              )
            ) : descriptionParagraphs.length > 0 && (
              <div
                data-step-description
                className="mt-1 space-y-1 leading-relaxed text-ink"
              >
                {descriptionParagraphs.map((paragraph, idx) => (
                  <p key={idx} className="whitespace-pre-wrap">{paragraph}</p>
                ))}
              </div>
            )}
            {diffOpen && step.diff && (
              <div data-step-diff className="mt-1">
                <AntiDiffView diff={step.diff} maxHeightClass="max-h-56" />
              </div>
            )}
            {diffOpen && !step.diff && step.diff_omitted && (
              <p data-step-diff-omitted className="mt-1 text-[11px] italic text-ink-faint">
                修改内容过大或被截断，已省略 Diff 预览。
              </p>
            )}
            {codeOpen && step.output && (
              <TerminalOutputPre output={step.output} active={isLiveOutput} />
            )}
          </li>
        })}
      </ol> : !isError && <p>{isPending ? '正在加载执行记录…' : active ? '等待步骤事件…' : '此轮没有执行记录。'}</p>}
    </>
  ) : null

  const liveThoughtTicker = active ? <AntiLiveThoughtTicker steps={steps} active={active} /> : null
  const checklistNode = showChecklistSection && effectiveChecklist ? (
    <div className={active ? 'mt-2.5' : 'mb-2.5'}>
      <AntiTaskChecklistDock
        steps={effectiveChecklist.steps}
        focus={effectiveChecklist.focus}
        running={active}
        sessionKey={runKey}
        embedded
        onMinimize={isChecklistControlled ? () => onChecklistExpandedChangeRef.current?.(false) : undefined}
      />
    </div>
  ) : null

  if (hideProcessChrome) {
    return children
      ? <>{children(partial, progressMessages, foregroundLiveWait, awaitingFirstActivity, hasVisibleSteps, showChecklistSection, null)}</>
      : null
  }

  return <>
    {renderBeforeProcess?.(partial, progressMessages, foregroundLiveWait, awaitingFirstActivity, hasVisibleSteps)}
    {hideProcessSummary ? (
      open && (
        <section
          data-anti-process-panel
          aria-label="执行记录"
          className="mb-2.5 rounded-lg border border-line/65 bg-bg-soft/55 px-3 py-2 text-xs text-ink-muted shadow-[inset_0_1px_0_rgba(255,250,232,0.45)]"
        >
          <div className="mb-1.5 flex items-center justify-between gap-2 text-[11px] font-medium text-ink-faint">
            <span className="inline-flex items-center gap-1.5">
              <span>执行记录</span>
              {visibleSteps.length > 0 && <span className="tabular-nums">· 共 {visibleSteps.length} 步</span>}
            </span>
            <button
              type="button"
              onClick={collapseProcess}
              className="ga-btn-link text-[11px] text-ink-faint hover:text-ink"
            >
              收起
            </button>
          </div>
          <div className="space-y-2">{stepsBody}</div>
        </section>
      )
    ) : (
      <details
        ref={detailsRef}
        className="group mb-2.5 text-xs text-ink-muted"
        onToggle={event => {
          if (event.currentTarget.open) onBeforeExpandRef.current?.()
          setOpen(event.currentTarget.open)
        }}
      >
        <summary className="flex cursor-pointer list-none items-center gap-2 rounded-md border border-line bg-bg-soft px-3 py-2 text-left text-xs font-medium text-ink-muted transition-colors hover:bg-bg-card hover:text-ink [&::-webkit-details-marker]:hidden">
          <ChevronRight size={13} className="shrink-0 text-ink-faint transition-transform duration-150 group-open:rotate-90" aria-hidden="true" />
          <span className="shrink-0 whitespace-nowrap">{open ? '收起执行记录' : '查看执行记录'}</span>
          {active && <span className="min-w-0 truncate font-normal text-ink-faint">· {latest ? stepLabel(latest) : foregroundLiveWait ? foregroundLiveWait.title : '等待步骤事件…'}</span>}
          {visibleSteps.length > 0 && <span className="ml-auto shrink-0 whitespace-nowrap tabular-nums text-ink-faint">共 {visibleSteps.length} 步</span>}
          {active && <span aria-label="正在输出" className={clsx('h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-accent', visibleSteps.length === 0 && 'ml-auto')} />}
        </summary>
        {open && <div className="mt-1.5 space-y-2 px-1 py-1">{stepsBody}</div>}
      </details>
    )}
    {!conversationManaged && open && <CollapseToLatestButton onClick={collapseProcess} />}
    <div ref={latestRef} data-transcript-latest />
    {!active && checklistNode}
    {children?.(partial, progressMessages, foregroundLiveWait, awaitingFirstActivity, hasVisibleSteps, showChecklistSection, liveThoughtTicker)}
    {!inlineLiveThought && liveThoughtTicker}
    {active && checklistNode}
  </>
})
