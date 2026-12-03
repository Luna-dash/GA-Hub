import { useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Activity, AlertTriangle, CheckCircle2, RefreshCw, ShieldAlert } from 'lucide-react'
import { Save } from '@/components/ActionIcons'
import { QueryLoadState } from '@/components/QueryLoadState'
import {
  networkApi,
  type AgyProxyProbe,
  type NetworkGovernanceConfig,
  type NetworkGovernancePatch,
} from '@/api/client'
import { queryKeys } from '@/queries/queryKeys'
import { toast } from '@/stores/toastStore'
import { extractErrorMessage } from '@/utils/errors'

type OptionalMode = 'direct' | 'system' | 'updates_proxy'

const OPTIONAL_MODE_OPTIONS: { value: OptionalMode; label: string }[] = [
  { value: 'direct', label: '直连（推荐）' },
  { value: 'system', label: '跟随系统代理' },
  { value: 'updates_proxy', label: '使用更新下载代理' },
]

function systemSourceLabel(source?: string | null): string {
  if (source === 'system_registry') return 'Windows 系统代理'
  if (source === 'env') return '环境变量'
  return '未检测到'
}

export function NetworkProxyPanel() {
  const qc = useQueryClient()
  const query = useQuery({
    queryKey: queryKeys.network.proxy,
    queryFn: ({ signal }) => networkApi.status(signal),
  })

  const [agyProxyInput, setAgyProxyInput] = useState('')
  const [agyDraftCustom, setAgyDraftCustom] = useState(false)
  const [downloadProxyInput, setDownloadProxyInput] = useState('')
  const [savingKey, setSavingKey] = useState<string | null>(null)
  const [probingAgy, setProbingAgy] = useState(false)

  useEffect(() => {
    if (!query.data) return
    setAgyProxyInput(query.data.agy_proxy ?? '')
    setAgyDraftCustom(query.data.agy_mode === 'custom')
    setDownloadProxyInput(query.data.download_proxy ?? '')
  }, [query.data])

  const applyUpdate = async (patch: NetworkGovernancePatch, key: string, okText: string) => {
    setSavingKey(key)
    try {
      const next = await networkApi.save(patch)
      qc.setQueryData<NetworkGovernanceConfig>(queryKeys.network.proxy, next)
      if (patch.download_proxy !== undefined) {
        await qc.invalidateQueries({ queryKey: queryKeys.updates.downloadProxy })
      }
      toast.success(okText)
    } catch (e: unknown) {
      toast.error(`保存失败：${extractErrorMessage(e)}`)
    } finally {
      setSavingKey(null)
    }
  }

  const probeAgy = async () => {
    setProbingAgy(true)
    try {
      const res: AgyProxyProbe = await networkApi.probeAgy()
      const current = qc.getQueryData<NetworkGovernanceConfig>(queryKeys.network.proxy)
      if (current) {
        qc.setQueryData<NetworkGovernanceConfig>(queryKeys.network.proxy, {
          ...current,
          agy_probe: res,
          effective_agy_proxy: res.display || '',
        })
      }
      await qc.invalidateQueries({ queryKey: queryKeys.network.proxy })
      await qc.invalidateQueries({ queryKey: ['anti-daemon-status'] })
      if (res.ok) {
        toast.success(res.message || 'Agy 代理检测通过')
      } else {
        toast.error(res.message || 'Agy 代理未就绪')
      }
    } catch (e: unknown) {
      toast.error(`检测失败：${extractErrorMessage(e)}`)
    } finally {
      setProbingAgy(false)
    }
  }

  const data = query.data
  const probe = data?.agy_probe

  const handleSelectAgyMode = (mode: 'system' | 'custom') => {
    if (!data || data.agy_env_override || savingKey === 'agy_mode') return
    if (mode === 'system') {
      setAgyDraftCustom(false)
      if (data.agy_mode !== 'system') {
        void applyUpdate({ agy_mode: 'system' }, 'agy_mode', '已切换 Agy 为跟随系统代理')
      }
      return
    }
    setAgyDraftCustom(true)
    if (data.agy_proxy && data.agy_mode !== 'custom') {
      void applyUpdate({ agy_mode: 'custom' }, 'agy_mode', '已切换 Agy 为专用代理')
    }
  }

  const agyCustomView = Boolean(data && (data.agy_mode === 'custom' || agyDraftCustom))
  const agyTrimmed = agyProxyInput.trim()
  const agySaveDisabled = !data
    || data.agy_env_override
    || savingKey === 'agy_proxy'
    || !agyTrimmed
    || (data.agy_mode === 'custom' && agyTrimmed === (data.agy_proxy ?? ''))

  const dlTrimmed = downloadProxyInput.trim()
  const dlSaveDisabled = !data
    || data.download_env_override
    || savingKey === 'download_proxy'
    || dlTrimmed === (data.download_proxy ?? '')

  const downloadEffectiveLabel = data
    ? data.download_env_override
      ? `环境变量覆盖：${data.effective_download_proxy}`
      : data.effective_download_proxy
        ? `当前生效：${data.effective_download_proxy}`
        : data.system_proxy
          ? `跟随系统：${data.system_proxy}`
          : '当前直连'
    : ''

  return (
    <QueryLoadState query={query} label="网络与代理设置" errorTitle="无法加载网络与代理设置" showDetail>
      {data && probe && (
        <div className="space-y-3">
          {/* Card 1: System proxy status strip + Mandatory Agy ACP proxy */}
          <div className="ga-paper-card p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line/55 bg-bg-soft/50 px-3 py-2 text-xs">
              <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 min-w-0">
                <span className="font-medium text-ink-muted">
                  系统代理（{systemSourceLabel(data.system_proxy_source)}）
                </span>
                <span className="font-mono text-ink break-all">
                  {data.system_proxy || '无可用代理（直连）'}
                </span>
              </div>
              <button
                type="button"
                onClick={() => void qc.invalidateQueries({ queryKey: queryKeys.network.proxy })}
                disabled={query.isFetching}
                className="ga-btn-sm px-2 py-1 text-[11px] shrink-0"
              >
                <RefreshCw className={`h-3 w-3 ${query.isFetching ? 'animate-spin' : ''}`} aria-hidden="true" />
                <span>重新探测</span>
              </button>
            </div>

            {data.system_pac_detected && !data.system_proxy && (
              <div className="rounded-lg border border-status-warning-line bg-status-warning-soft px-3 py-2 text-[11px] text-status-warning flex items-start gap-2">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0 mt-0.5" aria-hidden="true" />
                <span>
                  检测到 PAC 自动代理脚本但无固定端口；请开启固定 HTTP/SOCKS 端口，或直接在下方配置固定代理地址。
                </span>
              </div>
            )}

            <div className="space-y-2.5 border-t border-line/45 pt-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2 min-w-0">
                  <span className="text-sm font-semibold text-ink">Agy ACP 代理</span>
                  <span className="rounded-full border border-status-warning-line bg-status-warning-soft px-2 py-0.5 text-[10px] font-medium text-status-warning">
                    强制
                  </span>
                  {probe.ok ? (
                    <span className="inline-flex items-center gap-1 rounded-full border border-status-success/40 bg-status-success/10 px-2 py-0.5 text-[11px] text-status-success">
                      <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                      <span>已就绪{data.effective_agy_proxy ? ` · ${data.effective_agy_proxy}` : ''}</span>
                    </span>
                  ) : (
                    <span className="inline-flex items-center gap-1 rounded-full border border-status-danger/40 bg-status-danger/10 px-2 py-0.5 text-[11px] text-status-danger">
                      <ShieldAlert className="h-3 w-3" aria-hidden="true" />
                      <span>未就绪 · 已阻止直连</span>
                    </span>
                  )}
                  {data.agy_env_override && (
                    <span className="rounded-full bg-bg-soft px-2 py-0.5 text-[10px] text-ink-faint ring-1 ring-line/45">
                      环境变量覆盖
                    </span>
                  )}
                </div>

                <div className="flex flex-wrap items-center gap-2 shrink-0">
                  <div className="ga-segmented text-xs" role="group" aria-label="Agy 代理模式">
                    <button
                      type="button"
                      aria-pressed={!agyCustomView}
                      disabled={savingKey === 'agy_mode' || data.agy_env_override}
                      onClick={() => handleSelectAgyMode('system')}
                      className={`ga-segmented-btn ${!agyCustomView ? 'ga-segmented-btn-active' : ''}`}
                    >
                      跟随系统代理
                    </button>
                    <button
                      type="button"
                      aria-pressed={agyCustomView}
                      disabled={savingKey === 'agy_mode' || data.agy_env_override}
                      onClick={() => handleSelectAgyMode('custom')}
                      className={`ga-segmented-btn ${agyCustomView ? 'ga-segmented-btn-active' : ''}`}
                    >
                      使用专用代理
                    </button>
                  </div>
                  <button
                    type="button"
                    onClick={() => void probeAgy()}
                    disabled={probingAgy}
                    className="ga-btn-sm shrink-0"
                  >
                    <Activity className="h-3 w-3" aria-hidden="true" />
                    <span>{probingAgy ? '检测中…' : '立即检测代理'}</span>
                  </button>
                </div>
              </div>

              {!probe.ok && (
                <div className="rounded-lg border border-status-danger/40 bg-status-danger/10 px-3 py-1.5 text-xs text-status-danger">
                  {probe.message || '未检测到可用代理，请开启系统代理或配置专用代理。'}
                </div>
              )}

              {agyCustomView && (
                <form
                  className="flex flex-wrap items-center gap-2"
                  onSubmit={(e) => {
                    e.preventDefault()
                    if (!agySaveDisabled) {
                      void applyUpdate(
                        { agy_mode: 'custom', agy_proxy: agyTrimmed },
                        'agy_proxy',
                        '已保存并启用 Agy 专用代理',
                      )
                    }
                  }}
                >
                  <input
                    value={agyProxyInput}
                    onChange={(e) => setAgyProxyInput(e.target.value)}
                    disabled={data.agy_env_override || savingKey === 'agy_proxy'}
                    placeholder="http://127.0.0.1:7890 或 socks5h://127.0.0.1:7891"
                    aria-label="Agy 专用代理地址"
                    className="ga-input min-w-0 flex-1 font-mono text-xs"
                  />
                  <button
                    type="submit"
                    disabled={agySaveDisabled}
                    className="ga-btn-primary shrink-0"
                  >
                    <Save className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>{savingKey === 'agy_proxy' ? '保存中…' : '保存'}</span>
                  </button>
                  {(data.agy_proxy || agyProxyInput) && !data.agy_env_override && (
                    <button
                      type="button"
                      onClick={() => {
                        setAgyProxyInput('')
                        setAgyDraftCustom(false)
                        if (data.agy_proxy || data.agy_mode === 'custom') {
                          void applyUpdate({ agy_mode: 'system', agy_proxy: '' }, 'agy_proxy', '已清空专用代理，切回系统代理')
                        }
                      }}
                      disabled={savingKey === 'agy_proxy'}
                      className="ga-btn shrink-0"
                    >
                      清空
                    </button>
                  )}
                </form>
              )}
            </div>
          </div>

          {/* Card 2: Optional download proxy + direct-default service routing */}
          <div className="ga-paper-card p-4 space-y-3">
            <div className="space-y-1.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-sm font-semibold text-ink">下载与服务分流</span>
                <span className="rounded-full border border-line/55 bg-bg-soft px-2 py-0.5 text-[10px] font-mono text-ink-muted">
                  {downloadEffectiveLabel}
                </span>
              </div>
              <form
                className="flex flex-wrap items-center gap-2"
                onSubmit={(e) => {
                  e.preventDefault()
                  if (!dlSaveDisabled) {
                    void applyUpdate(
                      { download_proxy: dlTrimmed },
                      'download_proxy',
                      dlTrimmed ? '已保存下载代理' : '已清除下载代理',
                    )
                  }
                }}
              >
                <input
                  value={downloadProxyInput}
                  onChange={(e) => setDownloadProxyInput(e.target.value)}
                  disabled={data.download_env_override || savingKey === 'download_proxy'}
                  placeholder="更新与海外字体代理（留空则跟随系统代理，如 http://127.0.0.1:7890）"
                  aria-label="更新下载代理地址"
                  className="ga-input min-w-0 flex-1 font-mono text-xs"
                />
                <button
                  type="submit"
                  disabled={dlSaveDisabled}
                  className="ga-btn-primary shrink-0"
                >
                  <Save className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{savingKey === 'download_proxy' ? '保存中…' : '保存'}</span>
                </button>
                {data.download_proxy && !data.download_env_override && (
                  <button
                    type="button"
                    onClick={() => {
                      setDownloadProxyInput('')
                      void applyUpdate({ download_proxy: '' }, 'download_proxy', '已清除下载代理')
                    }}
                    disabled={savingKey === 'download_proxy'}
                    className="ga-btn shrink-0"
                  >
                    清空
                  </button>
                )}
              </form>
            </div>

            <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5 border-t border-line/45 pt-2.5">
              <label className="block space-y-1">
                <span className="text-xs font-medium text-ink">MyKey 云端同步（EdgeOne）</span>
                <select
                  aria-label="MyKey 云端同步代理策略"
                  value={data.mykey_sync_mode}
                  disabled={savingKey === 'mykey_sync_mode'}
                  onChange={(e) => void applyUpdate(
                    { mykey_sync_mode: e.target.value as OptionalMode },
                    'mykey_sync_mode',
                    '已更新 MyKey 同步代理策略',
                  )}
                  className="ga-input text-xs w-full"
                >
                  {OPTIONAL_MODE_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>{opt.label}</option>
                  ))}
                </select>
              </label>

              <label className="block space-y-1">
                <span className="text-xs font-medium text-ink">Nova 远程连接</span>
                <select
                  aria-label="Nova 远程连接代理策略"
                  value={data.nova_mode}
                  disabled={savingKey === 'nova_mode'}
                  onChange={(e) => void applyUpdate(
                    { nova_mode: e.target.value as OptionalMode },
                    'nova_mode',
                    '已更新 Nova 远程代理策略',
                  )}
                  className="ga-input text-xs w-full"
                >
                  {OPTIONAL_MODE_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>{opt.label}</option>
                  ))}
                </select>
              </label>
            </div>

            <p className="border-t border-line/45 pt-2 text-[11px] text-ink-faint">
              固定直连：国内字体镜像（npmmirror）· 本机回环通信；GA Chat 模型默认直连，如需代理请在「LLM 管理」按模型单独配置。
            </p>
          </div>
        </div>
      )}
    </QueryLoadState>
  )
}
