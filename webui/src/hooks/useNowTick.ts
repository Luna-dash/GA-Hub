import { useEffect, useState } from 'react'

/**
 * Ticking wall clock (ms). Pass null to freeze; intervalMs throttles the
 * tick. Used for elapsed-time labels that must update while visible.
 */
export function useNowTick(intervalMs: number | null): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (intervalMs === null) return
    let timer: number | null = null
    const stop = () => {
      if (timer !== null) {
        window.clearInterval(timer)
        timer = null
      }
    }
    const start = () => {
      if (timer !== null) return
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      timer = window.setInterval(() => setNow(Date.now()), intervalMs)
    }
    start()
    const onVis = () => {
      if (document.visibilityState === 'hidden') {
        stop()
      } else {
        setNow(Date.now())
        start()
      }
    }
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVis)
    return () => {
      stop()
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVis)
    }
  }, [intervalMs])
  return now
}
