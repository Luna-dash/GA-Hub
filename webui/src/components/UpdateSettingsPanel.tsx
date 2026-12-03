import { useEffect, useState } from 'react'
import { updateApi, type UpdateRelease, type UpdateStatus } from '@/api/client'
import { Download, Power, RotateCw, Search, ShieldCheck, X } from './ActionIcons'

const activePhases = new Set(['checking', 'checksums', 'downloading', 'verifying', 'preparing'])
const activePlanStates = new Set(['switching', 'verifying'])
const phaseLabels: Record<string, string> = {
  checking: '正在查询正式版本',
  checksums: '正在获取校验信息',
  downloading: '正在下载安装包',
  verifying: '正在校验安装包',
  preparing: '正在解压并准备更新',
  succeeded: '下载完成，候选包已准备',
  failed: '下载未完成',
  interrupted: '下载已中断',
}
const stateLabels: Record<string, string> = {
  idle: '尚未准备更新',
  prepared: '候选包已就绪',
  switching: '正在重启切换',
  verifying: '正在验证新版本',
  succeeded: '更新成功',
  failed: '更新失败',
  cancelled: '已取消',
  rolled_back: '新版本验证失败，已自动回退',
}

type BusyAction = 'release' | 'download' | 'prepare' | 'apply' | 'cancel' | null

function readableError(error: unknown): { message: string; detail: string } {
  let detail = error instanceof Error ? error.message : String(error)
  try {
    const parsed = JSON.parse(detail)
    const value = parsed.detail ?? parsed
    if (typeof value === 'object' && value.message) return { message: value.message, detail: value.detail ?? detail }
    if (typeof value === 'string') detail = value
  } catch { /* Not all errors have a JSON body. */ }
  const lower = detail.toLowerCase()
  const message = lower.includes('lock busy') ? '另一个更新操作正在进行，请稍候，勿重复操作。'
    : /timeout|timed out|超时/.test(lower) ? '连接超时，请检查网络或代理后重试。'
    : /checksum|hash|badzip|metadata/.test(lower) ? '安装包校验未通过，未执行更新；请重新下载。'
    : /network|fetch|connection|proxy/.test(lower) ? '连接失败，请检查网络或系统代理后重试。'
    : '更新操作未完成，请重试；若仍失败，可展开技术详情排查。'
  return { message, detail }
}

