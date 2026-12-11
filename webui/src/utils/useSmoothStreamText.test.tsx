// @vitest-environment jsdom
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useSmoothStreamText } from './useSmoothStreamText'

;(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

function Probe({ target, active, enabled = true }: { target: string; active: boolean; enabled?: boolean }) {
  const shown = useSmoothStreamText(target, active, { enabled })
  return <output>{shown}</output>
}

describe('useSmoothStreamText', () => {
  let host: HTMLDivElement
  let root: Root
  let frames: FrameRequestCallback[]

  beforeEach(() => {
    frames = []
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
      frames.push(cb)
      return frames.length
    })
    vi.stubGlobal('cancelAnimationFrame', vi.fn())
    host = document.createElement('div')
    document.body.append(host)
    root = createRoot(host)
  })

  afterEach(() => {
    act(() => root.unmount())
    host.remove()
    vi.unstubAllGlobals()
  })

  const flushFrame = () => {
    act(() => {
      const batch = frames.splice(0)
      for (const cb of batch) cb(performance.now())
    })
  }

  it('reveals appended chunks smoothly across animation frames and snaps when done', () => {
    act(() => root.render(<Probe target="" active />))
    expect(host.querySelector('output')?.textContent).toBe('')

    act(() => root.render(<Probe target="你好世界这是一段流式测试文本" active />))
    expect(host.querySelector('output')?.textContent).toBe('')

    flushFrame()
    const afterFirst = host.querySelector('output')?.textContent ?? ''
    expect(afterFirst.length).toBeGreaterThan(0)
    expect(afterFirst.length).toBeLessThan('你好世界这是一段流式测试文本'.length)

    while (frames.length > 0) flushFrame()
    expect(host.querySelector('output')?.textContent).toBe('你好世界这是一段流式测试文本')

    act(() => root.render(<Probe target="你好世界这是一段流式测试文本，已完成" active={false} />))
    expect(host.querySelector('output')?.textContent).toBe('你好世界这是一段流式测试文本，已完成')
  })

  it('does not split UTF-16 surrogate pairs mid-frame', () => {
    act(() => root.render(<Probe target="" active />))
    const emojis = '😀😁😂😃😄😅😆'
    act(() => root.render(<Probe target={emojis} active />))
    while (frames.length > 0) {
      flushFrame()
      const text = host.querySelector('output')?.textContent ?? ''
      expect(text).not.toMatch(/[\uD800-\uDBFF]$/)
    }
    expect(host.querySelector('output')?.textContent).toBe(emojis)
  })

  it('snaps immediately on non-prefix rewrites or large backlog jumps', () => {
    act(() => root.render(<Probe target="initial text" active />))
    expect(host.querySelector('output')?.textContent).toBe('initial text')

    act(() => root.render(<Probe target="rewritten completely" active />))
    expect(host.querySelector('output')?.textContent).toBe('rewritten completely')

    const huge = 'rewritten completely' + 'x'.repeat(1500)
    act(() => root.render(<Probe target={huge} active />))
    expect(host.querySelector('output')?.textContent).toBe(huge)
  })
})
