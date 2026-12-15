// MyKey — visual editor for GenericAgent's mykey.py.
//
// Two tabs:
//   * 结构化  — typed form per detected session (Claude / OpenAI / Mixin) +
//              quick-add buttons that pre-fill official template defaults
//   * 原始    — raw editor with line numbers, atomic save with ast.parse
//              validation, and a backup drawer for one-click rollback.
//
// Structured saves use POST /api/mykey/mutation; raw saves use PUT /api/mykey/raw:
//   1. validates with ast.parse + compile
//   2. snapshots the previous file to ~/.genericagent-admin/mykey-backups/
//   3. atomically replaces mykey.py
//   4. calls agent.load_llm_sessions() to hot-reload — no process restart.
//
// apikey is always masked in the structured view; the raw tab is the
// authoritative plaintext source if the user wants to read or copy it.

import { useCallback, useRef, useState } from 'react'
import '@/styles/mykey.css'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '@/api/client'
import type { MyKeyWriteResult } from '@/api/types'
import { PageShell } from '@/components/PageShell'
import { QueryLoadState } from '@/components/QueryLoadState'
import { RawView } from '@/components/MyKeyRawView'
import { StructuredView } from '@/components/MyKeyStructuredView'
import { dialog } from '@/stores/dialogStore'
import { toast } from '@/stores/toastStore'
import { queryKeys } from '@/queries/queryKeys'
import { usePageState } from '@/utils/pageState'
import {
  formatMyKeySyncDiff,
  formatMyKeySyncOverview,
  MYKEY_SYNC_CONFIRM,
  myKeySyncFailure,
  myKeySyncSuccess,
  myKeyUploadPendingConfirmation,
} from '@/utils/mykeySyncUi'
import { extractErrorMessage } from '@/utils/errors'
import { errorMessageFromError } from '@/utils/sessionUi'
import { handleTabListKeyDown } from '@/utils/tabListA11y'
import { Download, FolderOpen, RefreshIcon, Upload } from '@/components/ActionIcons'

type Tab = 'structured' | 'raw'
const MYKEY_TABS: readonly Tab[] = ['structured', 'raw']

