// MyKey sync page UI visibility (localStorage-backed, cross-page synced).
//
// 上传 mykey 会用本机内容覆盖同步服务器版本，属于高风险低频操作：
// 按钮默认隐藏，需在「设置」页手动确认后才显示（见 Settings 的 mykey 同步面板）。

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

/** Script output is diagnostic evidence, never the user-facing success text. */
/** True when the PUT was accepted but the exact read-back hash has not yet
 * propagated. Must not be shown as a plain failure: retrying immediately could
 * overwrite a newer remote version. */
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

/** Explain the next step without pretending a failed upload never reached the
 * server or a failed reload never replaced the local file. Keep evidence folded. */
export function myKeySyncFailure(action: MyKeySyncAction, error: unknown) {
  const detail = myKeySyncErrorFromError(error)
  const primary = errorMessageFromError(error, '')
  const data = (error as { body?: { detail?: unknown } } | null)?.body?.detail
  const stderr = typeof data === 'object' && data !== null && 'stderr' in data ? String(data.stderr ?? '') : ''
  // Exclude command/path metadata: python.exe is present for every failure.
  const code = typeof data === 'object' && data !== null && 'error' in data ? String(data.error ?? '') : ''
  const text = `${code}\n${primary}\n${stderr}`
  let message: string
  if (action === 'upload' && (code === 'sync_write_unconfirmed' || /上传写入结果未知/.test(text))) {
    return {
      title: '上传结果暂未确认',
      message: '云端可能已收到这份配置。请勿立即重复上传，稍后在其他设备下载核对；下载前请先确认该设备没有未上传的本地修改。',
      detail,
    }
  }
  if (code === 'sync_tls_error' || /TLS 连接校验失败/.test(text)) {
    message = '无法验证同步服务的安全连接，请检查系统时间、证书及代理。'
  } else if (/未配置同步服务地址|sync_url_not_configured/.test(text)) {
    message = '尚未配置同步服务地址。请先在「设置 → 密钥同步」中填写同步域名后重试。'
  } else if (/未配置同步密钥|sync_key_not_configured/.test(text)) {
    message = '未检测到可用的同步密钥。请在「设置 → 密钥同步」填写同步密钥后重试。'
  } else if (/404|远端无数据|暂无 mykey 配置|sync_remote_not_found|不存在/.test(text)) {
    message = action === 'upload' ? '未找到可上传的配置或同步组件。请确认本机已配置好 mykey。'
      : '云端暂无可下载的配置（404）。请先在主设备上传一次配置，或检查同步域名。'
  } else if (/回读|校验失败|验证失败|sync_verify_failed/.test(text) && action === 'upload') {
    message = '云端可能已收到配置，但暂时未能确认结果。请勿立即重复上传，稍后先下载核对。'
  } else if (/cryptography|Python|解释器/i.test(text)) {
    message = '同步环境还没准备好。请检查设置后重试。'
  } else if (/解密|口令|认证失败|decrypt|sync_decrypt_failed|sync_auth_failed/i.test(text)) {
    message = '未能解密或认证云端配置。请确认本机与其他设备使用了相同的同步密钥。'
  } else if (/代理|sync_proxy_error/i.test(text)) {
    message = '无法通过下载专属代理连接同步服务，请检查「设置」中的代理地址。'
  } else if (/语法|SyntaxError/.test(text)) {
    message = '配置格式有误，未能完成同步。请修正配置后重试。'
  } else if (/timeout|timed out|超时|网络|连接|HTTP|fetch|network|sync_network_error|sync_timeout/i.test(text)) {
    message = '暂时无法完成同步。请检查网络、代理配置和同步服务后重试。'
  } else {
    message = action === 'upload' ? '这次上传未能完成，请查看详情了解原因后重试。'
      : '这次同步未能完成，请检查本机配置状态，查看详情后重试。'
  }
  return { title: action === 'upload' ? '暂时未能完成上传' : '暂时未能完成下载', message, detail }
}

import { storageKeys } from '@/config/storageKeys'
import { syncUiSetting } from '@/stores/uiSettingsStore'

export const MYKEY_SHOW_UPLOAD_KEY = storageKeys.mykeyShowUpload
export const MYKEY_SHOW_UPLOAD_EVENT = 'gahub:mykey-show-upload'

export function getMyKeyShowUpload(): boolean {
  try {
    return localStorage.getItem(MYKEY_SHOW_UPLOAD_KEY) === '1'
  } catch {
    return false
  }
}

export function setMyKeyShowUpload(value: boolean): boolean {
  const serialized = value ? '1' : '0'
  try {
    localStorage.setItem(MYKEY_SHOW_UPLOAD_KEY, serialized)
  } catch { /* storage unavailable — keep in-memory only */ }
  syncUiSetting(MYKEY_SHOW_UPLOAD_KEY, serialized)
  window.dispatchEvent(new CustomEvent<boolean>(MYKEY_SHOW_UPLOAD_EVENT, { detail: value }))
  return value
}
