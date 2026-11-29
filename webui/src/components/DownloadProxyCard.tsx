import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { updateApi } from '@/api/client'
import { Save } from '@/components/ActionIcons'
import { QueryLoadState } from '@/components/QueryLoadState'
import { queryKeys } from '@/queries/queryKeys'
import { toast } from '@/stores/toastStore'
import { extractErrorMessage } from '@/utils/errors'

/** Shared settings card for configuring dedicated proxy for GitHub app updates. */
export function DownloadProxyCard() {
  const qc = useQueryClient()
  const proxyQuery = useQuery({
    queryKey: queryKeys.updates.downloadProxy,
    queryFn: updateApi.proxy,
  })
  const [proxyInput, setProxyInput] = useState('')
  const [saving, setSaving] = useState(false)
  const dirtyRef = useRef(false)
  const lastSyncedRef = useRef<string | null>(null)

  useEffect(() => {
    if (!proxyQuery.data) return
    const nextProxy = proxyQuery.data.proxy || ''
    if (lastSyncedRef.current === null || (!dirtyRef.current && lastSyncedRef.current !== nextProxy)) {
      setProxyInput(nextProxy)
    }
    lastSyncedRef.current = nextProxy
  }, [proxyQuery.data])

  const saveProxy = async (nextValue: string) => {
    setSaving(true)
    try {
      const saved = await updateApi.saveProxy(nextValue.trim())
      dirtyRef.current = false
      lastSyncedRef.current = saved.proxy
      setProxyInput(saved.proxy)
      qc.setQueryData(queryKeys.updates.downloadProxy, saved)
      toast.success(saved.proxy ? '下载专属代理已保存' : '已清除下载专属代理')
    } catch (e: unknown) {
      toast.error(`保存代理失败：${extractErrorMessage(e)}`)
    } finally {
      setSaving(false)
    }
  }

  const configured = Boolean(proxyQuery.data?.effective_proxy)

  return (
    <div className="ga-paper-card p-4 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <div className="text-sm font-semibold text-ink">下载专属代理</div>
            {proxyQuery.data && (
              <span className={`rounded-full px-2 py-0.5 text-[11px] font-medium border ${configured ? 'border-line/60 bg-bg-soft text-ink' : 'border-line/50 bg-bg-soft text-ink-faint'}`}>
                {configured ? '已启用专属代理' : '跟随系统或环境'}
              </span>
            )}
          </div>
          <div className="text-xs text-ink-faint mt-1">
            仅用于 GitHub 程序更新下载（MyKey 同步走自有服务直连，不使用此代理）。已保存的认证信息不会显示；更换认证代理时，请重新输入完整地址。
          </div>
        </div>
      </div>

      <QueryLoadState query={proxyQuery} label="下载代理配置" showDetail>
        <form
          className="flex flex-wrap items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            if (proxyInput.trim() !== (proxyQuery.data?.proxy ?? '')) void saveProxy(proxyInput)
          }}
        >
          <input
            type="text"
            value={proxyInput}
            onChange={(e) => {
              dirtyRef.current = true
              setProxyInput(e.target.value)
            }}
            placeholder="http://127.0.0.1:7890"
            aria-label="下载专属代理"
            disabled={saving}
            className="ga-input min-w-[16rem] flex-1 font-mono text-sm"
          />
          <button
            type="submit"
            disabled={saving || proxyInput.trim() === (proxyQuery.data?.proxy ?? '')}
            className="ga-btn-primary shrink-0"
          >
            <Save className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{saving ? '保存中…' : '保存'}</span>
          </button>
          {proxyQuery.data?.proxy && (
            <button
              type="button"
              disabled={saving}
              onClick={() => {
                dirtyRef.current = true
                setProxyInput('')
                void saveProxy('')
              }}
              className="ga-btn shrink-0"
            >
              <span>清空</span>
            </button>
          )}
        </form>
        {proxyQuery.data?.env_override && (
          <div className="text-xs text-status-warning">
            当前检测到环境变量 GA_HUB_DOWNLOAD_PROXY 覆盖（生效代理：<span className="font-mono">{proxyQuery.data.effective_proxy}</span>）。
          </div>
        )}
      </QueryLoadState>
    </div>
  )
}
