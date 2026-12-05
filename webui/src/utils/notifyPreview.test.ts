import { describe, expect, it } from 'vitest'
import {
  cleanNotificationTitle,
  extractErrorPreview,
  extractPlainTextPreview,
} from './notifyPreview'

describe('notifyPreview', () => {
  it('strips markdown syntax, tags and protocol lines into a clean first-line preview', () => {
    const raw = [
      '<thinking>internal reasoning</thinking>',
      '<summary>step summary</summary>',
      '## **重构结论**：支持 [CPUI](https://cpui.io) `softbuffer` 渲染',
      '',
      '后续详细段落不会被拼进来。',
    ].join('\n')
    expect(extractPlainTextPreview(raw, 76)).toBe('重构结论：支持 CPUI softbuffer 渲染')
  })

  it('skips code fences and tables cleanly, falling back to code line only when entire message is code', () => {
    expect(extractPlainTextPreview('```ts\nconst a = 1\n```\n已完成 3 项修改。')).toBe('已完成 3 项修改。')
    expect(extractPlainTextPreview('```bash\npython scripts/build_all.py\n```')).toBe('python scripts/build_all.py')
    expect(extractPlainTextPreview('---\n| 列1 | 列2 |\n|---|---|\n| A | B |')).toBe('列1 · 列2 A · B')
  })

  it('returns undefined when no meaningful text exists', () => {
    expect(extractPlainTextPreview('<thinking>only thought</thinking>')).toBeUndefined()
    expect(extractPlainTextPreview('[Info] Final response to user.')).toBeUndefined()
    expect(extractPlainTextPreview('   ')).toBeUndefined()
    expect(extractPlainTextPreview(null)).toBeUndefined()
  })

  it('extracts concise error summaries while skipping Python tracebacks and stack frames', () => {
    const tb = [
      'Traceback (most recent call last):',
      '  File "server/services/anti_engine.py", line 42, in run',
      'TimeoutError: 模型响应超时，已重置后台进程',
    ].join('\n')
    expect(extractErrorPreview(tb)).toBe('TimeoutError: 模型响应超时，已重置后台进程')
    expect(extractErrorPreview('连接被远端重置\n详细堆栈...')).toBe('连接被远端重置')
  })

  it('normalizes and truncates notification titles with fallback', () => {
    expect(cleanNotificationTitle('  CPUI  架构分析 \n 报告  ', '未命名会话')).toBe('CPUI 架构分析 报告')
    expect(cleanNotificationTitle('   ', '未命名会话')).toBe('未命名会话')
    expect(cleanNotificationTitle('一二三四五六七八九十', '默认', 6)).toBe('一二三四五…')
  })
})
