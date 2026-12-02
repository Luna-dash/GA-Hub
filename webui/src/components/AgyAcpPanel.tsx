import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Search } from 'lucide-react'
import { FolderOpen, Save } from '@/components/ActionIcons'
import { QueryLoadState } from '@/components/QueryLoadState'
import { antiApi, type AgyAcpCandidate, type AgyAcpConfig } from '@/api/client'
import { queryKeys } from '@/queries/queryKeys'
import { toast } from '@/stores/toastStore'
import { isTauriDesktop, selectExecutable } from '@/utils/desktop'
import { extractErrorMessage } from '@/utils/errors'

const SOURCE_LABELS: Record<string, string> = {
  env: '环境变量',
  config: '已保存配置',
  config_missing: '已保存路径（缺失）',
  path: '系统 PATH',
  home: '~/.gemini/bin',
  install: '默认安装目录',
  custom: '手动指定',
}

function sourceLabel(source: string | null | undefined): string {
  if (!source) return '未知'
  return SOURCE_LABELS[source] ?? source
}

export function AgyAcpPanel() {
  const qc = useQueryClient()
  const configQuery = useQuery({
    queryKey: queryKeys.anti.acpConfig,
    queryFn: ({ signal }) => antiApi.acpConfig(signal),
  })
  const [pathInput, setPathInput] = useState('')
  const [compactInput, setCompactInput] = useState('')
  const [candidates, setCandidates] = useState<AgyAcpCandidate[] | null>(null)
  const [scanning, setScanning] = useState(false)
  const [picking, setPicking] = useState(false)
  const [saving, setSaving] = useState(false)
  const [savingCompact, setSavingCompact] = useState(false)
  const dirtyRef = useRef(false)
  const lastSavedRef = useRef<string | null>(null)
  const compactDirtyRef = useRef(false)
  const lastSavedCompactRef = useRef<string | null>(null)

  useEffect(() => {
    if (!configQuery.data) return
    const nextSaved = configQuery.data.saved_path || ''
    if (lastSavedRef.current === null || (!dirtyRef.current && lastSavedRef.current !== nextSaved)) {
      setPathInput(nextSaved)
    }
    lastSavedRef.current = nextSaved

    const nextCompact = configQuery.data.auto_compact_override || ''
    if (
      lastSavedCompactRef.current === null
      || (!compactDirtyRef.current && lastSavedCompactRef.current !== nextCompact)
    ) {
      setCompactInput(nextCompact)
    }
    lastSavedCompactRef.current = nextCompact
  }, [configQuery.data])

  const applyConfigUpdate = async (next: AgyAcpConfig) => {
    dirtyRef.current = false
    lastSavedRef.current = next.saved_path || ''
    setPathInput(next.saved_path || '')
    compactDirtyRef.current = false
    const nextCompact = next.auto_compact_override || ''
    lastSavedCompactRef.current = nextCompact
    setCompactInput(nextCompact)
    qc.setQueryData(queryKeys.anti.acpConfig, next)
    await qc.invalidateQueries({ queryKey: ['anti-daemon-status'] })
  }

  const scan = async () => {
    setScanning(true)
    try {
      const current = configQuery.data
      const shouldAutoRecord = !current?.saved_path || !current.saved_exists
      const result = await antiApi.discoverAcp(shouldAutoRecord)
      const list = result.candidates ?? []
      setCandidates(list)
      await applyConfigUpdate(result.config)
      const validCount = list.filter((c) => c.valid).length
      if (validCount === 0) {
        toast.info('未在常见路径发现可用的 agy CLI，可手动填写或浏览选择')
      } else if (shouldAutoRecord && result.config.saved_path) {
        toast.success(`已发现并记录 agy CLI（v${result.config.version ?? '未知'}）`)
      } else {
        toast.success(`扫描完成：共发现 ${validCount} 个可用 agy CLI`)
      }
    } catch (e: unknown) {
      toast.error(`扫描失败：${extractErrorMessage(e)}`)
    } finally {
      setScanning(false)
    }
  }

  const savePath = async (rawPath: string) => {
    setSaving(true)
    try {
      const saved = await antiApi.saveAcpConfig(rawPath.trim())
      await applyConfigUpdate(saved)
      toast.success(
        saved.saved_path
          ? `已记录 agy CLI：v${saved.version ?? '未知'}`
          : '已清除固定记录，改为自动发现',
      )
    } catch (e: unknown) {
      toast.error(`保存失败：${extractErrorMessage(e)}`)
    } finally {
      setSaving(false)
    }
  }

  const saveAutoCompactOverride = async (rawValue: string) => {
    const trimmed = rawValue.trim()
    if (trimmed && !/^(?:\d+|\d+(?:\.\d+)?[kKmM])$/.test(trimmed)) {
      toast.error('仅支持绝对 token 数（例如 400K、512K、0.8M 或 700000），不支持百分比')
      return
    }
    setSavingCompact(true)
    try {
      const saved = await antiApi.saveAcpConfig({ auto_compact_override: trimmed })
      await applyConfigUpdate(saved)
      toast.success(
        saved.auto_compact_override
          ? `已保存自动压缩阈值：${saved.auto_compact_override}（已同步至进度环分母，新会话与空闲会话自动应用）`
          : '已恢复 Agy 官方默认自动压缩阈值',
      )
    } catch (e: unknown) {
      toast.error(`保存自动压缩阈值失败：${extractErrorMessage(e)}`)
    } finally {
      setSavingCompact(false)
    }
  }

  const pickExecutable = async () => {
    setPicking(true)
    try {
      const res = await selectExecutable()
      if (res.cancelled) return
      if (!res.ok || !res.path) {
        toast.error(`文件选择失败：${res.error || '未知错误'}`)
        return
      }
      dirtyRef.current = true
      setPathInput(res.path)
    } catch (e: unknown) {
      toast.error(`文件选择失败：${extractErrorMessage(e)}`)
    } finally {
      setPicking(false)
    }
  }

  const cfg = configQuery.data
  const badge = !cfg
    ? null
    : cfg.saved_path && !cfg.saved_exists
      ? { label: '路径失效', cls: 'border-status-danger-line bg-status-danger-soft text-status-danger' }
      : cfg.saved_path
        ? { label: '已记录', cls: 'border-status-success-line bg-status-success-soft text-status-success' }
        : cfg.resolved_path
          ? { label: '自动发现', cls: 'border-line/60 bg-bg-soft text-ink' }
          : { label: '未发现', cls: 'border-status-warning-line bg-status-warning-soft text-status-warning' }

  return (
    <div className="ga-paper-card p-4 space-y-3.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <div className="text-sm font-semibold text-ink">Agy ACP 可执行文件</div>
            {badge && (
              <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium border ${badge.cls}`}>
                {badge.label}
              </span>
            )}
          </div>
          <div className="text-xs text-ink-faint mt-0.5">
            自动扫描或手动指定官方 <code className="font-mono">agy</code> CLI，并把路径与版本记录到本机配置。
          </div>
        </div>
        <button
          type="button"
          onClick={() => { void scan() }}
          disabled={scanning || saving}
          className="ga-btn shrink-0"
        >
          <Search className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{scanning ? '扫描中…' : '扫描发现'}</span>
        </button>
      </div>

      <QueryLoadState query={configQuery} label="Agy ACP 配置" showDetail>
        {cfg && (
          <div className="space-y-3">
            <div className="rounded-xl border border-line/60 bg-bg-soft/45 px-3.5 py-2.5 grid grid-cols-1 md:grid-cols-3 gap-2.5 divide-y md:divide-y-0 md:divide-x divide-line/35">
              <div className="min-w-0">
                <div className="text-[11px] text-ink-faint">
                  当前生效路径{cfg.resolved_source ? ` (${sourceLabel(cfg.resolved_source)})` : ''}
                </div>
                <div className="mt-0.5 font-mono text-xs break-all">
                  {cfg.resolved_path
                    ? <span className="text-ink font-medium">{cfg.resolved_path}</span>
                    : <span className="text-status-warning">尚未发现可用 agy</span>}
                </div>
              </div>
              <div className="min-w-0 pt-2 md:pt-0 md:pl-3">
                <div className="text-[11px] text-ink-faint">CLI 版本与 ACP 能力</div>
                <div className="mt-0.5 text-xs text-ink">
                  <span className="font-mono">{cfg.version ? `v${cfg.version}` : '—'}</span>
                  {cfg.supports_steering === true && (
                    <span className="text-ink-faint"> · 支持实时插话</span>
                  )}
                  {cfg.supports_steering === false && (
                    <span className="text-ink-faint"> · 不支持实时插话</span>
                  )}
                </div>
              </div>
              <div className="min-w-0 pt-2 md:pt-0 md:pl-3">
                <div className="text-[11px] text-ink-faint">最近记录</div>
                <div className="mt-0.5 text-xs text-ink-faint">
                  {cfg.recorded?.checked_at
                    ? new Date(cfg.recorded.checked_at).toLocaleString()
                    : '尚未持久化记录'}
                </div>
              </div>
            </div>

            {cfg.saved_path && !cfg.saved_exists && (
              <div className="rounded-lg border border-status-danger-line bg-status-danger-soft px-3 py-2 text-xs text-status-danger">
                已记录的路径不存在（<span className="font-mono">{cfg.saved_path}</span>），请点击「扫描发现」或清除记录。
              </div>
            )}

            {cfg.env_override && (
              <div className="text-xs text-status-warning">
                检测到环境变量（GA_HUB_AGY_PATH / ANTICLI_AGY_PATH）正在优先覆盖本机记录。
              </div>
            )}

            <form
              className="flex flex-wrap items-center gap-2"
              onSubmit={(e) => {
                e.preventDefault()
                void savePath(pathInput)
              }}
            >
              <input
                type="text"
                value={pathInput}
                onChange={(e) => {
                  dirtyRef.current = true
                  setPathInput(e.target.value)
                }}
                placeholder={cfg.resolved_path ? `自动发现：${cfg.resolved_path}` : '留空自动发现，或填写 agy / agy.exe 路径'}
                aria-label="Agy 可执行文件路径"
                disabled={saving || scanning}
                className="ga-input min-w-[16rem] flex-1 font-mono text-xs"
              />
              {isTauriDesktop() && (
                <button
                  type="button"
                  onClick={() => { void pickExecutable() }}
                  disabled={picking || saving || scanning}
                  className="ga-btn shrink-0"
                >
                  <FolderOpen className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{picking ? '选择中…' : '浏览…'}</span>
                </button>
              )}
              <button
                type="submit"
                disabled={saving || scanning}
                className="ga-btn-primary shrink-0"
              >
                <Save className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{saving ? '保存中…' : '保存记录'}</span>
              </button>
              {cfg.saved_path && (
                <button
                  type="button"
                  disabled={saving || scanning}
                  onClick={() => { void savePath('') }}
                  className="ga-btn shrink-0"
                >
                  <span>清除记录</span>
                </button>
              )}
            </form>

            {candidates !== null && (
              <div className="space-y-2 pt-1">
                <div className="text-xs font-medium text-ink-muted">
                  本机扫描结果（{candidates.length} 项）
                </div>
                {candidates.length === 0 ? (
                  <div className="rounded-lg border border-line/50 bg-bg-soft/40 px-3 py-2 text-xs text-ink-faint">
                    未在 PATH 或默认安装目录找到 agy，请使用「浏览…」或手动输入路径后点击「保存记录」。
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    {candidates.map((item) => {
                      const isCurrentSaved = Boolean(cfg.saved_path && cfg.saved_path === item.path)
                      return (
                        <div
                          key={`${item.source}:${item.path}`}
                          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line/55 bg-bg-soft/35 px-3 py-2 text-xs"
                        >
                          <div className="min-w-0 flex-1 space-y-0.5">
                            <div className="font-mono text-ink break-all">{item.path}</div>
                            <div className="flex flex-wrap items-center gap-2 text-[11px] text-ink-faint">
                              <span>来源：{sourceLabel(item.source)}</span>
                              {item.valid ? (
                                <span className="text-status-success">
                                  可用 · v{item.version}
                                  {item.supports_steering ? ' · 支持实时插话' : ''}
                                </span>
                              ) : (
                                <span className="text-status-danger">
                                  不可用{item.error ? `（${item.error}）` : ''}
                                </span>
                              )}
                            </div>
                          </div>
                          <button
                            type="button"
                            disabled={!item.valid || isCurrentSaved || saving || scanning}
                            onClick={() => { void savePath(item.path) }}
                            className={isCurrentSaved ? 'ga-btn-xs opacity-60' : 'ga-btn-xs'}
                          >
                            {isCurrentSaved ? '当前已记录' : '使用并记录'}
                          </button>
                        </div>
                      )
                    })}
                  </div>
                )}
              </div>
            )}

            <div className="border-t border-line/60 pt-3.5 space-y-2.5" data-anti-auto-compact-section>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0">
                  <div className="flex items-center gap-2 flex-wrap">
                    <div className="text-sm font-semibold text-ink">上下文自动压缩阈值</div>
                    <span
                      className={`rounded-full px-2 py-0.5 text-[11px] font-medium border ${
                        cfg.auto_compact_env_override
                          ? 'border-status-warning-line bg-status-warning-soft text-status-warning'
                          : cfg.auto_compact_override
                            ? 'border-status-success-line bg-status-success-soft text-status-success'
                            : 'border-line/60 bg-bg-soft text-ink-muted'
                      }`}
                    >
                      {cfg.auto_compact_env_override
                        ? `环境变量覆盖 · ${cfg.effective_auto_compact_override}`
                        : cfg.auto_compact_override
                          ? `已配置 · ${cfg.auto_compact_override}`
                          : '官方默认'}
                    </span>
                  </div>
                  <div className="text-xs text-ink-faint mt-0.5">
                    设置启动 <code className="font-mono">agy acp</code> 时注入的{' '}
                    <code className="font-mono">AGY_CLI_AUTO_COMPACT_OVERRIDE</code>（需 agy v1.5.15+）。
                    仅支持绝对 token 数，如 <code className="font-mono">400K</code>、<code className="font-mono">512K</code>、{' '}
                    <code className="font-mono">0.8M</code> 或纯数字（如 <code className="font-mono">700000</code>）；该阈值同步对应聊天页上下文进度环的分母（不超过当前模型物理窗口）。
                  </div>
                </div>
              </div>

              {cfg.auto_compact_env_override && (
                <div className="rounded-lg border border-status-warning-line bg-status-warning-soft px-3 py-2 text-xs text-status-warning">
                  检测到进程环境变量 <code className="font-mono">AGY_CLI_AUTO_COMPACT_OVERRIDE={cfg.effective_auto_compact_override}</code> 正在优先覆盖此处配置。
                </div>
              )}

              <form
                className="flex flex-wrap items-center gap-2"
                onSubmit={(e) => {
                  e.preventDefault()
                  void saveAutoCompactOverride(compactInput)
                }}
              >
                <input
                  type="text"
                  value={compactInput}
                  onChange={(e) => {
                    compactDirtyRef.current = true
                    setCompactInput(e.target.value)
                  }}
                  placeholder="留空使用默认 512K（例如 400K、512K、0.8M 或 700000）"
                  aria-label="Agy 自动压缩阈值"
                  disabled={savingCompact}
                  className="ga-input min-w-[14rem] flex-1 font-mono text-xs"
                />
                <button
                  type="submit"
                  disabled={savingCompact}
                  className="ga-btn-primary shrink-0"
                >
                  <Save className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>{savingCompact ? '保存中…' : '保存阈值'}</span>
                </button>
                {cfg.auto_compact_override && (
                  <button
                    type="button"
                    disabled={savingCompact}
                    onClick={() => { void saveAutoCompactOverride('') }}
                    className="ga-btn shrink-0"
                  >
                    <span>恢复默认</span>
                  </button>
                )}
              </form>

              <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                <span className="text-ink-faint">常用预设：</span>
                {(['400K', '512K', '750K', '850K'] as const).map((preset) => {
                  const active = cfg.auto_compact_override === preset
                  return (
                    <button
                      key={preset}
                      type="button"
                      disabled={savingCompact || active}
                      onClick={() => { void saveAutoCompactOverride(preset) }}
                      className={`rounded-md border px-2 py-0.5 font-mono transition ${
                        active
                          ? 'border-accent/60 bg-accent/10 text-accent cursor-default'
                          : 'border-line/60 bg-bg-soft/50 text-ink-muted hover:border-line hover:text-ink'
                      }`}
                    >
                      {preset}
                    </button>
                  )
                })}
              </div>

              <div className="text-[11px] text-ink-faint">
                保存后会自动回收当前空闲的 Agy 进程，运行中或带有后台子代理的会话会在闲置后下次启动时生效。
              </div>
            </div>
          </div>
        )}
      </QueryLoadState>
    </div>
  )
}
