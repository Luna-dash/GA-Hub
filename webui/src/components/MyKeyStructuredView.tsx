import { useEffect, useMemo, useRef, useState } from 'react'
import { api } from '@/api/client'
import type { MyKeyData, MyKeySession, MyKeySessionTestResult, MyKeySessionType, MyKeyWriteResult } from '@/api/types'
import { ChannelLabel, SessionDialog, sessionMeta } from '@/components/MyKeySessionDialog'
import { dialog } from '@/stores/dialogStore'
import { useDirtyRouteGuard } from '@/stores/navigationGuardStore'
import { errorMessageFromError } from '@/utils/sessionUi'
import { ChevronDown, CopyIcon, Pencil, Play, Save, Trash2 } from '@/components/ActionIcons'

const CREATE_TYPES: MyKeySessionType[] = ['mixin', 'native_oai', 'native_claude']
const inp = 'ga-input'

export function StructuredView({ data, onWrite, onProxyDirtyChange }: {
  data: MyKeyData
  onWrite: (r: MyKeyWriteResult) => void
  onProxyDirtyChange?: (dirty: boolean) => void
}) {
  const [editor, setEditor] = useState<MyKeySession | null>(null)
  const [editorMode, setEditorMode] = useState<'create' | 'edit' | 'duplicate' | null>(null)
  const [sourceVar, setSourceVar] = useState<string | null>(null)
  const [openRows, setOpenRows] = useState<Set<number>>(new Set())

  const sessions = data.structured.sessions
  const mixins = data.structured.mixins
  const allEntries = useMemo(
    () => [...mixins, ...sessions].sort((a, b) =>
      sessionMeta(a.type).order - sessionMeta(b.type).order ||
      (a.lineno ?? Number.MAX_SAFE_INTEGER) - (b.lineno ?? Number.MAX_SAFE_INTEGER)),
    [mixins, sessions],
  )
  const globals_ = data.structured.globals

  const startCreate = (type: MyKeySessionType) => {
    setEditorMode('create')
    setSourceVar(null)
    setEditor({ var: defaultVarName(type, allEntries), type, fields: defaultFields(type) })
  }

  const startEdit = (s: MyKeySession) => {
    setEditorMode('edit')
    setSourceVar(s.var)
    setEditor({ ...s, fields: { ...s.fields } })
  }

  const startDuplicate = (s: MyKeySession) => {
    const existing = new Set(allEntries.map(entry => entry.var))
    const base = `${s.var}_copy`
    let candidate = base
    for (let suffix = 2; existing.has(candidate); suffix++) candidate = `${base}_${suffix}`
    setEditorMode('duplicate')
    setSourceVar(s.var)
    setEditor({
      var: candidate,
      type: s.type,
      fields: { ...s.fields, apikey: undefined },
    })
  }

  const [deletingVar, setDeletingVar] = useState<string | null>(null)
  const deleteBusyRef = useRef(false)

  const remove = async (s: MyKeySession) => {
    if (deleteBusyRef.current) return
    deleteBusyRef.current = true
    try {
      const ok = await dialog.confirm(
        `删除 ${s.var}？`,
        `确定从 mykey.py 删除该配置？删除前会自动保留备份。`,
        { tone: 'danger', confirmText: '删除' },
      )
      if (!ok) return
      setDeletingVar(s.var)
      try {
        const r = await api.mutateMyKey({ action: 'delete', var: s.var })
        onWrite(r)
      } catch (e: any) {
        dialog.alert('删除失败', errorMessageFromError(e))
      } finally {
        setDeletingVar(null)
      }
    } finally {
      deleteBusyRef.current = false
    }
  }

  return (
    <div className="flex flex-col gap-6 flex-1 min-h-0">
      <section>
        <div className="flex items-baseline justify-between mb-3">
          <h2 className="text-sm font-semibold text-ink">LLM 链路（{sessions.length}）</h2>
          <div className="mykey-channel-actions" aria-label="新增渠道">
            {CREATE_TYPES.map((type) => (
              <button key={type} type="button" onClick={() => startCreate(type)}
                data-channel-type={type} className={`mykey-channel-add mykey-channel--${sessionMeta(type).tone}`}
                title={type === 'mixin' ? '新增一条故障转移路由；可同时保留多条 mixin 配置' : `新增 ${sessionMeta(type).label} 渠道`}>
                <span aria-hidden="true">+</span><ChannelLabel type={type} />
              </button>
            ))}
          </div>
        </div>
        <div className="mykey-card-grid grid gap-3 md:grid-cols-2">
          {allEntries.map((entry, idx) => {
            const row = Math.floor(idx / 2)
            const expanded = openRows.has(row)
            return (
              <SessionCard key={entry.var} s={entry} expanded={expanded}
                deleting={deletingVar === entry.var}
                busy={deletingVar !== null}
                onToggle={() => {
                  setOpenRows((prev) => {
                    const next = new Set(prev)
                    if (next.has(row)) next.delete(row)
                    else next.add(row)
                    return next
                  })
                }}
                onEdit={() => startEdit(entry)}
                onDuplicate={() => startDuplicate(entry)}
                onDelete={() => { void remove(entry) }} />
            )
          })}
          {sessions.length === 0 && mixins.length === 0 && (
            <div className="md:col-span-2 text-ink-faint text-sm py-8 text-center border border-dashed border-line rounded-xl">
              尚未配置任何链路。点上方 <strong>+ Claude (native)</strong> 或 <strong>+ OpenAI (native)</strong> 添加第一条。
            </div>
          )}
        </div>
      </section>

      <GlobalsSection globals_={globals_} onWrite={onWrite} rawText={data.raw} onDirtyChange={onProxyDirtyChange} />

      {editor && editorMode && (
        <SessionDialog
          mode={editorMode}
          sourceVar={sourceVar}
          session={editor}
          allSessions={allEntries}
          onClose={() => { setEditor(null); setEditorMode(null); setSourceVar(null) }}
          onSaved={(r) => { onWrite(r); setEditor(null); setEditorMode(null); setSourceVar(null) }}
        />
      )}
    </div>
  )
}

