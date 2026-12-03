import {
  forwardRef,
  memo,
  type ForwardedRef,
  type ReactElement,
  type Ref,
  type ReactNode,
  type RefObject,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react'
import { markProgrammaticScroll } from '@/utils/programmaticScroll'
import { buildVirtualOffsets, computeVirtualRange, virtualIndexAtOffset } from '@/utils/virtualList'

export interface VirtualMessageListHandle {
  prepareForPrepend: () => boolean
  releasePrependAnchor: () => void
  hasPrependAnchor: () => boolean
  cancelNavigation?: () => void
  getFirstVisibleIndex: (offset?: number) => number
  getVisibleAnchor?: (offset?: number) => { index: number; offsetPx: number } | null
  scrollToIndex: (index: number, options?: { behavior?: ScrollBehavior; align?: 'start' | 'center' | 'end'; offsetPx?: number }) => void
  getTotalSize: () => number
}

export interface VirtualItemMeta {
  isLast: boolean
}

export interface VirtualVisibleRange {
  start: number
  end: number
  total: number
}

interface Props<T> {
  items: readonly T[]
  itemKey: (item: T, index: number) => string
  estimateSize: (item: T, index: number) => number
  renderItem: (item: T, index: number, meta: VirtualItemMeta) => ReactNode
  scrollRef: RefObject<HTMLDivElement>
  pinnedToBottom?: boolean
  overscanPx?: number
  virtualizationThreshold?: number
  /** Minimum items required before tall-list virtualization kicks in (defaults to 12). */
  minVirtualizeItems?: number
  /** Spacing below non-last rows (defaults to '0.5rem'). */
  rowGap?: string
  /** Keys that must stay mounted even when outside the viewport overscan (e.g. active SSE run rows). */
  pinnedKeys?: ReadonlySet<string>
  /** Optional LRU height-cache namespace (e.g. `chat:${sid}` / `anti:${sid}`) preserved across session switches. */
  cacheScope?: string
  /** Fires whenever the rendered window range changes, enabling scroll-proximity progressive prefetch. */
  onVisibleRangeChange?: (range: VirtualVisibleRange) => void
}

const DEFAULT_OVERSCAN_PX = 900
const DEFAULT_THRESHOLD = 80
const DEFAULT_MIN_VIRTUALIZE_ITEMS = 12
const TALL_LIST_PX = 4800
const MAX_HEIGHT_CACHE_SCOPES = 16
const MAX_HEIGHT_CACHE_ENTRIES_PER_SCOPE = 400

const scopedHeightCache = new Map<string, Map<string, number>>()

function getScopedHeightMap(scope: string): Map<string, number> {
  const existing = scopedHeightCache.get(scope)
  if (existing) {
    scopedHeightCache.delete(scope)
    scopedHeightCache.set(scope, existing)
    return existing
  }
  const created = new Map<string, number>()
  scopedHeightCache.set(scope, created)
  while (scopedHeightCache.size > MAX_HEIGHT_CACHE_SCOPES) {
    const oldest = scopedHeightCache.keys().next().value as string | undefined
    if (!oldest) break
    scopedHeightCache.delete(oldest)
  }
  return created
}

function trimHeightMap(map: Map<string, number>): void {
  while (map.size > MAX_HEIGHT_CACHE_ENTRIES_PER_SCOPE) {
    const oldest = map.keys().next().value as string | undefined
    if (!oldest) break
    map.delete(oldest)
  }
}

export function clearVirtualHeightCache(): void {
  scopedHeightCache.clear()
}

/**
 * A dependency-free variable-height window for chat & Agy transcripts.
 *
 * The outer scroll container remains owned by the page so sticky notices,
 * utility controls and scroll anchoring keep their semantics. Rows are
 * measured via a single shared ResizeObserver when mounted; unseen rows use
 * a conservative text-based estimate until they enter the overscan window.
 */
export const VirtualMessageList = forwardRef(function VirtualMessageList<T>(
  {
    items,
    itemKey,
    estimateSize,
    renderItem,
    scrollRef,
    pinnedToBottom = false,
    overscanPx = DEFAULT_OVERSCAN_PX,
    virtualizationThreshold = DEFAULT_THRESHOLD,
    minVirtualizeItems = DEFAULT_MIN_VIRTUALIZE_ITEMS,
    rowGap = '0.5rem',
    pinnedKeys,
    cacheScope,
    onVisibleRangeChange,
  }: Props<T>,
  forwardedRef: ForwardedRef<VirtualMessageListHandle>,
) {
  const listRef = useRef<HTMLDivElement>(null)
  const anchorSpaceRef = useRef<HTMLDivElement>(null)
  const measuredSizesRef = useRef<Map<string, number>>(
    cacheScope ? getScopedHeightMap(cacheScope) : new Map<string, number>(),
  )
  const activeScopeRef = useRef<string | undefined>(cacheScope)
  if (activeScopeRef.current !== cacheScope) {
    activeScopeRef.current = cacheScope
    measuredSizesRef.current = cacheScope ? getScopedHeightMap(cacheScope) : new Map<string, number>()
  }
  const offsetsRef = useRef<number[]>([0])
  const prependAnchorRef = useRef<{ key: string; y: number } | null>(null)
  const hasVirtualizedRef = useRef(false)
  const pinnedToBottomRef = useRef(pinnedToBottom)
  pinnedToBottomRef.current = pinnedToBottom
  const onVisibleRangeChangeRef = useRef(onVisibleRangeChange)
  onVisibleRangeChangeRef.current = onVisibleRangeChange
  const lastReportedRangeRef = useRef<{ start: number; end: number; total: number } | null>(null)
  const lastAppliedRevisionRef = useRef(0)
  const navTargetRef = useRef<{
    index: number
    targetKey: string
    align: 'start' | 'center' | 'end'
    offsetPx: number
    toBottom: boolean
    smooth: boolean
    needsRealign: boolean
    awaitingMeasure: boolean
    until: number
  } | null>(null)
  const pendingScrollDeltaRef = useRef(0)
  const latestMeasureSeqRef = useRef(0)
  const viewportRef = useRef({ scrollTop: 0, height: 0, listTop: 0 })
  const renderedRangeRef = useRef({ start: 0, end: 0 })
  const [, setWindowRange] = useState({ start: 0, end: 0 })
  const [layoutRevision, setLayoutRevision] = useState(0)

  const keys = useMemo(() => {
    const seen = new Map<string, number>()
    return items.map((item, index) => {
      const base = itemKey(item, index)
      const occurrence = seen.get(base) ?? 0
      seen.set(base, occurrence + 1)
      return occurrence === 0 ? base : `${base}#${occurrence}`
    })
  }, [items, itemKey])
  const keysRef = useRef(keys)
  keysRef.current = keys

  const offsets = useMemo(() => {
    const next = buildVirtualOffsets(items.length, (index) => {
      const key = keys[index]
      return measuredSizesRef.current.get(key) ?? estimateSize(items[index], index)
    })
    offsetsRef.current = next
    // Keep this dependency explicit: ResizeObserver bumps the revision after a
    // row's real height replaces its estimate.
    void layoutRevision
    return next
  }, [estimateSize, items, keys, layoutRevision])

  // A short page can still contain many screens of Markdown. Window it
  // before mounting all of those bubbles, and don't switch back as they measure.
  const virtualized = items.length > virtualizationThreshold
    || (items.length >= minVirtualizeItems && (hasVirtualizedRef.current || offsets[items.length] > TALL_LIST_PX))
  const listTop = listRef.current?.offsetTop ?? viewportRef.current.listTop
  const anchor = prependAnchorRef.current
  const anchorIndex = anchor ? keys.indexOf(anchor.key) : -1
  const pendingDelta = !navTargetRef.current ? pendingScrollDeltaRef.current : 0
  const relativeScrollTop = anchor && anchorIndex >= 0
    ? Math.max(0, offsets[anchorIndex] - anchor.y)
    : Math.max(0, viewportRef.current.scrollTop + pendingDelta - listTop)
  const range = virtualized
    ? computeVirtualRange(offsets, relativeScrollTop, viewportRef.current.height || 640, overscanPx)
    : { start: 0, end: items.length, top: 0, bottom: 0 }
  renderedRangeRef.current = { start: range.start, end: range.end }

  useEffect(() => {
    const cb = onVisibleRangeChangeRef.current
    if (!cb) return
    const prev = lastReportedRangeRef.current
    if (prev && prev.start === range.start && prev.end === range.end && prev.total === items.length) {
      return
    }
    const next = { start: range.start, end: range.end, total: items.length }
    lastReportedRangeRef.current = next
    cb(next)
  }, [range.start, range.end, items.length])

  // The wrapper can be shorter than the viewport. Preserve just enough space
  // to hold the anchor at its old y, even when the browser clamps scrollTop.
  const setAnchorSpace = useCallback((top: number) => {
    const scroller = scrollRef.current
    const spacer = anchorSpaceRef.current
    if (!scroller || !spacer) return
    const naturalEnd = spacer.getBoundingClientRect().top - scroller.getBoundingClientRect().top
      - scroller.clientTop + scroller.scrollTop
    const height = Math.max(0, Math.ceil(top + scroller.clientHeight - naturalEnd))
    const next = height ? `${height}px` : ''
    if (spacer.style.height !== next) spacer.style.height = next
  }, [scrollRef])

  const syncViewport = useCallback(() => {
    const scroller = scrollRef.current
    const list = listRef.current
    if (!scroller || !list) return
    const next = {
      scrollTop: scroller.scrollTop,
      height: scroller.clientHeight,
      listTop: list.offsetTop,
    }
    viewportRef.current = next
    if (!virtualized) return
    const nextRange = computeVirtualRange(
      offsetsRef.current,
      Math.max(0, next.scrollTop - next.listTop),
      next.height || 640,
      overscanPx,
    )
    if (nextRange.start !== renderedRangeRef.current.start || nextRange.end !== renderedRangeRef.current.end) {
      setWindowRange({ start: nextRange.start, end: nextRange.end })
    }
  }, [overscanPx, scrollRef, virtualized])

  const restorePrependAnchor = useCallback(() => {
    const scroller = scrollRef.current
    const list = listRef.current
    const pending = prependAnchorRef.current
    if (pending && scroller && list) {
      const row = Array.from(list.children).find((node) => (node as HTMLElement).dataset.chatKey === pending.key)
      if (row) {
        const y = row.getBoundingClientRect().top - scroller.getBoundingClientRect().top - scroller.clientTop
        const delta = y - pending.y
        if (Math.abs(delta) >= 0.5) {
          markProgrammaticScroll()
          const target = Math.max(0, scroller.scrollTop + delta)
          scroller.scrollTop = target
          if (scroller.scrollTop < target - 0.5) {
            setAnchorSpace(target)
            scroller.scrollTop = target
          }
        }
      }
    }
  }, [scrollRef, setAnchorSpace])

  const computeTargetTop = useCallback((
    itemTop: number,
    itemBottom: number,
    viewportHeight: number,
    align: 'start' | 'center' | 'end',
    offsetPx = 0,
  ) => (
    align === 'center'
      ? Math.max(0, itemTop - Math.max(0, (viewportHeight - (itemBottom - itemTop)) / 2))
      : align === 'end'
        ? Math.max(0, itemBottom - viewportHeight)
        : offsetPx > 0
          ? Math.max(0, itemTop + offsetPx)
          : Math.max(0, itemTop - 16)
  ), [])

  const getRowMetrics = useCallback((targetIndex: number) => {
    const scroller = scrollRef.current
    const list = listRef.current
    const fallbackTop = (list?.offsetTop ?? 0) + (offsetsRef.current[targetIndex] ?? 0)
    const fallbackBottom = (list?.offsetTop ?? 0)
      + (offsetsRef.current[targetIndex + 1] ?? offsetsRef.current[targetIndex] ?? 0)
    if (!scroller || !list) {
      return { itemTop: fallbackTop, itemBottom: fallbackBottom, mounted: false }
    }
    const row = list.querySelector<HTMLElement>(`[data-virtual-index="${targetIndex}"]`)
    if (row) {
      const scrollerRect = scroller.getBoundingClientRect?.()
      const rowRect = row.getBoundingClientRect?.()
      if (scrollerRect && rowRect && scrollerRect.height > 0 && rowRect.height > 0) {
        const itemTop = rowRect.top - scrollerRect.top - scroller.clientTop + scroller.scrollTop
        return { itemTop, itemBottom: itemTop + rowRect.height, mounted: true }
      }
      return { itemTop: fallbackTop, itemBottom: fallbackBottom, mounted: true }
    }
    return { itemTop: fallbackTop, itemBottom: fallbackBottom, mounted: false }
  }, [scrollRef])

  useLayoutEffect(() => {
    hasVirtualizedRef.current = virtualized
    if (prependAnchorRef.current && anchorIndex < 0) prependAnchorRef.current = null
    restorePrependAnchor()
    if (layoutRevision < latestMeasureSeqRef.current) {
      syncViewport()
      return
    }
    const revisionChanged = lastAppliedRevisionRef.current !== layoutRevision
    lastAppliedRevisionRef.current = layoutRevision
    const scroller = scrollRef.current
    const pendingDelta = pendingScrollDeltaRef.current
    pendingScrollDeltaRef.current = 0
    const nav = navTargetRef.current
    if (nav && scroller) {
      if (!nav.toBottom) {
        const currentTargetKey = keys[nav.index] ?? ''
        if (currentTargetKey && currentTargetKey !== nav.targetKey) {
          nav.targetKey = currentTargetKey
          nav.awaitingMeasure = !measuredSizesRef.current.has(currentTargetKey)
          nav.needsRealign = true
          nav.smooth = false
        }
      }
      if (performance.now() >= nav.until) {
        navTargetRef.current = null
        if (nav.toBottom && pinnedToBottom && nav.needsRealign) {
          const maxTop = Math.max(0, scroller.scrollHeight - scroller.clientHeight)
          if (Math.abs(scroller.scrollTop - maxTop) >= 1) {
            markProgrammaticScroll()
            scroller.scrollTop = scroller.scrollHeight
          }
        }
      } else if (nav.needsRealign) {
        nav.needsRealign = false
        if (nav.toBottom) {
          const maxTop = Math.max(0, scroller.scrollHeight - scroller.clientHeight)
          if (Math.abs(scroller.scrollTop - maxTop) >= 1) {
            markProgrammaticScroll()
            scroller.scrollTop = scroller.scrollHeight
          }
        } else {
          const metrics = getRowMetrics(nav.index)
          const top = computeTargetTop(metrics.itemTop, metrics.itemBottom, scroller.clientHeight, nav.align, nav.offsetPx)
          if (Math.abs(scroller.scrollTop - top) >= 2) {
            markProgrammaticScroll()
            scroller.scrollTop = top
          }
        }
      }
    } else if (pinnedToBottom && scroller && !prependAnchorRef.current) {
      if (revisionChanged) {
        const maxTop = Math.max(0, scroller.scrollHeight - scroller.clientHeight)
        if (Math.abs(scroller.scrollTop - maxTop) >= 1) {
          markProgrammaticScroll()
          scroller.scrollTop = scroller.scrollHeight
        }
      }
    } else if (pendingDelta !== 0 && scroller && !prependAnchorRef.current) {
      markProgrammaticScroll()
      scroller.scrollTop += pendingDelta
    }
    syncViewport()
  }, [anchorIndex, computeTargetTop, getRowMetrics, items, layoutRevision, offsets, pinnedToBottom, restorePrependAnchor, scrollRef, syncViewport, virtualized])

  useEffect(() => {
    const scroller = scrollRef.current
    if (!scroller) return
    let frame: number | null = null
    const cancelNav = () => {
      navTargetRef.current = null
    }
    const onScroll = () => {
      if (frame !== null) return
      frame = window.requestAnimationFrame(() => {
        frame = null
        // Reclaim any reserve as the reader moves back into the real content,
        // without clamping their current position on the first gesture.
        if (!prependAnchorRef.current && anchorSpaceRef.current?.style.height) {
          setAnchorSpace(scroller.scrollTop)
        }
        syncViewport()
      })
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.target === scroller && ['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].includes(event.key)) {
        cancelNav()
      }
    }
    const onScrollEnd = () => {
      const nav = navTargetRef.current
      if (nav && nav.smooth && !nav.toBottom && !nav.needsRealign && !nav.awaitingMeasure) {
        navTargetRef.current = null
      }
    }
    scroller.addEventListener('scroll', onScroll, { passive: true })
    scroller.addEventListener('wheel', cancelNav, { passive: true })
    scroller.addEventListener('touchstart', cancelNav, { passive: true })
    scroller.addEventListener('pointerdown', cancelNav, { passive: true })
    scroller.addEventListener('keydown', onKeyDown)
    scroller.addEventListener('scrollend', onScrollEnd, { passive: true })
    const resizeObserver = typeof ResizeObserver === 'undefined'
      ? null
      : new ResizeObserver(() => {
        restorePrependAnchor()
        syncViewport()
      })
    resizeObserver?.observe(scroller)
    if (listRef.current) resizeObserver?.observe(listRef.current)
    return () => {
      scroller.removeEventListener('scroll', onScroll)
      scroller.removeEventListener('wheel', cancelNav)
      scroller.removeEventListener('touchstart', cancelNav)
      scroller.removeEventListener('pointerdown', cancelNav)
      scroller.removeEventListener('keydown', onKeyDown)
      scroller.removeEventListener('scrollend', onScrollEnd)
      if (frame !== null) window.cancelAnimationFrame(frame)
      resizeObserver?.disconnect()
    }
  }, [restorePrependAnchor, scrollRef, setAnchorSpace, syncViewport])

  const measureRow = useCallback((key: string, index: number, measured: number) => {
    if (!Number.isFinite(measured) || measured <= 0) return
    const previous = measuredSizesRef.current.get(key)
    if (previous != null && Math.abs(previous - measured) < 0.5) return

    const oldOffsets = offsetsRef.current
    const delta = measured - (previous ?? oldOffsets[index + 1] - oldOffsets[index])
    measuredSizesRef.current.set(key, measured)
    if (activeScopeRef.current) trimHeightMap(measuredSizesRef.current)
    const nextSeq = latestMeasureSeqRef.current + 1
    latestMeasureSeqRef.current = nextSeq

    const scroller = scrollRef.current
    const nav = navTargetRef.current
    const navigating = nav !== null && performance.now() < nav.until
    if (navigating) {
      if (!nav.toBottom && (key === nav.targetKey || (index === nav.index && key === (keysRef.current[nav.index] ?? '')))) {
        nav.targetKey = key
        nav.awaitingMeasure = false
        nav.needsRealign = true
        nav.smooth = false
        nav.until = Math.min(nav.until, performance.now() + 900)
      } else if (nav.toBottom || (index <= nav.index && Math.abs(delta) >= 1)) {
        nav.needsRealign = true
        nav.smooth = false
      }
      setLayoutRevision(nextSeq)
      return
    }

    const currentListTop = listRef.current?.offsetTop ?? 0
    const currentRelativeTop = Math.max(0, (scroller?.scrollTop ?? 0) - currentListTop)
    const wasAboveViewport = oldOffsets[index] < currentRelativeTop - 1
    const currentlyPinned = scroller
      ? scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80
      : pinnedToBottom
    if (pinnedToBottom && !prependAnchorRef.current && (!nav || nav.toBottom)) {
      pendingScrollDeltaRef.current = 0
      if (virtualized && scroller && Math.abs(delta) >= 0.5) {
        window.requestAnimationFrame(() => {
          if (scrollRef.current === scroller && !prependAnchorRef.current
            && !navTargetRef.current
            && pinnedToBottomRef.current) {
            const maxTop = Math.max(0, scroller.scrollHeight - scroller.clientHeight)
            if (Math.abs(scroller.scrollTop - maxTop) >= 1) {
              markProgrammaticScroll()
              scroller.scrollTop = scroller.scrollHeight
            }
          }
        })
      }
    } else if (virtualized && !prependAnchorRef.current && scroller && Math.abs(delta) >= 0.5 && wasAboveViewport && !currentlyPinned) {
      pendingScrollDeltaRef.current += delta
    }
    setLayoutRevision(nextSeq)
  }, [pinnedToBottom, scrollRef, virtualized])

  // Single shared ResizeObserver across all mounted rows avoids per-row observer churn on scroll.
  const measureRowRef = useRef(measureRow)
  measureRowRef.current = measureRow
  const rowMetaByElementRef = useRef(new Map<Element, { key: string; index: number }>())
  const sharedRowObserverRef = useRef<ResizeObserver | null>(null)
  const getSharedRowObserver = useCallback(() => {
    if (sharedRowObserverRef.current || typeof ResizeObserver === 'undefined') {
      return sharedRowObserverRef.current
    }
    sharedRowObserverRef.current = new ResizeObserver((entries) => {
      if (Array.isArray(entries) && entries.length > 0) {
        for (const entry of entries) {
          const meta = rowMetaByElementRef.current.get(entry.target)
          if (!meta) continue
          const node = entry.target as HTMLElement
          const measured = node.getBoundingClientRect?.().height || node.offsetHeight
          measureRowRef.current(meta.key, meta.index, measured)
        }
        return
      }
      for (const [el, meta] of rowMetaByElementRef.current.entries()) {
        const node = el as HTMLElement
        const measured = node.getBoundingClientRect?.().height || node.offsetHeight
        measureRowRef.current(meta.key, meta.index, measured)
      }
    })
    return sharedRowObserverRef.current
  }, [])
  useEffect(() => () => {
    sharedRowObserverRef.current?.disconnect()
    sharedRowObserverRef.current = null
  }, [])
  const registerRowNode = useCallback((node: HTMLElement, key: string, index: number) => {
    rowMetaByElementRef.current.set(node, { key, index })
    const observer = getSharedRowObserver()
    observer?.observe(node)
    return () => {
      observer?.unobserve?.(node)
      rowMetaByElementRef.current.delete(node)
    }
  }, [getSharedRowObserver])

  useImperativeHandle(forwardedRef, () => ({
    prepareForPrepend: () => {
      pendingScrollDeltaRef.current = 0
      navTargetRef.current = null
      const list = listRef.current
      const scroller = scrollRef.current
      if (!list || !scroller) return false
      const top = scroller.getBoundingClientRect().top + scroller.clientTop
      for (const node of list.children) {
        const rect = node.getBoundingClientRect()
        const key = (node as HTMLElement).dataset.chatKey
        if (rect.top >= top + scroller.clientHeight) break
        if (key && rect.bottom > top) {
          prependAnchorRef.current = { key, y: rect.top - top }
          return true
        }
      }
      return false
    },
    releasePrependAnchor: () => { prependAnchorRef.current = null },
    hasPrependAnchor: () => prependAnchorRef.current !== null,
    cancelNavigation: () => { navTargetRef.current = null },
    getFirstVisibleIndex: (extraOffset = 0) => {
      const scroller = scrollRef.current
      const list = listRef.current
      if (!scroller || !list || items.length === 0) return 0
      const top = Math.max(0, scroller.scrollTop - list.offsetTop + extraOffset)
      return virtualIndexAtOffset(offsetsRef.current, top)
    },
    getVisibleAnchor: (extraOffset = 0) => {
      const scroller = scrollRef.current
      const list = listRef.current
      if (!scroller || !list || items.length === 0) return null
      const probeTop = Math.max(0, scroller.scrollTop - list.offsetTop + extraOffset)
      const index = virtualIndexAtOffset(offsetsRef.current, probeTop)
      const metrics = getRowMetrics(index)
      const offsetPx = Math.max(0, Math.round(scroller.scrollTop - metrics.itemTop))
      return { index, offsetPx }
    },
    scrollToIndex: (index, options = {}) => {
      const scroller = scrollRef.current
      const list = listRef.current
      if (!scroller || !list || items.length === 0) return
      prependAnchorRef.current = null
      pendingScrollDeltaRef.current = 0
      if (anchorSpaceRef.current) anchorSpaceRef.current.style.height = ''
      const targetIndex = Math.max(0, Math.min(items.length - 1, index))
      const align = options.align ?? 'start'
      const offsetPx = align === 'start' && typeof options.offsetPx === 'number' && Number.isFinite(options.offsetPx) && options.offsetPx > 0
        ? Math.round(options.offsetPx)
        : 0
      const toBottom = align === 'end' && targetIndex === items.length - 1
      const metrics = getRowMetrics(targetIndex)
      const viewportHeight = scroller.clientHeight
      const computedTop = computeTargetTop(metrics.itemTop, metrics.itemBottom, viewportHeight, align, offsetPx)
      const top = toBottom
        ? Math.max(computedTop, scroller.scrollHeight - viewportHeight, 0)
        : computedTop
      const requestedBehavior = options.behavior ?? 'smooth'
      const farOrUnmeasured = virtualized
        || Math.abs(top - scroller.scrollTop) > Math.max(viewportHeight * 2.5, 1600)
      const effectiveBehavior: ScrollBehavior = requestedBehavior === 'smooth' && farOrUnmeasured
        ? 'auto'
        : requestedBehavior
      const targetKey = keys[targetIndex] ?? ''
      navTargetRef.current = {
        index: targetIndex,
        targetKey,
        align,
        offsetPx,
        toBottom,
        smooth: effectiveBehavior === 'smooth',
        needsRealign: virtualized || toBottom || offsetPx > 0,
        awaitingMeasure: !toBottom && !measuredSizesRef.current.has(targetKey),
        until: performance.now() + (toBottom ? 900 : 4000),
      }
      if (virtualized) {
        const nextViewport = {
          scrollTop: top,
          height: viewportHeight,
          listTop: list.offsetTop,
        }
        viewportRef.current = nextViewport
        const nextRange = computeVirtualRange(
          offsetsRef.current,
          Math.max(0, nextViewport.scrollTop - nextViewport.listTop),
          nextViewport.height || 640,
          overscanPx,
        )
        if (nextRange.start !== renderedRangeRef.current.start || nextRange.end !== renderedRangeRef.current.end) {
          setWindowRange({ start: nextRange.start, end: nextRange.end })
        }
      }
      markProgrammaticScroll()
      if (typeof scroller.scrollTo === 'function') {
        scroller.scrollTo({ top, behavior: effectiveBehavior })
      } else {
        scroller.scrollTop = toBottom ? Math.max(top, scroller.scrollHeight) : top
      }
    },
    getTotalSize: () => offsetsRef.current[offsetsRef.current.length - 1] ?? 0,
  }), [computeTargetTop, forwardedRef, getRowMetrics, items.length, overscanPx, scrollRef, virtualized])

  // Compute monotonic list of rendered indices: visible window plus any pinned off-screen rows.
  const renderedIndices = useMemo(() => {
    const out: number[] = []
    if (virtualized && pinnedKeys && pinnedKeys.size > 0) {
      for (let i = 0; i < range.start; i += 1) {
        if (pinnedKeys.has(keys[i])) out.push(i)
      }
    }
    for (let i = range.start; i < range.end; i += 1) {
      out.push(i)
    }
    if (virtualized && pinnedKeys && pinnedKeys.size > 0) {
      for (let i = range.end; i < items.length; i += 1) {
        if (pinnedKeys.has(keys[i])) out.push(i)
      }
    }
    return out
  }, [items.length, keys, pinnedKeys, range.end, range.start, virtualized])

  return (
    <>
      <div
        ref={listRef}
        data-chat-virtual-list
        data-virtualized={virtualized ? 'true' : 'false'}
        data-total-count={items.length}
        data-rendered-count={renderedIndices.length}
        data-virtual-top={range.top}
        data-virtual-bottom={range.bottom}
        style={virtualized ? { position: 'relative', height: offsets[offsets.length - 1] ?? 0 } : undefined}
      >
        {renderedIndices.map((index) => {
          const item = items[index]
          const key = keys[index]
          return (
            <MeasuredRow
              key={key}
              rowKey={key}
              item={item}
              index={index}
              isLast={index === items.length - 1}
              rowGap={rowGap}
              top={virtualized ? offsets[index] : undefined}
              virtualized={virtualized}
              renderItem={renderItem}
              onMeasure={measureRow}
              registerRowNode={registerRowNode}
            />
          )
        })}
      </div>
      <div ref={anchorSpaceRef} aria-hidden="true" />
    </>
  )
}) as <T>(props: Props<T> & { ref?: Ref<VirtualMessageListHandle> }) => ReactElement

interface RowProps<T> {
  rowKey: string
  item: T
  index: number
  isLast: boolean
  rowGap: string
  top?: number
  virtualized: boolean
  renderItem: (item: T, index: number, meta: VirtualItemMeta) => ReactNode
  onMeasure: (key: string, index: number, measured: number) => void
  registerRowNode: (node: HTMLElement, key: string, index: number) => () => void
}

function MeasuredRowInner<T>({
  rowKey,
  item,
  index,
  isLast,
  rowGap,
  top,
  virtualized,
  renderItem,
  onMeasure,
  registerRowNode,
}: RowProps<T>) {
  const nodeRef = useRef<HTMLDivElement>(null)
  const measure = useCallback(() => {
    const node = nodeRef.current
    if (!node) return
    const measured = node.getBoundingClientRect?.().height || node.offsetHeight
    onMeasure(rowKey, index, measured)
  }, [index, onMeasure, rowKey])

  useLayoutEffect(() => {
    measure()
  }, [measure, item])

  useEffect(() => {
    const node = nodeRef.current
    if (!node) return
    return registerRowNode(node, rowKey, index)
  }, [index, registerRowNode, rowKey])

  return (
    <div
      ref={nodeRef}
      data-chat-message
      data-chat-key={rowKey}
      data-virtual-index={index}
      style={virtualized
        ? { position: 'absolute', top, left: 0, right: 0, paddingBottom: isLast ? 0 : rowGap }
        : { paddingBottom: isLast ? 0 : rowGap }}
    >
      {renderItem(item, index, { isLast })}
    </div>
  )
}

const MeasuredRow = memo(MeasuredRowInner as (props: RowProps<unknown>) => ReactElement) as unknown as <T>(
  props: RowProps<T>,
) => ReactElement
