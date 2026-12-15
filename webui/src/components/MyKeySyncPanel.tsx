import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '@/api/client'
import type { MyKeySyncTestResult } from '@/api/types'
import { RefreshIcon, Save } from '@/components/ActionIcons'
import { QueryLoadState } from '@/components/QueryLoadState'
import { queryKeys } from '@/queries/queryKeys'
import { toast } from '@/stores/toastStore'
import { extractErrorMessage } from '@/utils/errors'

function syncKeySourceLabel(source?: string): string {
  switch (source) {
    case 'env': return '环境变量覆盖'
    case 'wincred': return 'Windows 凭据管理器'
    case 'vault': return '安全凭据库'
    case 'config': return '已自定义覆盖'
    default: return '未配置'
  }
}

export function MyKeySyncPanel() {
  const qc = useQueryClient()
  const syncConfigQuery = useQuery({ queryKey: queryKeys.mykey.syncConfig, queryFn: api.myKeySyncConfig })
  const syncKeyQuery = useQuery({ queryKey: queryKeys.mykey.syncKey, queryFn: api.myKeySyncKey })
  const autoSyncQuery = useQuery({ queryKey: ['mykey', 'auto-sync'], queryFn: api.myKeyAutoSync })
  const [syncUrl, setSyncUrl] = useState('')
  const [savingUrl, setSavingUrl] = useState(false)
  const [syncKeyInput, setSyncKeyInput] = useState('')
  const [savingKey, setSavingKey] = useState(false)
  const [writeKeyInput, setWriteKeyInput] = useState('')
  const [savingWriteKey, setSavingWriteKey] = useState(false)
  const [testingConn, setTestingConn] = useState(false)
  const [testResult, setTestResult] = useState<MyKeySyncTestResult | null>(null)
  const [exportedCode, setExportedCode] = useState<string | null>(null)
  const [exportingCode, setExportingCode] = useState(false)
  const [importCodeInput, setImportCodeInput] = useState('')
  const [importingCode, setImportingCode] = useState(false)
  const [savingAutoSync, setSavingAutoSync] = useState(false)
  const syncUrlDirtyRef = useRef(false)
  const lastSyncedUrlRef = useRef<string | null>(null)

  useEffect(() => {
    if (!syncConfigQuery.data) return
    const nextUrl = syncConfigQuery.data.sync_url || ''
    if (lastSyncedUrlRef.current === null || (!syncUrlDirtyRef.current && lastSyncedUrlRef.current !== nextUrl)) {
      setSyncUrl(nextUrl)
    }
    lastSyncedUrlRef.current = nextUrl
  }, [syncConfigQuery.data])

  const invalidateSyncQueries = async () => {
    await Promise.all([
      qc.invalidateQueries({ queryKey: ['mykey', 'auto-sync'] }),
      qc.invalidateQueries({ queryKey: queryKeys.mykey.syncStatus }),
    ])
  }

  const saveSyncUrl = async (nextValue: string) => {
    setSavingUrl(true)
    try {
      const saved = await api.saveMyKeySyncConfig(nextValue.trim())
      syncUrlDirtyRef.current = false
      lastSyncedUrlRef.current = saved.sync_url
      setSyncUrl(saved.sync_url)
      qc.setQueryData(queryKeys.mykey.syncConfig, saved)
      setTestResult(null)
      await invalidateSyncQueries()
      toast.success(saved.sync_url ? '同步域名已保存' : '已清除同步域名配置')
    } catch (e: unknown) {
      toast.error(`保存失败：${extractErrorMessage(e)}`)
    } finally {
      setSavingUrl(false)
    }
  }

  const runConnectionTest = async () => {
    setTestingConn(true)
    try {
      const result = await api.testMyKeySyncConnection()
      setTestResult(result)
      if (result.ok) toast.success('同步连接测试通过')
      else toast.error('连接测试未全部通过，请查看检查结果')
    } catch (e: unknown) {
      setTestResult(null)
      toast.error(`连接测试失败：${extractErrorMessage(e)}`)
    } finally {
      setTestingConn(false)
    }
  }

  const saveSyncKey = async (nextKey: string, clear = false) => {
    setSavingKey(true)
    try {
      const saved = await api.saveMyKeySyncKey(clear ? { clear: true } : { sync_key: nextKey.trim() })
      qc.setQueryData(queryKeys.mykey.syncKey, saved)
      setSyncKeyInput('')
      setExportedCode(null)
      setTestResult(null)
      await invalidateSyncQueries()
      toast.success(clear ? '已清除只读同步密钥' : '只读同步密钥已存入系统凭据')
    } catch (e: unknown) {
      toast.error(`保存密钥失败：${extractErrorMessage(e)}`)
    } finally {
      setSavingKey(false)
    }
  }

  const saveWriteKey = async (nextToken: string, clear = false) => {
    setSavingWriteKey(true)
    try {
      const saved = await api.saveMyKeyWriteKey(clear ? { clear: true } : { write_token: nextToken.trim() })
      qc.setQueryData(queryKeys.mykey.syncKey, saved)
      setWriteKeyInput('')
      setTestResult(null)
      await invalidateSyncQueries()
      toast.success(clear ? '已清除上传口令（已切回只读模式）' : '高级上传口令已存入系统凭据')
    } catch (e: unknown) {
      toast.error(`保存上传口令失败：${extractErrorMessage(e)}`)
    } finally {
      setSavingWriteKey(false)
    }
  }

  const exportOnboarding = async () => {
    setExportingCode(true)
    try {
      const { code } = await api.exportMyKeyOnboarding()
      setExportedCode(code)
      if (navigator.clipboard?.writeText) {
        try {
          await navigator.clipboard.writeText(code)
          toast.success('已复制只读设备接入码（不含上传口令）')
          return
        } catch { /* fall through to inline display */ }
      }
      toast.success('已生成只读设备接入码，请从下方复制')
    } catch (e: unknown) {
      toast.error(`生成接入码失败：${extractErrorMessage(e)}`)
    } finally {
      setExportingCode(false)
    }
  }

  const importOnboarding = async () => {
    const trimmed = importCodeInput.trim()
    if (!trimmed) return
    setImportingCode(true)
    try {
      const result = await api.importMyKeyOnboarding(trimmed)
      syncUrlDirtyRef.current = false
      lastSyncedUrlRef.current = result.config.sync_url
      setSyncUrl(result.config.sync_url)
      qc.setQueryData(queryKeys.mykey.syncConfig, result.config)
      qc.setQueryData(queryKeys.mykey.syncKey, result.key)
      setImportCodeInput('')
      setTestResult(null)
      await invalidateSyncQueries()
      toast.success('已导入同步域名与只读密钥')
    } catch (e: unknown) {
      toast.error(`导入接入码失败：${extractErrorMessage(e)}`)
    } finally {
      setImportingCode(false)
    }
  }

  const updateAutoSync = async (enabled: boolean, mode?: 'auto' | 'notify') => {
    setSavingAutoSync(true)
    try {
      const updated = await api.setMyKeyAutoSync(enabled, mode)
      qc.setQueryData(['mykey', 'auto-sync'], updated)
    } catch (e: unknown) {
      toast.error(`更新自动同步设置失败：${extractErrorMessage(e)}`)
    } finally {
      setSavingAutoSync(false)
    }
  }

  const configured = Boolean(syncConfigQuery.data?.effective_url)
  const keyStatus = syncKeyQuery.data
  const keyConfigured = Boolean(keyStatus?.key_configured)
  const writeConfigured = Boolean(keyStatus?.write_key_configured)
  const canUpload = Boolean(keyStatus?.can_upload ?? writeConfigured)

  return (
    <div className="space-y-4">
      <div className="ga-paper-card p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <div className="text-sm font-semibold text-ink">同步服务域名</div>
              {syncConfigQuery.data && (
                <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium border ${configured ? 'border-line/60 bg-bg-soft text-ink' : 'border-status-warning-line bg-status-warning-soft text-status-warning'}`}>
                  {configured ? '已配置' : '未配置'}
                </span>
              )}
            </div>
          </div>
          <button
            type="button"
            disabled={testingConn || !configured}
            onClick={() => void runConnectionTest()}
            className="ga-btn shrink-0"
          >
            <RefreshIcon spinning={testingConn} size={13} />
            <span>{testingConn ? '测试中…' : '测试连接'}</span>
          </button>
        </div>

        <QueryLoadState query={syncConfigQuery} label="同步服务配置" showDetail>
          <form
            className="flex flex-wrap items-center gap-2"
            onSubmit={(e) => {
              e.preventDefault()
              void saveSyncUrl(syncUrl)
            }}
          >
            <input
              type="text"
              value={syncUrl}
              onChange={(e) => {
                syncUrlDirtyRef.current = true
                setSyncUrl(e.target.value)
              }}
              placeholder="https://sync.example.com"
              aria-label="同步服务域名"
              disabled={savingUrl}
              className="ga-input min-w-[16rem] flex-1 font-mono text-sm"
            />
            <button
              type="submit"
              disabled={savingUrl}
              className="ga-btn-primary shrink-0"
            >
              <Save className="h-3.5 w-3.5" aria-hidden="true" />
              <span>{savingUrl ? '保存中…' : '保存'}</span>
            </button>
            {syncUrl.trim() && (
              <button
                type="button"
                disabled={savingUrl}
                onClick={() => {
                  syncUrlDirtyRef.current = true
                  setSyncUrl('')
                  void saveSyncUrl('')
                }}
                className="ga-btn shrink-0"
              >
                <span>清空</span>
              </button>
            )}
          </form>
          {syncConfigQuery.data?.env_override && (
            <div className="text-xs text-status-warning">
              当前检测到环境变量 GA_MYKEY_SYNC_URL 覆盖（生效地址：<span className="font-mono">{syncConfigQuery.data.effective_url}</span>）。
            </div>
          )}
          {testResult && (
            <div className="mt-2 rounded-lg border border-line/60 bg-bg-soft/65 p-3 space-y-1.5 text-xs">
              {(testResult.steps ?? []).map((step) => (
                <div key={step.id} className="flex items-start justify-between gap-2">
                  <span className={step.ok ? 'text-status-success font-medium' : 'text-status-danger font-medium'}>
                    {step.ok ? '✓' : '✗'} {step.label}
                  </span>
                  <span className="text-ink-muted text-right break-all">
                    {step.detail}{step.request_id ? ` · ID ${step.request_id.slice(0, 8)}` : ''}
                  </span>
                </div>
              ))}
            </div>
          )}
        </QueryLoadState>
      </div>

      <div className="ga-paper-card p-4 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <div className="text-sm font-semibold text-ink">mykey 同步权限与密钥</div>
            {keyStatus && (
              <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium border ${canUpload ? 'border-accent/45 bg-accent/10 text-accent' : keyConfigured ? 'border-line/60 bg-bg-soft text-ink' : 'border-status-warning-line bg-status-warning-soft text-status-warning'}`}>
                {canUpload ? '读写权限（可上传）' : keyConfigured ? '只读权限（仅下载）' : '未配置'}
              </span>
            )}
          </div>
        </div>

        <QueryLoadState query={syncKeyQuery} label="同步密钥状态" showDetail>
          <div className="space-y-4">
            <div className="space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs font-medium text-ink">只读同步密钥（所有设备）</span>
                {keyStatus && (
                  <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium border ${keyConfigured ? 'border-line/60 bg-bg-soft text-ink' : 'border-status-warning-line bg-status-warning-soft text-status-warning'}`}>
                    {syncKeySourceLabel(keyStatus.key_source)}
                  </span>
                )}
                {keyStatus?.key_preview && (
                  <span className="font-mono text-[11px] text-ink-faint">{keyStatus.key_preview}</span>
                )}
              </div>
              <form
                className="flex flex-wrap items-center gap-2"
                onSubmit={(e) => {
                  e.preventDefault()
                  if (syncKeyInput.trim()) void saveSyncKey(syncKeyInput, false)
                }}
              >
                <input
                  type="password"
                  value={syncKeyInput}
                  onChange={(e) => setSyncKeyInput(e.target.value)}
                  placeholder="输入只读同步密钥（仅用于查状态、下载与解密）"
                  aria-label="同步密钥"
                  disabled={savingKey}
                  autoComplete="off"
                  className="ga-input min-w-[16rem] flex-1 font-mono text-sm"
                />
                <button
                  type="submit"
                  disabled={savingKey || !syncKeyInput.trim()}
                  className="ga-btn-primary shrink-0"
                >
                  <Save className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{savingKey ? '保存中…' : '保存密钥'}</span>
                </button>
                {keyStatus?.has_custom_key && (
                  <button
                    type="button"
                    disabled={savingKey}
                    onClick={() => void saveSyncKey('', true)}
                    className="ga-btn shrink-0"
                  >
                    <span>恢复默认</span>
                  </button>
                )}
              </form>
            </div>

            <hr className="ga-hairline" />

            <div className="space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs font-medium text-ink">高级上传口令（仅主力发布设备）</span>
                {keyStatus && (
                  <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium border ${writeConfigured ? 'border-line/60 bg-bg-soft text-ink' : 'border-line/50 bg-bg-soft text-ink-faint'}`}>
                    {writeConfigured ? syncKeySourceLabel(keyStatus.write_key_source) : '未配置'}
                  </span>
                )}
                {keyStatus?.write_key_preview && (
                  <span className="font-mono text-[11px] text-ink-faint">{keyStatus.write_key_preview}</span>
                )}
              </div>
              <form
                className="flex flex-wrap items-center gap-2"
                onSubmit={(e) => {
                  e.preventDefault()
                  if (writeKeyInput.trim()) void saveWriteKey(writeKeyInput, false)
                }}
              >
                <input
                  type="password"
                  value={writeKeyInput}
                  onChange={(e) => setWriteKeyInput(e.target.value)}
                  placeholder="输入高级上传口令（留空则保持只读权限）"
                  aria-label="高级上传口令"
                  disabled={savingWriteKey}
                  autoComplete="off"
                  className="ga-input min-w-[16rem] flex-1 font-mono text-sm"
                />
                <button
                  type="submit"
                  disabled={savingWriteKey || !writeKeyInput.trim()}
                  className="ga-btn-primary shrink-0"
                >
                  <Save className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{savingWriteKey ? '保存中…' : '保存上传口令'}</span>
                </button>
                {keyStatus?.has_custom_write_key && (
                  <button
                    type="button"
                    disabled={savingWriteKey}
                    onClick={() => void saveWriteKey('', true)}
                    className="ga-btn shrink-0"
                  >
                    <span>清除上传口令</span>
                  </button>
                )}
              </form>
            </div>
          </div>
        </QueryLoadState>
      </div>

      <div className="ga-paper-card p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="text-sm font-semibold text-ink">新设备接入码</div>
          <button
            type="button"
            disabled={exportingCode || !configured || !keyConfigured}
            onClick={() => void exportOnboarding()}
            className="ga-btn shrink-0"
          >
            <span>{exportingCode ? '生成中…' : '复制只读接入码'}</span>
          </button>
        </div>
        {exportedCode && (
          <input
            type="text"
            readOnly
            value={exportedCode}
            aria-label="已导出的只读接入码"
            onFocus={(e) => e.currentTarget.select()}
            className="ga-input w-full font-mono text-xs"
          />
        )}
        <form
          className="flex flex-wrap items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            void importOnboarding()
          }}
        >
          <input
            type="password"
            value={importCodeInput}
            onChange={(e) => setImportCodeInput(e.target.value)}
            placeholder="在新设备上粘贴 gamk1:... 接入码"
            aria-label="导入接入码"
            disabled={importingCode}
            autoComplete="off"
            className="ga-input min-w-[16rem] flex-1 font-mono text-sm"
          />
          <button
            type="submit"
            disabled={importingCode || !importCodeInput.trim()}
            className="ga-btn-primary shrink-0"
          >
            <span>{importingCode ? '导入中…' : '粘贴并导入'}</span>
          </button>
        </form>
      </div>

      <div className="ga-paper-card p-4 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="text-sm font-semibold text-ink">每日自动同步</div>
          <label className="inline-flex items-center gap-2 rounded-lg bg-bg-soft/75 px-3 py-1.5 text-xs font-medium text-ink ring-1 ring-line/45 cursor-pointer">
            <input
              type="checkbox"
              aria-label="设置页启用每日自动同步"
              checked={autoSyncQuery.data?.enabled ?? false}
              disabled={!autoSyncQuery.data || savingAutoSync}
              onChange={(e) => void updateAutoSync(e.target.checked, autoSyncQuery.data?.mode === 'notify' ? 'notify' : 'auto')}
            />
            <span>{autoSyncQuery.data?.enabled ? '已开启' : '未开启'}</span>
          </label>
        </div>
        {autoSyncQuery.data && (
          <div className="flex flex-wrap items-center justify-between gap-3 text-xs text-ink-faint">
            <span>
              {autoSyncQuery.data.running ? '正在检查云端…' : autoSyncQuery.data.message}
              {autoSyncQuery.data.last_checked ? ` · 最近检查 ${new Date(autoSyncQuery.data.last_checked).toLocaleString()}` : ''}
            </span>
            <select
              aria-label="发现云端更新时的处理方式"
              value={autoSyncQuery.data.mode === 'notify' ? 'notify' : 'auto'}
              disabled={savingAutoSync}
              onChange={(e) => void updateAutoSync(autoSyncQuery.data?.enabled ?? false, e.target.value as 'auto' | 'notify')}
              className="ga-input w-auto py-1 text-xs"
            >
              <option value="auto">发现新版时自动下载覆盖</option>
              <option value="notify">发现新版时仅提醒我</option>
            </select>
          </div>
        )}
      </div>
    </div>
  )
}