function SessionCard({ s, expanded, deleting, busy, onToggle, onEdit, onDuplicate, onDelete }: {
  s: MyKeySession
  expanded: boolean
  deleting: boolean
  busy: boolean
  onToggle: () => void
  onEdit: () => void
  onDuplicate: () => void
  onDelete: () => void
}) {
  const meta = sessionMeta(s.type)
  const title = s.fields.name || s.var
  const canTest = s.type !== 'mixin'
  const [testing, setTesting] = useState(false)
  const testBusyRef = useRef(false)
  const [testResult, setTestResult] = useState<MyKeySessionTestResult | null>(null)
  const runTest = async () => {
    if (testBusyRef.current || busy) return
    testBusyRef.current = true
    setTesting(true)
    setTestResult(null)
    try {
      const r = await api.testMyKeySession(s.var)
      setTestResult(r)
    } catch (e: unknown) {
      setTestResult({ ok: false, error: errorMessageFromError(e) })
    } finally {
      testBusyRef.current = false
      setTesting(false)
    }
  }
  const cardTone = meta.tone
  const mixinTargets = s.fields.llm_nos || []
  const summary = s.type !== 'mixin'
    ? String(s.fields.model || '未设置模型')
    : (mixinTargets.join(' → ') || '未设置路由目标')

  return (
    <div data-channel-type={s.type} className={`mykey-card mykey-channel--${cardTone} mykey-card--${cardTone} ${expanded ? 'mykey-card--expanded' : ''}`}>
      <button type="button" onClick={onToggle} aria-expanded={expanded} aria-label={`${expanded ? '收起' : '展开'} ${title}`} className="mykey-card__toggle">
        <div className="flex items-center justify-between gap-3">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2.5 min-w-0">
              <span className="mykey-card__badge"><ChannelLabel type={s.type} /></span>
              <span className="min-w-0 truncate text-sm leading-5 font-semibold text-ink">{title}</span>
            </div>
            {!expanded && (
              <div className="mt-1.5 flex items-center gap-2 min-w-0">
                <div className="mykey-card__dot" aria-hidden="true" />
                <div className="min-w-0 truncate text-xs leading-5 text-ink-faint font-medium" title={String(summary)}>
                  {String(summary)}
                </div>
              </div>
            )}
          </div>
          <div className="flex items-center gap-2 shrink-0 pl-2">
            {expanded && s.lineno != null && (
              <span className="text-[11px] text-ink-faint font-mono">L{String(s.lineno)}</span>
            )}
            <span className="mykey-card__chevron" aria-hidden="true">
              <ChevronDown className="h-4 w-4" aria-hidden="true" />
            </span>
          </div>
        </div>
      </button>

      {expanded && (
        <div className="mykey-card__details">
          <div className={`grid gap-x-6 gap-y-3 ${s.type !== 'mixin' ? 'md:grid-cols-2' : ''}`}>
            {s.type !== 'mixin' ? (
              <dl className="space-y-1.5 text-xs">
                <KV k="model" v={s.fields.model} mono />
                <KV k="apibase" v={s.fields.apibase} mono />
                <KV k="apikey" v={s.fields.apikey} mono />
              </dl>
            ) : (
              <dl className="space-y-1.5 text-xs">
                <div className="flex items-start gap-2">
                  <dt className="text-ink-faint shrink-0 w-24">apis</dt>
                  <dd className="min-w-0 flex-1 font-mono text-ink break-all leading-5">
                    {Array.isArray(s.fields.llm_nos) && s.fields.llm_nos.length > 0 ? s.fields.llm_nos.join(' → ') : <span className="text-ink-faint">—</span>}
                  </dd>
                </div>
                <KV k="max_retries" v={String(s.fields.max_retries ?? '—')} />
                <KV k="base_delay" v={String(s.fields.base_delay ?? '—')} />
              </dl>
            )}
            {s.type !== 'mixin' ? (
              <dl className="space-y-1.5 text-xs">
                {s.fields.thinking_type && <KV k="thinking" v={s.fields.thinking_type} />}
                {s.fields.api_mode && <KV k="api_mode" v={s.fields.api_mode} />}
                {s.fields.reasoning_effort && <KV k="effort" v={s.fields.reasoning_effort} />}
                {s.fields.fake_cc_system_prompt && <KV k="fake_cc_sysprompt" v="✓" />}
              </dl>
            ) : null}
          </div>
          <div className="mt-3 flex gap-2 flex-wrap">
            <button type="button" onClick={onEdit} disabled={busy} className="ga-btn-sm-primary"><Pencil className="h-3 w-3" aria-hidden="true" /><span>编辑</span></button>
            <button type="button" onClick={onDuplicate} disabled={busy} className="ga-btn-sm"><CopyIcon size={12} /><span>复制</span></button>
            <button type="button" onClick={onDelete} disabled={busy} className="ga-btn-sm-danger"><Trash2 className="h-3 w-3" aria-hidden="true" /><span>{deleting ? '删除中…' : '删除'}</span></button>
            {canTest && (
              <button type="button" onClick={runTest} disabled={testing || busy} className="ga-btn-sm border-status-success-line/85 text-status-success hover:border-status-success/60 hover:bg-status-success-soft hover:text-status-success">
                <Play className="h-3 w-3" aria-hidden="true" />
                <span>{testing ? '测试中…' : '测 ping'}</span>
              </button>
            )}
          </div>
          {canTest && testResult && (
            <div className="mt-2 text-xs">
              {testResult.ok ? (
                <div className="space-y-0.5">
                  <div className="text-status-success">
                    ✓ {testResult.latency_ms ?? '?'} ms
                    {testResult.model && <span className="text-ink-faint ml-2 font-mono">{testResult.model}</span>}
                  </div>
                  {testResult.preview && (
                    <div className="text-ink-muted break-words font-mono leading-snug">→ {testResult.preview}</div>
                  )}
                </div>
              ) : (
                <div className="text-status-danger break-words font-mono leading-snug">✗ {testResult.error || '失败'}</div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

function KV({ k, v, mono }: { k: string; v: any; mono?: boolean }) {
  return (
    <div className="flex items-baseline gap-2">
      <dt className="text-ink-faint shrink-0 w-24">{k}</dt>
      <dd className={`text-ink truncate ${mono ? 'font-mono' : ''}`} title={String(v ?? '')}>
        {v == null || v === '' ? <span className="text-ink-faint">—</span> : String(v)}
      </dd>
    </div>
  )
}

function GlobalsSection({ globals_, onWrite, rawText, onDirtyChange }: {
  globals_: Record<string, any>
  onWrite: (r: MyKeyWriteResult) => void
  rawText: string
  onDirtyChange?: (dirty: boolean) => void
}) {
  // Just render as a read-only summary; encourage the raw tab for editing.
  // proxy is the most-common one — we surface it as an inline editor.
  const [proxy, setProxy] = useState<string>(typeof globals_.proxy === 'string' ? globals_.proxy : '')
  const [saving, setSaving] = useState(false)
  const incoming = typeof globals_.proxy === 'string' ? globals_.proxy : ''
  const [baseline, setBaseline] = useState(incoming)
  const dirty = proxy !== baseline
  const conflict = dirty && incoming !== baseline
  useEffect(() => {
    onDirtyChange?.(dirty)
    return () => onDirtyChange?.(false)
  }, [dirty, onDirtyChange])
  useDirtyRouteGuard('mykey-proxy', dirty, '全局 proxy 配置有未保存的修改，离开将丢失这些修改。')
  useEffect(() => {
    if (incoming === proxy) {
      setBaseline(incoming)
    } else if (!dirty) {
      setProxy(incoming)
      setBaseline(incoming)
    }
  }, [incoming, dirty, proxy])

  const saveProxy = async () => {
    setSaving(true)
    try {
      const r = await api.mutateMyKey({
        action: 'proxy', fields: { proxy }, expected_raw: rawText,
      })
      setProxy(proxy.trim())
      onWrite(r)
    } catch (e: any) {
      dialog.alert('保存失败', errorMessageFromError(e))
    } finally {
      setSaving(false)
    }
  }

  const otherGlobals = Object.entries(globals_).filter(([k]) => k !== 'proxy')

  return (
    <section className="mt-auto">
      <h2 className="text-sm font-semibold text-ink mb-3">全局配置</h2>
      <div className="rounded-xl border border-line bg-bg-card p-4 space-y-3">
        <div className="flex items-end gap-2">
          <div className="flex-1">
            <div className="text-xs text-ink-faint mb-1">proxy（所有未单独指定的 session 共用）</div>
            <input value={proxy} onChange={(e) => setProxy(e.target.value)}
              className={inp + ' font-mono'} placeholder="http://127.0.0.1:7890（留空禁用）" />
          </div>
          <button type="button" onClick={saveProxy} disabled={!dirty || saving || conflict}
            className="ga-btn-primary">
            <Save className="h-3.5 w-3.5" aria-hidden="true" />
            <span>{saving ? '保存中…' : '保存 proxy'}</span>
          </button>
        </div>
        {conflict && <p role="alert" className="text-sm text-status-warning flex items-center gap-2 flex-wrap">
          <span>proxy 已被外部更新；草稿已保留。</span>
          <button type="button" className="ga-btn-warning-sm" onClick={() => { setProxy(incoming); setBaseline(incoming) }}>使用最新值</button>
        </p>}
        {otherGlobals.length > 0 && (
          <details>
            <summary className="text-xs text-ink-muted cursor-pointer">其它全局变量（{otherGlobals.length}）— 在「原始」tab 编辑</summary>
            <dl className="pt-2 space-y-1 text-xs">
              {otherGlobals.map(([k, v]) => (
                <div key={k} className="flex items-baseline gap-2">
                  <dt className="text-ink-faint font-mono w-44 shrink-0">{k}</dt>
                  <dd className="text-ink font-mono truncate" title={JSON.stringify(v)}>
                    {summarizeGlobal(v)}
                  </dd>
                </div>
              ))}
            </dl>
          </details>
        )}
      </div>
    </section>
  )
}

function summarizeGlobal(v: any): string {
  if (v == null) return '—'
  if (typeof v === 'string') return v.length > 80 ? v.slice(0, 80) + '…' : v
  if (Array.isArray(v)) return `[${v.length} 项]`
  if (typeof v === 'object') return `{${Object.keys(v).length} 字段}`
  return String(v)
}

function defaultVarName(type: MyKeySessionType, existing: MyKeySession[]): string {
  const base =
    type === 'native_claude' ? 'native_claude_config' :
      type === 'native_oai' ? 'native_oai_config' :
        type === 'mixin' ? 'mixin_config' :
          type === 'claude' ? 'oai_claude_config' :
    /* oai */                  'oai_config'
  const taken = new Set(existing.map((s) => s.var))
  if (!taken.has(base)) return base
  for (let i = 2; i < 100; i++) {
    const name = `${base}_${i}`
    if (!taken.has(name)) return name
  }
  return base + '_new'
}

function defaultFields(type: MyKeySessionType): Record<string, any> {
  if (type === 'native_claude') return {
    name: 'claude',
    apikey: '',
    apibase: 'https://api.anthropic.com',
    model: 'claude-opus-4-7[1m]',
    thinking_type: 'adaptive',
  }
  if (type === 'native_oai') return {
    name: 'gpt',
    apikey: '',
    apibase: 'https://api.openai.com/v1',
    model: 'gpt-5.4',
    api_mode: 'chat_completions',
  }
  if (type === 'mixin') return {
    llm_nos: [],
    max_retries: 5,
    base_delay: 0.5,
  }
  if (type === 'claude') return { name: 'claude', apikey: '', apibase: '', model: '' }
  return { name: 'gpt', apikey: '', apibase: '', model: '' }
}
