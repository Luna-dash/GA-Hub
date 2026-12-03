// @vitest-environment jsdom
import { act, useRef } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useTranscriptViewport, type TranscriptViewportController } from './useTranscriptViewport'
import { readPageState, writePageState } from '@/utils/pageState'
import { markProgrammaticScroll } from '@/utils/programmaticScroll'
import type { SavedScrollPosition } from '@/utils/transcriptViewport'

const STORAGE_KEY = 'antiChat.scrollPositions.test'

interface ItemSpec {
  key: string
  top: number
  height: number
}

function makeItems(count: number, itemHeight = 1200): ItemSpec[] {
  return Array.from({ length: count }, (_, i) => ({
    key: `run-${i}`,
    top: i * itemHeight,
    height: itemHeight,
  }))
}

describe('useTranscriptViewport session switch & offset stability', () => {
  let host: HTMLDivElement
  let root: Root
  const controllers = new Map<string, TranscriptViewportController>()
  const scrollers = new Map<string, HTMLDivElement>()
  const scrollCalls: Array<{ sid: string; index: number; align: string; offsetPx?: number }> = []

  function SessionView({
    sid,
    items,
    clientHeight = 600,
    totalHeight,
  }: {
    sid: string
    items: ItemSpec[]
    clientHeight?: number
    totalHeight?: number
  }) {
    const scrollRef = useRef<HTMLDivElement>(null)
    const railRef = useRef<HTMLElement>(null)
    const computedHeight = totalHeight ?? items.reduce((acc, it) => acc + it.height, 0)

    const ctrl = useTranscriptViewport({
      sessionId: sid,
      storageKey: STORAGE_KEY,
      scrollRef,
      utilityRailRef: railRef,
      hasUtilityRail: false,
      resumePolicy: 'restore-position',
      hydration: 'ready',
      contentRevision: items,
      unreadTotalCount: items.length,
      unreadMode: 'delta',
      deferInitialLanding: false,
      adapter: {
        itemCount: items.length,
        getItemKey: (idx) => items[idx]?.key ?? '',
        findIndexByKey: (k) => items.findIndex((it) => it.key === k),
        turnItemIndexes: items.map((_, i) => i),
        getFirstVisibleIndex: (offsetPx = 48) => {
          const top = (scrollRef.current?.scrollTop ?? 0) + offsetPx
          const idx = items.findIndex((it) => top < it.top + it.height)
          return idx >= 0 ? idx : Math.max(0, items.length - 1)
        },
        getVisibleAnchor: (offsetPx = 48) => {
          const el = scrollRef.current
          if (!el || items.length === 0) return null
          const probe = el.scrollTop + offsetPx
          const idx = items.findIndex((it) => probe < it.top + it.height)
          const resolved = idx >= 0 ? idx : items.length - 1
          const item = items[resolved]
          return { index: resolved, offsetPx: Math.max(0, Math.round(el.scrollTop - item.top)) }
        },
        scrollToItem: (index, opts) => {
          scrollCalls.push({ sid, index, align: opts.align, offsetPx: opts.offsetPx })
          const el = scrollRef.current
          const item = items[index]
          if (!el || !item) return
          if (opts.align === 'end') {
            el.scrollTop = Math.max(0, computedHeight - clientHeight)
          } else {
            el.scrollTop = opts.offsetPx && opts.offsetPx > 0
              ? item.top + opts.offsetPx
              : Math.max(0, item.top - 16)
          }
        },
      },
    })
    controllers.set(sid, ctrl)

    return (
      <div
        ref={(el) => {
          (scrollRef as { current: HTMLDivElement | null }).current = el
          if (el) {
            Object.defineProperty(el, 'clientHeight', { value: clientHeight, configurable: true })
            Object.defineProperty(el, 'scrollHeight', { value: computedHeight, configurable: true })
            scrollers.set(sid, el)
          }
        }}
        data-session-scroller={sid}
      />
    )
  }

  beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
    writePageState(STORAGE_KEY, {})
    controllers.clear()
    scrollers.clear()
    scrollCalls.length = 0
    host = document.createElement('div')
    document.body.append(host)
    root = createRoot(host)
  })

  afterEach(() => {
    act(() => root.unmount())
    host.remove()
    writePageState(STORAGE_KEY, {})
    vi.unstubAllGlobals()
  })

  it('preserves session A intra-turn offset across switch + sending a prompt in session B without clobbering', async () => {
    const itemsA = makeItems(5, 1200) // total 6000px
    const itemsB = makeItems(4, 1000) // total 4000px

    // 1. Open Session A (lands at bottom initially)
    await act(async () => {
      root.render(<SessionView key="A" sid="A" items={itemsA} />)
    })
    const scrollerA = scrollers.get('A')!

    // User scrolls up into the middle of run-2 (top=2400, offsetPx=420 -> scrollTop=2820)
    await act(async () => {
      scrollerA.dispatchEvent(new Event('wheel'))
      scrollerA.scrollTop = 2820
      // Simulate an intervening programmatic layout micro-adjustment before leaving
      markProgrammaticScroll()
    })

    // 2. Immediately switch to Session B (<Conversation key={sid} /> remount!)
    // React renders B BEFORE unmounting A; B then calls followTail() (user sends a prompt in B).
    await act(async () => {
      root.render(<SessionView key="B" sid="B" items={itemsB} />)
    })
    await act(async () => {
      controllers.get('B')!.followTail()
    })

    // Verify A's saved anchor & intra-turn offset survived B's followTail() write!
    const saved = readPageState<Record<string, SavedScrollPosition>>(STORAGE_KEY, {})
    expect(saved.A).toEqual({ key: 'run-2', stuck: false, offsetPx: 420 })
    expect(saved.B?.stuck).toBe(true)

    // 3. Switch back to Session A -> restores exact run-2 + offsetPx=420!
    scrollCalls.length = 0
    await act(async () => {
      root.render(<SessionView key="A" sid="A" items={itemsA} />)
    })
    const restoreCall = scrollCalls.find((c) => c.sid === 'A')
    expect(restoreCall).toEqual({ sid: 'A', index: 2, align: 'start', offsetPx: 420 })
    expect(scrollers.get('A')!.scrollTop).toBe(2820)
  })

  it('keeps completed session pinned at bottom while async content height grows after initial landing', async () => {
    const items = makeItems(3, 1000) // initial 3000px
    writePageState(STORAGE_KEY, { C: { key: 'run-2', stuck: true } })

    await act(async () => {
      root.render(<SessionView key="C" sid="C" items={items} totalHeight={3000} />)
    })
    const scrollerC = scrollers.get('C')!
    expect(scrollerC.scrollTop).toBeGreaterThanOrEqual(2400)
    expect(controllers.get('C')!.stuckBottom).toBe(true)

    // Async markdown/code rendering expands totalHeight from 3000 -> 4500 while scrollTop momentarily lags
    Object.defineProperty(scrollerC, 'scrollHeight', { value: 4500, configurable: true })
    await act(async () => {
      scrollerC.dispatchEvent(new Event('scroll'))
      await new Promise((r) => setTimeout(r, 30))
    })

    // Bottom landing lock re-pins to the new bottom instead of flipping stuckBottom to false
    expect(controllers.get('C')!.stuckBottom).toBe(true)
    expect(scrollerC.scrollTop).toBeGreaterThanOrEqual(3900)
  })
})
