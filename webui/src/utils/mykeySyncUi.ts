// MyKey sync UI helpers: status formatting, structured diff rendering, and error mapping.

import type { MyKeySyncDiffItem, MyKeySyncDiffSummary, MyKeySyncStatus } from '@/api/types'
import { errorMessageFromError, myKeySyncErrorFromError } from './sessionUi'

export type MyKeySyncAction = 'upload' | 'fetch'

export const MYKEY_SYNC_CONFIRM = {
  upload: {
    title: '将本机配置上传到云端？',
    message: '本机 mykey 将加密上传，替换云端版本。\n其他设备之后可下载这份配置，请确认它是你要共享的版本。',
    confirmText: '确认上传',
  },
  fetch: {
    title: '用云端配置替换本机配置？',
    message: '下载后会覆盖本机 mykey，现有文件会先备份。\n本机尚未上传的修改不会保留在当前配置中。',
    confirmText: '下载并替换',
  },
} as const

export function formatMyKeySyncStateLabel(status?: MyKeySyncStatus | null): string {
  switch (status?.state) {
    case 'in_sync': return '已与云端同步'
    case 'remote_newer': return '云端有新版本'
    case 'local_ahead': return '本机有未上传修改'
    case 'diverged': return '云端与本机存在差异'
    case 'remote_empty': return '云端尚无配置（空槽位）'
    case 'local_missing': return '本机尚无 mykey.py'
    default: return '尚未检查'
  }
}

function formatDiffItems(prefix: string, items: readonly MyKeySyncDiffItem[], showFields = false): string[] {
  return items.slice(0, 8).map((item) => {
    const label = item.name && item.name !== item.var ? `${item.name} (${item.var})` : item.var
    const model = item.model ? ` [${item.model}]` : ''
    const fields = showFields && item.changed_fields?.length ? `：改了 ${item.changed_fields.join(', ')}` : ''
    return `${prefix} ${label}${model}${fields}`
  }).concat(items.length > 8 ? [`${prefix} 其余 ${items.length - 8} 项…`] : [])
}

export function formatMyKeySyncDiff(diff?: MyKeySyncDiffSummary | null): string {
  if (!diff) return ''
  const lines: string[] = [
    ...formatDiffItems('+ 新增：', diff.added ?? []),
    ...formatDiffItems('~ 修改：', diff.modified ?? [], true),
    ...formatDiffItems('- 移除：', diff.removed ?? []),
  ]
  if (diff.proxy_changed) lines.push('~ 修改：全局 proxy 设置')
  if (lines.length === 0) return '模型配置结构无增删改（仅格式或注释差异）。'
  if ((diff.unchanged_count ?? 0) > 0) {
    lines.push(`（另有 ${diff.unchanged_count} 项配置未变化）`)
  }
  return lines.join('\n')
}

export function formatMyKeySyncOverview(status: MyKeySyncStatus): string {
  const lines: string[] = [`状态：${formatMyKeySyncStateLabel(status)}`]
  if (status.remote_meta) {
    const parts = [`云端版本：v${status.remote_meta.version}`]
    if (status.remote_meta.device) parts.push(`来源 ${status.remote_meta.device}`)
    if (status.remote_meta.ts) parts.push(new Date(status.remote_meta.ts).toLocaleString())
    lines.push(parts.join(' · '))
  }
  if (status.origin || status.latency_ms) {
    lines.push(`链路：直连${status.origin ? `（${status.origin}）` : ''} · ${status.latency_ms} ms`)
  }
  return lines.join('\n')
}

export function myKeyUploadPendingConfirmation(stdout = ''): boolean {
  return /\[upload\][^\n]*状态：待确认/.test(stdout)
}

export function myKeySyncSuccess(action: MyKeySyncAction, stdout = ''): string {
  const current = /^\[(?:upload|fetch)\]\s*(?:远端)?已是最新(?:，|。|\s|$)/m.test(stdout)
  if (current) return action === 'upload'
    ? '云端已是这份配置，无需重复上传。'
    : '本机配置已与云端一致。'
  return action === 'upload'
    ? '配置已上传到云端，其他设备可以下载使用。'
    : '云端配置已同步到本机，模型列表已刷新。'
}

