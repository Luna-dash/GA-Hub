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

const REQUIREMENT_LABELS: Record<string, { text: string; tone: string }> = {
  mandatory: { text: '强制走代理', tone: 'bg-status-warning-soft text-status-warning border-status-warning-line' },
  optional: { text: '可选代理', tone: 'bg-accent/10 text-accent border-accent/30' },
  always_direct: { text: '永久直连', tone: 'bg-status-success/10 text-status-success border-status-success/30' },
  direct_default: { text: '默认直连', tone: 'bg-bg-soft text-ink-muted border-line/45' },
  per_model: { text: '按模型配置', tone: 'bg-bg-soft text-ink-muted border-line/45' },
}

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
  const [downloadProxyInput, setDownloadProxyInput] = useState('')
  const [savingKey, setSavingKey] = useState<string | null>(null)
  const [probingAgy, setProbingAgy] = useState(false)

  useEffect(() => {
    if (!query.data) return
    setAgyProxyInput(query.data.agy_proxy ?? '')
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

  return (
    <QueryLoadState query={query} label="网络与代理设置" errorTitle="无法加载网络与代理设置" showDetail>
      {data && probe && (
          <div className="space-y-4">
            {/* System proxy summary */}
            <div className="ga-paper-card p-4 space-y-2.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="text-sm font-semibold text-ink">系统代理状态</div>
                  <div className="text-[11px] text-ink-faint">
                    实时探测 Windows 系统代理或环境变量，供「强制 / 跟随系统」通道复用
                  </div>
                </div>
                <button
                  type="button"
                  onClick={() => void qc.invalidateQueries({ queryKey: queryKeys.network.proxy })}
                  disabled={query.isFetching}
                  className="ga-btn-sm shrink-0"
                >
                  <RefreshCw className={`h-3 w-3 ${query.isFetching ? 'animate-spin' : ''}`} aria-hidden="true" />
                  <span>重新探测</span>
                </button>
              </div>
              <div className="ga-paper-subcard px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                <span className="text-ink-muted">当前检测结果（{systemSourceLabel(data.system_proxy_source)}）</span>
                <span className="font-mono text-ink break-all">
                  {data.system_proxy || '无可用代理（当前为直连环境）'}
                </span>
              </div>
              {data.system_pac_detected && !data.system_proxy && (
                <div className="rounded-lg border border-status-warning-line bg-status-warning-soft px-3 py-2 text-[11px] text-status-warning flex items-start gap-2">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0 mt-0.5" aria-hidden="true" />
                  <span>
                    当前系统启用了 PAC 自动代理脚本但未设置固定 HTTP/SOCKS 端口。Agy 与更新下载无法自动执行 PAC，请在下方直接填写固定代理地址（如 http://127.0.0.1:7890）。
                  </span>
                </div>
              )}
            </div>

            {/* Mandatory Agy proxy + active pre-flight check */}
            <div className="ga-paper-card p-4 space-y-3">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-semibold text-ink">Agy ACP 代理（强制）</span>
                    {probe.ok ? (
                      <span className="inline-flex items-center gap-1 rounded-full border border-status-success/40 bg-status-success/10 px-2 py-0.5 text-[11px] text-status-success">
                        <CheckCircle2 className="h-3 w-3" aria-hidden="true" />
                        已就绪
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 rounded-full border border-status-danger/40 bg-status-danger/10 px-2 py-0.5 text-[11px] text-status-danger">
                        <ShieldAlert className="h-3 w-3" aria-hidden="true" />
                        未就绪 · 已阻止直连
                      </span>
                    )}
                    {data.agy_env_override && (
                      <span className="rounded-full bg-bg-soft px-2 py-0.5 text-[11px] text-ink-faint ring-1 ring-line/45">
                        环境变量覆盖
                      </span>
                    )}
                  </div>
                  <div className="text-[11px] text-ink-faint mt-0.5">
                    Agy 对话、额度检测与登录必须通过可用代理连接；启动前会主动检测代理开关与端口连通性，未开代理将直接报错并拒绝连接。
                  </div>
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

              <div className={`rounded-lg border px-3 py-2 text-xs ${probe.ok ? 'border-status-success/35 bg-status-success/5 text-ink' : 'border-status-danger/40 bg-status-danger/10 text-status-danger'}`}>
                {probe.message || (probe.ok ? `有效代理：${data.effective_agy_proxy}` : '未检测到可用代理')}
              </div>

              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => void applyUpdate({ agy_mode: 'system' }, 'agy_mode', '已切换 Agy 为跟随系统代理')}
                  disabled={savingKey === 'agy_mode' || data.agy_env_override}
                  className={data.agy_mode === 'system' ? 'ga-btn-primary text-xs' : 'ga-btn-sm'}
                >
                  跟随系统代理
                </button>
                <button
                  type="button"
                  onClick={() => void applyUpdate({ agy_mode: 'custom' }, 'agy_mode', '已切换 Agy 为专用代理')}
                  disabled={savingKey === 'agy_mode' || data.agy_env_override}
                  className={data.agy_mode === 'custom' ? 'ga-btn-primary text-xs' : 'ga-btn-sm'}
                >
                  使用专用代理
                </button>
              </div>

              <div className="flex flex-wrap gap-2 items-center">
                <input
                  value={agyProxyInput}
                  onChange={(e) => setAgyProxyInput(e.target.value)}
                  disabled={data.agy_env_override || savingKey === 'agy_proxy'}
                  placeholder="http://127.0.0.1:7890 或 socks5h://127.0.0.1:7891"
                  aria-label="Agy 专用代理地址"
                  className="ga-input flex-1 min-w-[14rem] font-mono text-xs"
                />
                <button
                  type="button"
                  onClick={() => void applyUpdate(
                    { agy_mode: agyProxyInput.trim() ? 'custom' : data.agy_mode, agy_proxy: agyProxyInput.trim() },
                    'agy_proxy',
                    agyProxyInput.trim() ? '已保存 Agy 专用代理' : '已清除 Agy 专用代理',
                  )}
                  disabled={data.agy_env_override || savingKey === 'agy_proxy'}
                  className="ga-btn-sm"
                >
                  <Save className="h-3 w-3" aria-hidden="true" />
                  <span>{savingKey === 'agy_proxy' ? '保存中…' : '保存'}</span>
                </button>
                {data.agy_proxy && !data.agy_env_override && (
                  <button
                    type="button"
                    onClick={() => {
                      setAgyProxyInput('')
                      void applyUpdate({ agy_mode: 'system', agy_proxy: '' }, 'agy_proxy', '已清空专用代理，切回系统代理')
                    }}
                    disabled={savingKey === 'agy_proxy'}
                    className="ga-btn-sm"
                  >
                    清空
                  </button>
                )}
              </div>
            </div>

            {/* Optional update proxy & opt-in channels */}
            <div className="ga-paper-card p-4 space-y-3.5">
              <div>
                <div className="text-sm font-semibold text-ink">下载与直连服务策略</div>
                <div className="text-[11px] text-ink-faint">
                  GitHub 程序更新与海外字体回退支持可选专用代理；MyKey 同步与 Nova 远程默认直连，仅在直连不稳定时按需开启代理。
                </div>
              </div>

              <div className="space-y-1.5">
                <div className="text-xs font-medium text-ink">
                  更新下载与海外字体回退代理
                  {data.download_env_override && (
                    <span className="ml-2 rounded bg-bg-soft px-1.5 py-0.5 text-[10px] text-ink-faint">环境变量覆盖</span>
                  )}
                </div>
                <div className="flex flex-wrap gap-2 items-center">
                  <input
                    value={downloadProxyInput}
                    onChange={(e) => setDownloadProxyInput(e.target.value)}
                    disabled={data.download_env_override || savingKey === 'download_proxy'}
                    placeholder="留空则跟随系统代理；例如 http://127.0.0.1:7890"
                    aria-label="更新下载代理地址"
                    className="ga-input flex-1 min-w-[14rem] font-mono text-xs"
                  />
                  <button
                    type="button"
                    onClick={() => void applyUpdate(
                      { download_proxy: downloadProxyInput.trim() },
                      'download_proxy',
                      downloadProxyInput.trim() ? '已保存下载代理' : '已清除下载代理',
                    )}
                    disabled={data.download_env_override || savingKey === 'download_proxy'}
                    className="ga-btn-sm"
                  >
                    <Save className="h-3 w-3" aria-hidden="true" />
                    <span>{savingKey === 'download_proxy' ? '保存中…' : '保存'}</span>
                  </button>
                </div>
              </div>

              <div className="grid grid-cols-1 md:grid-cols-2 gap-3 pt-1">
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
            </div>

            {/* Channel matrix summary */}
            <div className="ga-paper-card p-4 space-y-2.5">
              <div>
                <div className="text-sm font-semibold text-ink">全应用出站通道总览</div>
                <div className="text-[11px] text-ink-faint">
                  各模块的实时生效策略：本机回环与国内字体镜像永久直连；GA Chat 对话 API 默认直连，如需代理请在「LLM 管理」中为单个模型单独设置。
                </div>
              </div>
              <div className="space-y-2">
                {(data.channels ?? []).map((ch) => {
                  const badge = REQUIREMENT_LABELS[ch.requirement] ?? {
                    text: ch.requirement,
                    tone: 'bg-bg-soft text-ink-muted border-line/45',
                  }
                  return (
                    <div key={ch.id} className="ga-paper-subcard px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-medium text-ink">{ch.label}</span>
                          <span className={`rounded-full border px-2 py-0.5 text-[10px] ${badge.tone}`}>
                            {badge.text}
                          </span>
                        </div>
                        <div className="text-[11px] text-ink-faint mt-0.5">{ch.detail}</div>
                      </div>
                      <span className="font-mono text-[11px] text-ink-muted break-all">
                        {ch.effective_proxy || (ch.effective_mode === 'blocked' ? '已拦截' : '直连')}
                      </span>
                    </div>
                  )
                })}
              </div>
            </div>
          </div>
      )}
    </QueryLoadState>
  )
}