export default function MyKey() {
  const qc = useQueryClient()
  const [tab, setTab] = usePageState<Tab>('mykey.tab', 'structured')
  const [syncBusy, setSyncBusy] = useState<'upload' | 'fetch' | 'status' | null>(null)
  const [openingFile, setOpeningFile] = useState(false)
  const openFileBusyRef = useRef(false)
  const syncBusyRef = useRef(false)
  // 权限驱动显示：无高级上传口令时自动隐藏上传按钮，有口令时自动显示。
  const syncKeyQuery = useQuery({ queryKey: queryKeys.mykey.syncKey, queryFn: api.myKeySyncKey })
  const showUpload = Boolean(syncKeyQuery.data?.can_upload ?? syncKeyQuery.data?.write_key_configured)
  const { data, isLoading, isError, isFetching, error, refetch } = useQuery({ queryKey: queryKeys.mykey.data, queryFn: api.mykey })
  const rawDirtyRef = useRef(false)
  const proxyDirtyRef = useRef(false)
  const setRawDirty = useCallback((dirty: boolean) => { rawDirtyRef.current = dirty }, [])
  const setProxyDirty = useCallback((dirty: boolean) => { proxyDirtyRef.current = dirty }, [])

  const switchTab = async (next: Tab): Promise<boolean> => {
    if (next === tab) return true
    const dirtyMessage = tab === 'raw' && rawDirtyRef.current
      ? '原始视图有未保存的编辑，切换标签将丢失这些修改。'
      : tab === 'structured' && proxyDirtyRef.current
        ? '全局配置有未保存的修改，切换标签将丢失这些修改。'
        : null
    if (dirtyMessage) {
      const ok = await dialog.confirm('放弃未保存的修改？', dirtyMessage, {
        confirmText: '放弃修改',
        tone: 'danger',
      })
      if (!ok) return false
      rawDirtyRef.current = false
      proxyDirtyRef.current = false
    }
    setTab(next)
    return true
  }

  const autoSync = useQuery({
    queryKey: ['mykey', 'auto-sync'], queryFn: api.myKeyAutoSync, refetchInterval: 30_000, refetchIntervalInBackground: false,
  })
  const [autoSyncBusy, setAutoSyncBusy] = useState(false)
  const autoSyncBusyRef = useRef(false)
  const toggleAutoSync = async (enabled: boolean) => {
    if (autoSyncBusyRef.current) return
    autoSyncBusyRef.current = true
    setAutoSyncBusy(true)
    try {
      const status = await api.setMyKeyAutoSync(enabled)
      qc.setQueryData(['mykey', 'auto-sync'], status)
    } catch {
      toast.error('自动同步设置未保存，请稍后重试')
    } finally {
      autoSyncBusyRef.current = false
      setAutoSyncBusy(false)
    }
  }

  const onWriteResult = (r: MyKeyWriteResult) => {
    if (r.warnings && r.warnings.length) {
      dialog.alert('保存成功，但有警告', r.warnings.join('\n'))
    } else {
      toast.success('已保存到 mykey.py')
    }
    qc.invalidateQueries({ queryKey: queryKeys.mykey.data })
    qc.invalidateQueries({ queryKey: queryKeys.mykey.backups })
    qc.invalidateQueries({ queryKey: queryKeys.llms })
    qc.invalidateQueries({ queryKey: queryKeys.servicePanel })
  }

  const handleOpenFile = async () => {
    if (openFileBusyRef.current) return
    openFileBusyRef.current = true
    setOpeningFile(true)
    try {
      const result = await api.openMyKeyFile()
      toast.success(`已打开 ${result.path}`)
    } catch (e: any) {
      toast.error('打开文件失败：' + errorMessageFromError(e))
    } finally {
      openFileBusyRef.current = false
      setOpeningFile(false)
    }
  }

  const handleInspectSyncStatus = async () => {
    if (syncBusyRef.current) return
    syncBusyRef.current = true
    setSyncBusy('status')
    try {
      const status = await api.myKeySyncStatus()
      qc.setQueryData(queryKeys.mykey.syncStatus, status)
      const overview = formatMyKeySyncOverview(status)
      const diffText = status.in_sync
        ? '本机模型配置与云端完全一致。'
        : status.remote_exists
          ? formatMyKeySyncDiff(status.fetch_diff)
          : '云端目前尚无配置记录（404），可由主设备上传首份配置。'
      void dialog.alert('云端同步状态', overview, { detail: diffText })
    } catch (e: any) {
      const feedback = myKeySyncFailure('fetch', e)
      void dialog.alert(feedback.title, feedback.message, { detail: feedback.detail })
    } finally {
      setSyncBusy(null)
      syncBusyRef.current = false
    }
  }

  const handleUploadSync = async () => {
    if (syncBusyRef.current) return
    syncBusyRef.current = true
    try {
      let expectedEtag: string | null = null
      let confirmMsg: string = MYKEY_SYNC_CONFIRM.upload.message
      setSyncBusy('upload')
      try {
        const status = await api.myKeySyncStatus()
        qc.setQueryData(queryKeys.mykey.syncStatus, status)
        expectedEtag = status.remote_meta?.etag ?? null
        if (status.in_sync) {
          setSyncBusy(null)
          toast.success('云端已是最新配置，无需重复上传。')
          return
        }
        const diffSummary = formatMyKeySyncDiff(status.upload_diff)
        confirmMsg = `${MYKEY_SYNC_CONFIRM.upload.message}\n\n${formatMyKeySyncOverview(status)}${diffSummary ? `\n\n变更预览（本机 → 云端）：\n${diffSummary}` : ''}`
      } catch (e: any) {
        setSyncBusy(null)
        const feedback = myKeySyncFailure('upload', e)
        void dialog.alert(feedback.title, feedback.message, { detail: feedback.detail })
        return
      }
      setSyncBusy(null)
      const ok = await dialog.confirm(
        MYKEY_SYNC_CONFIRM.upload.title,
        confirmMsg,
        { confirmText: MYKEY_SYNC_CONFIRM.upload.confirmText },
      )
      if (!ok) return
      setSyncBusy('upload')
      try {
        const r = await api.uploadMyKeySync({ expected_etag: expectedEtag })
        if (myKeyUploadPendingConfirmation(r.stdout)) {
          void dialog.alert(
            '配置已提交，回读暂未确认',
            '云端已接收这次上传，但同步服务还没有回读到新版本。这不代表写入失败，请勿立即重复上传；稍后可点「对比云端」核对。',
            { detail: r.stdout },
          )
        } else {
          toast.success(myKeySyncSuccess('upload', r.stdout))
        }
        qc.invalidateQueries({ queryKey: queryKeys.mykey.syncStatus })
      } catch (e: any) {
        const feedback = myKeySyncFailure('upload', e)
        void dialog.alert(feedback.title, feedback.message, { detail: feedback.detail })
      } finally {
        setSyncBusy(null)
      }
    } finally {
      syncBusyRef.current = false
    }
  }

  const handleFetchSync = async () => {
    if (syncBusyRef.current) return
    syncBusyRef.current = true
    try {
      let confirmMsg: string = MYKEY_SYNC_CONFIRM.fetch.message
      setSyncBusy('fetch')
      try {
        const status = await api.myKeySyncStatus()
        qc.setQueryData(queryKeys.mykey.syncStatus, status)
        if (!status.remote_exists) {
          setSyncBusy(null)
          void dialog.alert('云端暂无配置', '云端目前还没有可下载的 mykey 配置（404）。请先在主设备上传一次配置。')
          return
        }
        if (status.in_sync) {
          setSyncBusy(null)
          toast.success('本机配置已与云端一致，无需下载。')
          return
        }
        const diffSummary = formatMyKeySyncDiff(status.fetch_diff)
        confirmMsg = `${MYKEY_SYNC_CONFIRM.fetch.message}\n\n${formatMyKeySyncOverview(status)}${diffSummary ? `\n\n变更预览（云端 → 本机）：\n${diffSummary}` : ''}`
      } catch (e: any) {
        setSyncBusy(null)
        const feedback = myKeySyncFailure('fetch', e)
        void dialog.alert(feedback.title, feedback.message, { detail: feedback.detail })
        return
      }
      setSyncBusy(null)
      const ok = await dialog.confirm(
        MYKEY_SYNC_CONFIRM.fetch.title,
        confirmMsg,
        { tone: 'danger', confirmText: MYKEY_SYNC_CONFIRM.fetch.confirmText },
      )
      if (!ok) return
      setSyncBusy('fetch')
      try {
        const r = await api.fetchMyKeySync()
        if (r.warnings && r.warnings.length) {
          void dialog.alert('配置已下载，部分模型需要检查',
            '云端配置已同步到本机，但部分模型未能正常加载。请检查相关配置后再使用。',
            { detail: r.warnings.join('\n') })
        } else {
          toast.success(myKeySyncSuccess('fetch', r.stdout))
        }
        if (r.changed !== false) {
          qc.invalidateQueries({ queryKey: queryKeys.mykey.data })
          qc.invalidateQueries({ queryKey: queryKeys.llms })
          qc.invalidateQueries({ queryKey: queryKeys.servicePanel })
          qc.invalidateQueries({ queryKey: queryKeys.mykey.syncStatus })
        }
      } catch (e: any) {
        const feedback = myKeySyncFailure('fetch', e)
        void dialog.alert(feedback.title, feedback.message, { detail: feedback.detail })
      } finally {
        setSyncBusy(null)
      }
    } finally {
      syncBusyRef.current = false
    }
  }

  return (
    <PageShell
      wrapHeader
      title="LLM管理"
      actions={
        <div className="flex flex-wrap items-center justify-end gap-2 text-sm">
          <div className="ga-segmented text-xs" role="tablist" aria-label="编辑模式">
            {MYKEY_TABS.map((t) => (
              <button
                key={t}
                type="button"
                role="tab"
                aria-selected={tab === t}
                tabIndex={tab === t ? 0 : -1}
                onClick={() => { void switchTab(t) }}
                onKeyDown={(event) => handleTabListKeyDown({
                  event,
                  items: MYKEY_TABS,
                  current: tab,
                  onSelect: async (next, focusTarget) => {
                    if (await switchTab(next)) focusTarget()
                  },
                })}
                className={`ga-segmented-btn ${tab === t ? 'ga-segmented-btn-active' : ''}`}
              >
                {t === 'structured' ? '结构化' : '原始'}
              </button>
            ))}
          </div>
          <button type="button" onClick={() => refetch()} className="ga-btn"><RefreshIcon size={14} /><span>刷新</span></button>
          <button type="button" onClick={handleInspectSyncStatus} disabled={syncBusy !== null} className="ga-btn">
            <span>{syncBusy === 'status' ? '检查中…' : '对比云端'}</span>
          </button>
          {showUpload && (
            <button type="button" onClick={handleUploadSync} disabled={syncBusy !== null} className="ga-btn"><Upload className="h-3.5 w-3.5" aria-hidden="true" /><span>{syncBusy === 'upload' ? '上传中…' : '上传mykey'}</span></button>
          )}
          <button type="button" onClick={handleFetchSync} disabled={syncBusy !== null} className="ga-btn"><Download className="h-3.5 w-3.5" aria-hidden="true" /><span>{syncBusy === 'fetch' ? '下载中…' : '下载mykey'}</span></button>
          <button type="button" onClick={handleOpenFile} disabled={openingFile} className="ga-btn"><FolderOpen className="h-3.5 w-3.5" aria-hidden="true" /><span>{openingFile ? '打开中…' : '打开文件'}</span></button>
        </div>
      }
    >
      <div className="ga-page-board min-h-full flex flex-col">
        <section aria-label="云端自动同步" className="ga-paper-card p-4 text-sm">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <h2 className="text-sm font-semibold text-ink">云端自动同步</h2>
            <label className="inline-flex items-center gap-2 rounded-lg bg-bg-soft/75 px-3 py-1.5 text-xs font-medium text-ink ring-1 ring-line/45 cursor-pointer">
              <input type="checkbox" aria-label="启用每日自动同步" checked={autoSync.data?.enabled ?? false}
                disabled={!autoSync.data || autoSyncBusy} onChange={(e) => void toggleAutoSync(e.target.checked)} />
              <span>每日同步</span>
            </label>
          </div>
          {autoSync.isError ? (
            <div role="alert" className="mt-2 flex flex-wrap items-center gap-2 text-xs text-status-danger">
              <span>自动同步状态暂不可用：{extractErrorMessage(autoSync.error, '请重试')}</span>
              <button
                type="button"
                className="ga-btn-xs"
                disabled={autoSync.isFetching}
                onClick={() => { void autoSync.refetch() }}
              >
                {autoSync.isFetching ? '重试中…' : '重试'}
              </button>
            </div>
          ) : (
            <p role="status" className="mt-2 text-xs text-ink-faint">
              {autoSync.data
                ? `${autoSync.data.running ? '正在检查云端…' : (autoSync.data.message || (autoSync.data.enabled ? '每日自动同步已开启' : '每日自动同步未开启'))}${autoSync.data.last_checked ? ` · 最近检查 ${new Date(autoSync.data.last_checked).toLocaleString()}` : ''}`
                : '读取同步状态…'}
            </p>
          )}
        </section>
        {data && isError && (
          <div role="alert" className="flex items-center justify-between gap-3 rounded-xl border border-status-danger-line bg-status-danger-soft px-4 py-3 text-sm text-status-danger">
            <span>读取 mykey.py 失败：{extractErrorMessage(error)}</span>
            <button type="button" onClick={() => void refetch()} disabled={isFetching} className="ga-btn shrink-0">
              <RefreshIcon size={14} /><span>{isFetching ? '重试中…' : '重试'}</span>
            </button>
          </div>
        )}
        <QueryLoadState
          query={{ isLoading, isError: isError && !data, isFetching, error, refetch }}
          label="mykey.py"
          errorTitle="读取 mykey.py 失败"
          showDetail
        >
          {data && !data.exists && (
            <div className="rounded-xl border border-status-warning-line bg-status-warning-soft p-4 text-sm text-status-warning">
              <div className="font-semibold mb-1">mykey.py 不存在</div>
              <div className="text-status-warning-strong">
                路径 <span className="font-mono">{data.path}</span> 上还没有这个文件。
                切到「原始」tab 创建一份，或点下方右侧的 <strong>+ OpenAI (native)</strong> / <strong>+ Claude (native)</strong> 添加第一条链路。
              </div>
            </div>
          )}
          {data && tab === 'structured' && <StructuredView data={data} onWrite={onWriteResult} onProxyDirtyChange={setProxyDirty} />}
          {data && tab === 'raw' && <RawView data={data} onWrite={onWriteResult} onDirtyChange={setRawDirty} />}
        </QueryLoadState>
      </div>
    </PageShell>
  )
}
