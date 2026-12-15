import { beforeEach, describe, expect, it, vi } from 'vitest'
import { splitStreamingMarkdownBlocks } from '@/components/MessageContent'
import {
  clearMarkdownRenderCache,
  markdownRenderCacheStats,
  renderMarkdownTree,
} from './markdownRenderCache'

describe('Markdown render cache', () => {
  beforeEach(clearMarkdownRenderCache)

  it('reuses the parsed tree for a completed message', () => {
    const options = { children: '**stable**' }
    const first = renderMarkdownTree('chat', '**stable**', options)
    const second = renderMarkdownTree('chat', '**stable**', options)

    expect(second).toBe(first)
    expect(markdownRenderCacheStats()).toEqual({ entries: 1, characters: 10 })
  })

  it('keeps chat and plain pipelines isolated', () => {
    const source = '`tool output`'
    const chat = renderMarkdownTree('chat', source, { children: source })
    const plain = renderMarkdownTree('plain', source, { children: source })

    expect(plain).not.toBe(chat)
    expect(markdownRenderCacheStats().entries).toBe(2)
  })

  it('does not retain streaming or exceptionally large sources', () => {
    renderMarkdownTree('chat', 'streaming', { children: 'streaming' }, false)
    const large = 'x'.repeat(180_001)
    renderMarkdownTree('chat', large, { children: large })

    expect(markdownRenderCacheStats()).toEqual({ entries: 0, characters: 0 })
  })

  it('skips invoking the options factory when a cache entry already exists', () => {
    const factory = vi.fn(() => ({ children: '**normalized**' }))
    const first = renderMarkdownTree('chat', '**raw**', factory)
    const second = renderMarkdownTree('chat', '**raw**', factory)

    expect(second).toBe(first)
    expect(factory).toHaveBeenCalledTimes(1)
  })

  it('splits long streaming Markdown at safe top-level boundaries without breaking fences or lists', () => {
    const p1 = 'First completed paragraph. '.repeat(15).trim()
    const code = '```ts\nconst a = 1\n\nconst b = 2\n```'
    const p2 = 'Trailing streaming paragraph. '.repeat(12).trim()
    const combined = `${p1}\n\n${code}\n\n${p2}`

    const blocks = splitStreamingMarkdownBlocks(combined)
    expect(blocks).toEqual([p1, code, p2])

    // Does not split inside lists
    const listDoc = `${'Intro text. '.repeat(25).trim()}\n\n- item one\n\n- item two\n\n${'Outro text. '.repeat(25).trim()}`
    const listBlocks = splitStreamingMarkdownBlocks(listDoc)
    expect(listBlocks.some(b => b.includes('- item one') && b.includes('- item two'))).toBe(true)
  })

  it('scopes streaming cursor-blink selectors to the trailing .prose-chat block', () => {
    const proc = (globalThis as {
      process?: {
        cwd: () => string
        getBuiltinModule?: (id: string) => Record<string, (...args: any[]) => any>
      }
    }).process
    const fsMod = proc?.getBuiltinModule?.('node:fs') as
      | { existsSync: (p: string) => boolean; readFileSync: (p: string, enc: 'utf8') => string }
      | undefined
    const pathMod = proc?.getBuiltinModule?.('node:path') as
      | { resolve: (...parts: string[]) => string }
      | undefined
    const cwd = proc?.cwd() ?? ''
    const cssPath = [
      pathMod!.resolve(cwd, 'src/styles/index.css'),
      pathMod!.resolve(cwd, 'webui/src/styles/index.css'),
    ].find((p) => fsMod!.existsSync(p))!
    const css = fsMod!.readFileSync(cssPath, 'utf8')
    const match = css.match(/\.cursor-blink[^{]*\{[^}]*content:\s*['"]▌['"][^}]*\}/)
    expect(match).not.toBeNull()
    const rule = match![0]
    const matches = rule.match(/\.prose-chat(?::last-child)?/g) ?? []
    expect(matches.length).toBeGreaterThanOrEqual(4)
    expect(matches.every((token: string) => token === '.prose-chat:last-child')).toBe(true)
  })
})