export function myKeySyncFailure(action: MyKeySyncAction, error: unknown) {
  const baseDetail = myKeySyncErrorFromError(error)
  const primary = errorMessageFromError(error, '')
  const data = (error as { body?: { detail?: unknown } } | null)?.body?.detail
  const payload = typeof data === 'object' && data !== null ? (data as Record<string, unknown>) : {}
  const stderr = typeof payload.stderr === 'string' ? payload.stderr : ''
  const code = typeof payload.error === 'string' ? payload.error : ''
  const requestId = typeof payload.request_id === 'string' ? payload.request_id : ''
  const detail = requestId && !baseDetail.includes(requestId)
    ? `${baseDetail}\n\n请求编号（X-Request-ID）：${requestId}`
    : baseDetail
  const text = `${code}\n${primary}\n${stderr}`

  if (action === 'upload' && (code === 'sync_write_unconfirmed' || /上传写入结果未知/.test(text))) {
    return {
      title: '上传结果暂未确认',
      message: '云端可能已收到这份配置。请勿立即重复上传，请先点「对比云端」核对是否已更新。',
      detail,
    }
  }
  if (code === 'sync_conflict' || /HTTP 412|抢先更新|已被其他设备更新/.test(text)) {
    return {
      title: '云端配置已被其他设备更新',
      message: '另一台设备已上传了新版本，本次上传已自动拦截以防误覆盖。请先点击「对比云端」或下载查看差异。',
      detail,
    }
  }
  if (code === 'sync_write_key_not_configured' || /只读模式/.test(text)) {
    return {
      title: '当前设备为只读模式',
      message: '未配置高级上传口令，禁止覆盖云端配置。如需发布，请在「设置 → 密钥同步」填写上传口令。',
      detail,
    }
  }

  let message: string
  if (code === 'sync_tls_error' || /TLS 连接校验失败/.test(text)) {
    message = '无法验证同步服务的安全连接，请检查系统时间或证书。'
  } else if (/未配置同步服务地址|sync_url_not_configured/.test(text)) {
    message = '尚未配置同步服务地址。请先在「设置 → 密钥同步」中填写同步域名后重试。'
  } else if (/未配置同步密钥|sync_key_not_configured/.test(text)) {
    message = '未检测到可用的同步密钥。请在「设置 → 密钥同步」填写只读同步密钥或导入接入码后重试。'
  } else if (/404|远端无数据|暂无 mykey 配置|sync_remote_not_found|不存在/.test(text)) {
    message = action === 'upload'
      ? '未找到可上传的配置。请确认本机已配置好 mykey。'
      : '云端暂无可下载的配置（404）。请先在主设备上传一次配置，或检查同步域名。'
  } else if (/回读|校验失败|验证失败|sync_verify_failed/.test(text) && action === 'upload') {
    message = '云端可能已收到配置，但暂时未能确认结果。请勿立即重复上传，请先点「对比云端」核对。'
  } else if (/解密|口令|认证失败|decrypt|sync_decrypt_failed|sync_auth_failed/i.test(text)) {
    message = action === 'upload'
      ? '上传口令认证失败，请确认「设置 → 密钥同步」中的高级上传口令与服务端一致。'
      : '未能解密云端配置。请确认本机与其他设备使用了相同的只读同步密钥。'
  } else if (/语法|SyntaxError/.test(text)) {
    message = '配置格式有误，未能完成同步。请修正配置后重试。'
  } else if (/timeout|timed out|超时|网络|连接|HTTP|fetch|network|sync_network_error|sync_timeout/i.test(text)) {
    message = '暂时无法完成同步。请检查本机网络与同步域名后重试。'
  } else {
    message = action === 'upload'
      ? '这次上传未能完成，请查看详情了解原因后重试。'
      : '这次同步未能完成，请检查本机配置状态，查看详情后重试。'
  }
  return { title: action === 'upload' ? '暂时未能完成上传' : '暂时未能完成下载', message, detail }
}