function megabytes(bytes: number) {
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

function statusErrorMessage(error: unknown): string {
  return /404/.test(String(error))
    ? '当前运行版本尚未提供更新接口，请先安装支持自更新的版本。'
    : '暂时无法获取更新状态，正在自动重连；后台下载不会因切换页面而停止。'
}

export function UpdateSettingsPanel({ active = true }: { active?: boolean } = {}) {
  const [status, setStatus] = useState<UpdateStatus | null>(null)
  const [release, setRelease] = useState<UpdateRelease | null>(null)
  const [archive, setArchive] = useState('')
  const [sha256, setSha256] = useState('')
  const [trusted, setTrusted] = useState(false)
  const [busyAction, setBusyAction] = useState<BusyAction>(null)
  const [error, setError] = useState<{ message: string; detail: string } | null>(null)
  const [statusError, setStatusError] = useState('')

  const busy = busyAction !== null
  const shouldPoll = Boolean(
    active && (
      busy
      || (status?.download?.phase && activePhases.has(status.download.phase))
      || (status?.plan?.state && activePlanStates.has(status.plan.state))
    ),
  )

  useEffect(() => {
    if (!active) return
    let alive = true
    void updateApi.status().then(value => {
      if (alive) {
        setStatus(value)
        if (value.release) setRelease(value.release)
        setStatusError('')
      }
    }).catch(e => {
      if (alive) setStatusError(statusErrorMessage(e))
    })
    return () => { alive = false }
  }, [active])

  useEffect(() => {
    if (!active || !shouldPoll) return
    let alive = true
    const refresh = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      void updateApi.status().then(value => {
        if (alive) {
          setStatus(value)
          if (value.release) setRelease(value.release)
          setStatusError('')
        }
      }).catch(e => {
        if (alive) setStatusError(statusErrorMessage(e))
      })
    }
    let timer: number | null = null
    const stop = () => {
      if (timer !== null) {
        window.clearInterval(timer)
        timer = null
      }
    }
    const start = () => {
      if (timer !== null) return
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      timer = window.setInterval(refresh, 2000)
    }
    start()
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') {
        stop()
      } else {
        refresh()
        start()
      }
    }
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility)
    return () => {
      alive = false
      stop()
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [active, shouldPoll])

  async function online(download = false) {
    setBusyAction(download ? 'download' : 'release'); setError(null)
    try {
      if (download) {
        const task = await updateApi.download()
        setStatus(previous => previous ? { ...previous, download: task } : previous)
        setStatus(await updateApi.status())
      } else {
        setRelease(await updateApi.release())
      }
    } catch (e) {
      setError(readableError(e))
    } finally {
      setBusyAction(null)
    }
  }

  async function act(cancel = false) {
    setBusyAction(cancel ? 'cancel' : 'prepare'); setError(null)
    try {
      if (cancel) {
        await updateApi.cancel(status!.plan.id!)
      } else {
        await updateApi.prepare(archive.trim(), sha256.trim(), trusted)
        setArchive('')
        setSha256('')
        setTrusted(false)
      }
      setStatus(await updateApi.status())
    } catch (e) {
      setError(readableError(e))
    } finally {
      setBusyAction(null)
    }
  }

  async function applyNow() {
    if (!status?.plan?.id) return
    setBusyAction('apply'); setError(null)
    try {
      await updateApi.apply(status.plan.id)
      setStatus(await updateApi.status())
    } catch (e) {
      setError(readableError(e))
    } finally {
      setBusyAction(null)
    }
  }

  const plan = status?.plan
  const task = status?.download
  const downloading = !!task && activePhases.has(task.phase)
  const locked = busy || downloading || !!statusError
  const prepared = plan?.state === 'prepared'
  const localLocked = locked || prepared
  const onlinePrepared = prepared && plan?.version === release?.version
  const taskError = task?.error && ['failed', 'interrupted'].includes(task.phase) ? task.error : null
  const shownError = error ?? taskError
  const received = task?.received_bytes ?? 0
  const total = task?.total_bytes ?? 0
  const percent = total > 0 ? Math.min(100, Math.floor(received / total * 100)) : undefined
  const shaInvalid = Boolean(sha256.trim()) && !/^[a-fA-F0-9]{64}$/.test(sha256.trim())
  const showPlanBanner = Boolean(plan && plan.state !== 'idle')
  const showTaskCard = Boolean(task && (downloading || taskError || !prepared))

  return (
    <section className="ga-paper-card p-4 space-y-3" aria-label="桌面程序更新">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <h2 className="text-sm font-semibold text-ink">桌面程序更新</h2>
            <span className="text-[11px] text-ink-faint">
              {release ? `当前 v${release.current_version} · ` : ''}Luna-dash/GA-Hub
            </span>
          </div>
        </div>
        <button type="button" className="ga-btn-primary shrink-0" disabled={locked || !status} onClick={() => void online()}>
          <Search className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{busyAction === 'release' ? '检查中…' : '检查正式版本'}</span>
        </button>
      </div>

      {status && !status.supported && (
        <p className="rounded-lg border border-line/60 bg-bg-soft/60 px-3 py-2 text-xs text-ink-muted">
          当前运行平台不支持一键重启替换，可仅查看或下载校验安装包。
        </p>
      )}

      {showPlanBanner && plan && (
        plan.state === 'prepared' ? (
          <div className="rounded-xl border border-accent/55 bg-accent-soft/30 px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2.5">
            <div className="min-w-0 text-sm font-medium text-ink" role="status">
              {stateLabels.prepared}{plan.version && ` · ${plan.version}`}
            </div>
            <div className="flex flex-wrap items-center gap-2 shrink-0">
              <button type="button" className="ga-btn-primary" disabled={locked} onClick={() => void applyNow()}>
                <Power className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{busyAction === 'apply' ? '正在切换…' : '立即重启并更新'}</span>
              </button>
              <button type="button" className="ga-btn" disabled={locked} onClick={() => void act(true)}>
                <X className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{busyAction === 'cancel' ? '取消中…' : '取消候选更新'}</span>
              </button>
            </div>
          </div>
        ) : plan.state === 'failed' ? (
          <div className="rounded-xl border border-status-danger-line bg-status-danger-soft px-3.5 py-2.5 space-y-1.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-sm font-medium text-status-danger" role="status">
                {stateLabels.failed}{plan.version && ` · ${plan.version}`}
              </div>
              {plan.switch_started === false && plan.id && (
                <button type="button" className="ga-btn shrink-0" disabled={locked} onClick={() => void act(true)}>
                  <X className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>清除失败状态</span>
                </button>
              )}
            </div>
            {plan.error && <p className="text-xs text-status-danger break-all">{plan.error}</p>}
            {plan.switch_started !== false && (
              <p role="alert" className="text-xs text-status-danger">
                上次更新切换未正常结束；请确认无残留进程后，在终端运行更新助手恢复：
                <code className="ml-1 font-mono">ga-hub-update.exe --admin-data %USERPROFILE%\.genericagent-admin recover</code>
              </p>
            )}
          </div>
        ) : (
          <div
            role="status"
            className={`rounded-xl border px-3.5 py-2 text-xs font-medium ${
              activePlanStates.has(plan.state)
                ? 'border-status-info-line bg-status-info-soft text-status-info'
                : 'border-line/70 bg-bg-soft/65 text-ink'
            }`}
          >
            {plan.state === 'switching'
              ? '正在重启并切换至新版本，请勿重复启动应用…'
              : `${stateLabels[plan.state] ?? '正在处理'}${plan.version ? ` · ${plan.version}` : ''}`}
          </div>
        )
      )}

      {showTaskCard && task && (
        <div className="ga-paper-subcard space-y-2 p-3 text-sm text-ink" role="status" aria-live="polite">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
            <span className="font-medium text-ink">
              {phaseLabels[task.phase] ?? '正在处理更新'}{task.release && ` · v${task.release.version}`}
            </span>
            {task.phase === 'downloading' && (
              <span className="font-mono tabular-nums text-ink-muted">
                {megabytes(received)}{total > 0 && ` / ${megabytes(total)} · ${percent}%`}
              </span>
            )}
          </div>
          {task.phase === 'downloading' && (
            <progress className="ga-progress" aria-label="安装包下载进度" max={100} value={percent} />
          )}
          {downloading && task.updated_at && Date.now() / 1000 - task.updated_at > 15 && (
            <p className="text-xs text-ink-muted">暂未收到新进度，正在等待网络或校验响应，请勿重复下载。</p>
          )}
          {taskError && !release?.available && (
            <button type="button" className="ga-btn" disabled={locked} onClick={() => void online(true)}>
              <RotateCw className="h-3.5 w-3.5" aria-hidden="true" />
              <span>重新下载并校验</span>
            </button>
          )}
        </div>
      )}

      {release && (
        <div className="ga-paper-subcard space-y-2 p-3" role="status">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="font-medium text-ink">
                当前 {release.current_version} → 最新 {release.version}
              </span>
              <span
                className={`rounded-full px-2 py-0.5 text-[10px] font-medium border ${
                  release.available
                    ? 'border-accent/40 bg-accent-soft/65 text-accent'
                    : 'border-line/60 bg-bg-card text-ink-muted'
                }`}
              >
                {onlinePrepared ? '已就绪' : release.available ? '有可用更新' : '已是最新版本'}
              </span>
            </div>
            {release.available && !prepared && (
              <button
                type="button"
                className="ga-btn-primary shrink-0"
                disabled={locked}
                onClick={() => void online(true)}
              >
                <Download className="h-3.5 w-3.5" aria-hidden="true" />
                <span>
                  {busyAction === 'download'
                    ? '正在启动…'
                    : downloading
                      ? '正在后台下载并准备…'
                      : taskError
                        ? '重新下载并准备更新'
                        : '下载、校验并准备更新'}
                </span>
              </button>
            )}
          </div>
          {release.notes && (
            release.available ? (
              <pre className="max-h-40 overflow-auto rounded-lg border border-line/55 bg-bg-card px-3 py-2 whitespace-pre-wrap font-sans text-xs leading-5 text-ink-muted">
                {release.notes}
              </pre>
            ) : (
              <details className="text-xs text-ink-muted">
                <summary className="cursor-pointer hover:text-ink">查看当前版本说明</summary>
                <pre className="mt-1.5 max-h-36 overflow-auto rounded-lg border border-line/55 bg-bg-card px-3 py-2 whitespace-pre-wrap font-sans text-xs leading-5">
                  {release.notes}
                </pre>
              </details>
            )
          )}
        </div>
      )}

      {statusError && <p role="alert" className="text-xs text-status-danger">{statusError}</p>}
      {shownError && (
        <div role="alert" className="rounded-lg border border-status-danger-line bg-status-danger-soft px-3 py-2 text-xs text-status-danger">
          <p>{shownError.message}</p>
          <details className="mt-1 text-ink-muted">
            <summary className="cursor-pointer">技术详情</summary>
            <pre className="mt-1 whitespace-pre-wrap break-all">{shownError.detail}</pre>
          </details>
        </div>
      )}

      <details className="ga-paper-subcard px-3 py-2.5">
        <summary className="cursor-pointer text-xs font-medium text-ink-muted hover:text-ink">高级：导入本机可信发布包</summary>
        <div className="mt-2.5 space-y-2.5">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            <label className="block text-xs font-medium text-ink">
              本机 ZIP 完整路径
              <input
                className="ga-input mt-1 py-1.5 text-xs"
                value={archive}
                onChange={e => setArchive(e.target.value)}
                placeholder="D:\Downloads\GA-Hub-version-windows-x64.zip"
                disabled={localLocked}
                autoComplete="off"
              />
            </label>
            <label className="block text-xs font-medium text-ink">
              SHA-256（选填）
              <input
                className="ga-input mt-1 py-1.5 font-mono text-xs"
                value={sha256}
                onChange={e => setSha256(e.target.value)}
                placeholder="64 位校验和，可留空"
                spellCheck={false}
                disabled={localLocked}
                aria-invalid={shaInvalid || undefined}
                aria-describedby={shaInvalid ? 'update-sha256-error' : undefined}
                autoComplete="off"
              />
              {shaInvalid && (
                <p id="update-sha256-error" role="alert" className="ga-field-error">
                  SHA-256 需为 64 位十六进制字符，或留空跳过校验。
                </p>
              )}
            </label>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <label className="flex items-center gap-2 text-xs text-ink">
              <input type="checkbox" checked={trusted} onChange={e => setTrusted(e.target.checked)} disabled={localLocked} />
              <span>我已核实安装包来源可信</span>
            </label>
            <div className="flex flex-wrap items-center gap-2">
              {prepared && (
                <button type="button" className="ga-btn-sm" disabled={locked} onClick={() => void act(true)}>
                  <X className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>取消旧候选并更换本地包</span>
                </button>
              )}
              <button
                type="button"
                className="ga-btn-primary"
                disabled={localLocked || !status || !trusted || !archive.trim() || shaInvalid}
                onClick={() => void act()}
              >
                <ShieldCheck className="h-3.5 w-3.5" aria-hidden="true" />
                <span>{busyAction === 'prepare' ? '校验中…' : '校验并准备'}</span>
              </button>
            </div>
          </div>
        </div>
      </details>
    </section>
  )
}
