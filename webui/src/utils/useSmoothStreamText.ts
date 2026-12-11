import { useEffect, useRef, useState } from 'react'

const SNAP_BACKLOG_CHARS = 1200

function isDefaultSmoothEnabled(): boolean {
  if (typeof window === 'undefined' || typeof requestAnimationFrame !== 'function') {
    return false
  }
  const env = (import.meta as { env?: { MODE?: string; VITEST?: unknown } }).env
  if (env?.MODE === 'test' || Boolean(env?.VITEST)) {
    return false
  }
  if (typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
    return false
  }
  return true
}

function alignSurrogateBoundary(text: string, end: number): number {
  if (end <= 0 || end >= text.length) return end
  const code = text.charCodeAt(end - 1)
  if (code >= 0xd800 && code <= 0xdbff) {
    return Math.min(text.length, end + 1)
  }
  return end
}

export interface SmoothStreamOptions {
  /** Override auto environment detection (primarily for deterministic tests). */
  enabled?: boolean
}

/**
 * Smoothly advances a growing streaming string across `requestAnimationFrame`
 * ticks so batched network chunks reveal fluidly at display refresh rate.
 * Snaps immediately on mount, non-prefix rewrites, hidden tabs, large jumps,
 * or when streaming ends (`active === false`).
 */
export function useSmoothStreamText(
  target: string,
  active: boolean,
  options?: SmoothStreamOptions,
): string {
  const enabled = options?.enabled ?? isDefaultSmoothEnabled()
  const [shownLen, setShownLen] = useState(() => target.length)
  const shownLenRef = useRef(shownLen)
  const prevTargetRef = useRef(target)
  const targetRef = useRef(target)
  targetRef.current = target

  // Synchronously reconcile resets, rewinds, large jumps, or completion so
  // callers never observe stale trailing characters for even one paint.
  let effectiveLen = shownLen
  if (!active || !enabled) {
    effectiveLen = target.length
  } else {
    const prev = prevTargetRef.current
    const clampedShown = Math.min(shownLen, prev.length)
    const isPrefixExtension = target.length >= clampedShown && target.startsWith(prev.slice(0, clampedShown))
    const hidden = typeof document !== 'undefined' && document.visibilityState === 'hidden'
    if (!isPrefixExtension || hidden || target.length - clampedShown > SNAP_BACKLOG_CHARS) {
      effectiveLen = target.length
    } else {
      effectiveLen = clampedShown
    }
  }
  prevTargetRef.current = target
  shownLenRef.current = effectiveLen

  useEffect(() => {
    if (!enabled) return
    if (effectiveLen !== shownLen) {
      setShownLen(effectiveLen)
    }
  }, [enabled, effectiveLen, shownLen])

  useEffect(() => {
    if (!active || !enabled) return
    if (shownLenRef.current >= targetRef.current.length) return

    let frameId: number | null = null
    const step = () => {
      frameId = null
      const full = targetRef.current
      const cur = shownLenRef.current
      if (cur >= full.length) return
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        shownLenRef.current = full.length
        setShownLen(full.length)
        return
      }
      const backlog = full.length - cur
      const advance = backlog > SNAP_BACKLOG_CHARS ? backlog : Math.max(2, Math.ceil(backlog / 4))
      const next = alignSurrogateBoundary(full, Math.min(full.length, cur + advance))
      shownLenRef.current = next
      setShownLen(next)
      if (next < full.length) {
        frameId = requestAnimationFrame(step)
      }
    }

    frameId = requestAnimationFrame(step)
    return () => {
      if (frameId !== null) cancelAnimationFrame(frameId)
    }
  }, [active, enabled, target, effectiveLen])

  if (!active || !enabled || effectiveLen >= target.length) {
    return target
  }
  return target.slice(0, effectiveLen)
}
