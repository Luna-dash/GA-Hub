import { useEffect, useRef } from 'react'
import type { ChatWSOut } from '@/api/types'
import { ChatSocket } from '@/runtime/chatSocket'

export interface UseThemeSessionSocketOptions {
  sessionId: string
  enabled: boolean
  onEvent: (event: ChatWSOut) => void
  onReset: () => void
  onReload: () => void
  onState?: (state: string) => void
}

/**
 * Shared read-only session WebSocket subscription for ThemeTasks panels.
 * Throttles high-frequency `next` chunks to ~10Hz and triggers reload on
 * reset/rewind/completion without mutating the global chat store.
 */
export function useThemeSessionSocket({
  sessionId,
  enabled,
  onEvent,
  onReset,
  onReload,
  onState,
}: UseThemeSessionSocketOptions) {
  const callbacksRef = useRef({ onEvent, onReset, onReload, onState })
  callbacksRef.current = { onEvent, onReset, onReload, onState }

  useEffect(() => {
    if (!enabled) return
    callbacksRef.current.onReload()
    const socket = new ChatSocket(`/ws/sessions/${encodeURIComponent(sessionId)}`)
    let pendingNext: ChatWSOut | null = null
    let nextFlushTimer: ReturnType<typeof setTimeout> | null = null
    let lastNextFlushAt = 0

    const flushPendingNext = () => {
      if (nextFlushTimer !== null) {
        clearTimeout(nextFlushTimer)
        nextFlushTimer = null
      }
      if (!pendingNext) return
      const evt = pendingNext
      pendingNext = null
      lastNextFlushAt = performance.now()
      callbacksRef.current.onEvent(evt)
    }

    if (callbacksRef.current.onState) {
      socket.onState = (state) => callbacksRef.current.onState?.(state)
    }
    socket.onMessage = (event) => {
      if (event.session_id && event.session_id !== sessionId) return
      if (event.type === 'resync_required' || event.type === 'rewound' || event.type === 'reset') {
        pendingNext = null
        if (nextFlushTimer !== null) {
          clearTimeout(nextFlushTimer)
          nextFlushTimer = null
        }
        callbacksRef.current.onReset()
        callbacksRef.current.onReload()
        return
      }
      if (event.type === 'next') {
        pendingNext = event
        const elapsed = performance.now() - lastNextFlushAt
        if (elapsed >= 100 && nextFlushTimer === null) {
          flushPendingNext()
        } else if (nextFlushTimer === null) {
          nextFlushTimer = setTimeout(flushPendingNext, Math.max(16, 100 - elapsed))
        }
        return
      }
      flushPendingNext()
      callbacksRef.current.onEvent(event)
      if (event.type === 'done' || (event.type === 'session_runtime' && event.status === 'idle')) {
        callbacksRef.current.onReload()
      }
    }
    socket.open()
    return () => {
      pendingNext = null
      if (nextFlushTimer !== null) clearTimeout(nextFlushTimer)
      socket.close()
    }
  }, [sessionId, enabled])
}
