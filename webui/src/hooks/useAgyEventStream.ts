import { useCallback, useEffect, useRef, useState } from 'react'
import type { AntiEvent, AntiLiveWaitState } from '@/utils/agyTaskProgressModel'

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

export function useAgyEventStream({
  active,
  runKey,
  streamUrl,
  onApprovalRequested,
  onStreamEnded,
}: {
  active: boolean
  runKey: string
  streamUrl?: string
  onApprovalRequested?: () => void
  onStreamEnded?: () => void
}) {
  const [streamEvents, setStreamEvents] = useState<AntiEvent[]>([])
  const [streamConnected, setStreamConnected] = useState(false)
  const prevRunKeyRef = useRef(runKey)
  const streamEventsRef = useRef<AntiEvent[]>(streamEvents)
  streamEventsRef.current = streamEvents

  const onApprovalRequestedRef = useRef(onApprovalRequested)
  const onStreamEndedRef = useRef(onStreamEnded)
  onApprovalRequestedRef.current = onApprovalRequested
  onStreamEndedRef.current = onStreamEnded

  const clearStreamEvents = useCallback(() => {
    setStreamEvents([])
  }, [])

  useEffect(() => {
    if (prevRunKeyRef.current !== runKey) {
      prevRunKeyRef.current = runKey
      streamEventsRef.current = []
      setStreamEvents([])
      setStreamConnected(false)
    }
  }, [runKey])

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

  return { streamEvents, streamConnected, clearStreamEvents }
}
