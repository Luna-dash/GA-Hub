// @vitest-environment jsdom

import { describe, expect, it } from 'vitest'
import {
  formatMyKeySyncDiff,
  formatMyKeySyncOverview,
  formatMyKeySyncStateLabel,
  myKeyUploadPendingConfirmation,
} from './mykeySyncUi'

describe('mykeySyncUi formatting helpers', () => {
  it('formats status labels and overview metadata clearly', () => {
    expect(formatMyKeySyncStateLabel({ state: 'in_sync' } as never)).toBe('已与云端同步')
    expect(formatMyKeySyncStateLabel({ state: 'remote_newer' } as never)).toBe('云端有新版本')
    expect(formatMyKeySyncStateLabel({ state: 'remote_empty' } as never)).toBe('云端尚无配置（空槽位）')

    const overview = formatMyKeySyncOverview({
      state: 'remote_newer',
      in_sync: false,
      local_exists: true,
      remote_exists: true,
      can_upload: false,
      latency_ms: 420,
      origin: 'sv',
      remote_meta: { version: 5, device: 'home-pc', ts: '2026-11-29T00:00:00Z' },
    })
    expect(overview).toContain('云端有新版本')
    expect(overview).toContain('v5')
    expect(overview).toContain('home-pc')
    expect(overview).toContain('sv')
  })

  it('renders masked structured diff lines without raw secrets', () => {
    const text = formatMyKeySyncDiff({
      added: [{ var: 'oai_new', type: 'native_oai', name: 'New Model', model: 'gpt-5', changed_fields: [] }],
      modified: [{ var: 'oai_a', type: 'native_oai', name: 'Model A', model: 'gpt-4', changed_fields: ['model', 'apikey'] }],
      removed: [{ var: 'oai_old', type: 'oai', name: 'Old Model', model: null, changed_fields: [] }],
      unchanged_count: 3,
      proxy_changed: true,
    })
    expect(text).toContain('+ 新增： New Model (oai_new) [gpt-5]')
    expect(text).toContain('~ 修改： Model A (oai_a) [gpt-4]：改了 model, apikey')
    expect(text).toContain('- 移除： Old Model (oai_old)')
    expect(text).toContain('全局 proxy 设置')
    expect(text).toContain('3 项配置未变化')
  })
})

describe('myKeyUploadPendingConfirmation', () => {
  it('distinguishes accepted-but-unconfirmed uploads from ordinary success', () => {
    expect(myKeyUploadPendingConfirmation('[upload] 云端已接收（状态：待确认）version=2')).toBe(true)
    expect(myKeyUploadPendingConfirmation('[upload] OK version=2 size=300B source_sha256=abc')).toBe(false)
    expect(myKeyUploadPendingConfirmation('[fetch] 云端配置已同步')).toBe(false)
  })
})
