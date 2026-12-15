import { useEffect, useRef, useState } from 'react'
import { api } from '@/api/client'
import type { MyKeySession, MyKeySessionType, MyKeyWriteResult } from '@/api/types'
import { ModalOverlay } from '@/components/ModalOverlay'
import { SessionChannelIcon } from '@/components/SessionChannelIcon'
import { useDirtyClose } from '@/hooks/useDirtyClose'
import { myKeyParseErrorFromError } from '@/utils/sessionUi'
import { ArrowDown, ArrowUp, CloseIconButton, Eye, EyeOff, Save } from '@/components/ActionIcons'

export const SESSION_META = {
  mixin: { label: 'Mixin 路由', tone: 'mixin', order: 0 },
  native_oai: { label: 'OpenAI (native)', tone: 'openai', order: 1 },
  oai: { label: 'OpenAI (text)', tone: 'openai', order: 1 },
  native_claude: { label: 'Claude (native)', tone: 'claude', order: 2 },
  claude: { label: 'Claude (text)', tone: 'claude', order: 2 },
} as const

export function sessionMeta(type: MyKeySessionType) {
  return SESSION_META[type]
}

export function ChannelLabel({ type }: { type: MyKeySessionType }) {
  const meta = sessionMeta(type)
  return <>
    <SessionChannelIcon type={meta.tone} className="mykey-channel-icon" />
    <span>{meta.label}</span>
  </>
}

const inp = 'ga-input'

export function SessionDialog({ mode, sourceVar, session, allSessions, onClose, onSaved }: {
  mode: 'create' | 'edit' | 'duplicate'
  sourceVar: string | null
  session: MyKeySession
  allSessions: MyKeySession[]
  onClose: () => void
  onSaved: (r: MyKeyWriteResult) => void
}) {
  const [s, setS] = useState<MyKeySession>(session)
  const [budgetDraft, setBudgetDraft] = useState<string>(() => String(session.fields.thinking_budget_tokens ?? 32768))
  const [varError, setVarError] = useState('')
  const [budgetError, setBudgetError] = useState('')
  const varRef = useRef<HTMLInputElement>(null)
  const budgetRef = useRef<HTMLInputElement>(null)
  const [showKey, setShowKey] = useState(false)
  const [saving, setSaving] = useState(false)
  const saveBusyRef = useRef(false)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    setS(session)
    setBudgetDraft(String(session.fields.thinking_budget_tokens ?? 32768))
    setVarError('')
    setBudgetError('')
    setErr(null)
  }, [session])

  const isDirty = s.var !== session.var || !fieldsEqual(s.fields, session.fields)
  const { requestClose } = useDirtyClose({ dirty: isDirty, busy: saving, onClose })

  const setField = (k: string, v: any) => setS({ ...s, fields: { ...s.fields, [k]: v } })

  const save = async () => {
    if (saveBusyRef.current) return
    let firstInvalid: HTMLElement | null = null
    let nextVarError = ''
    let nextBudgetError = ''
    if (!s.var.trim()) {
      nextVarError = '请填写变量名。'
      firstInvalid ??= varRef.current
    }
    let validatedBudget: number | undefined
    if (s.fields.thinking_type === 'enabled') {
      const trimmedBudget = budgetDraft.trim()
      const parsedBudget = /^\d+$/.test(trimmedBudget) ? Number(trimmedBudget) : Number.NaN
      if (!Number.isInteger(parsedBudget) || parsedBudget < 1024) {
        nextBudgetError = 'thinking_budget_tokens 需为不小于 1024 的整数。'
        firstInvalid ??= budgetRef.current
      } else {
        validatedBudget = parsedBudget
      }
    }
    if (nextVarError || nextBudgetError) {
      setVarError(nextVarError)
      setBudgetError(nextBudgetError)
      firstInvalid?.focus()
      return
    }
    setVarError('')
    setBudgetError('')
    saveBusyRef.current = true
    setErr(null); setSaving(true)
    try {
      // Normalize empty strings to undefined for non-required fields.
      const fields = stripUiOnly(s.fields)
      if (s.fields.thinking_type === 'enabled' && validatedBudget !== undefined) {
        fields.thinking_budget_tokens = validatedBudget
      }
      const trimmedVar = s.var.trim()
      const action = mode === 'duplicate'
        ? 'duplicate'
        : mode === 'edit' && sourceVar && sourceVar !== trimmedVar
          ? 'rename'
          : mode === 'create' ? 'create' : 'update'
      const r = await api.mutateMyKey({
        action,
        var: action === 'duplicate' ? sourceVar ?? undefined : action === 'rename' ? sourceVar ?? undefined : trimmedVar,
        new_var: action === 'duplicate' || action === 'rename' ? trimmedVar : undefined,
        type: s.type,
        fields,
      })
      onSaved(r)
    } catch (e: unknown) {
      setErr(myKeyParseErrorFromError(e))
    } finally {
      saveBusyRef.current = false
      setSaving(false)
    }
  }

  return (
    <ModalOverlay onClose={requestClose} closeOnBackdrop={false} panelClassName="p-6 w-[40rem] max-w-[92vw] max-h-[88vh] overflow-y-auto">
      <div className="flex items-baseline justify-between mb-4">
        <h3 className="text-base font-semibold">
          {mode === 'create' ? '新增链路' : mode === 'duplicate' ? '复制链路' : '编辑链路'}
          <span className="ml-2 text-xs text-ink-faint">{sessionMeta(s.type).label}</span>
        </h3>
        <CloseIconButton
          label="关闭弹窗"
          variant="ghost"
          iconSize={16}
          disabled={saving}
          onClick={requestClose}
          className="text-ink-muted hover:text-ink disabled:opacity-40"
        />
      </div>

      <Field label="变量名（mykey.py 里的 Python 变量）" hint="必须包含 api/config/cookie 之一及所选渠道关键字（oai、claude、mixin；原生渠道另需 native）。">
        <input
          ref={varRef}
          value={s.var}
          onChange={(e) => {
            setS({ ...s, var: e.target.value })
            if (varError) setVarError('')
          }}
          aria-invalid={Boolean(varError) || undefined}
          aria-describedby={varError ? 'mykey-var-error' : undefined}
          className={inp + ' font-mono'}
          placeholder="native_claude_xxx_config"
        />
        {varError && <p id="mykey-var-error" role="alert" className="ga-field-error">{varError}</p>}
      </Field>

      {s.type !== 'mixin' && (
        <>
          <Field label="name（链路展示名 & mixin 引用名）">
            <input value={s.fields.name ?? ''} onChange={(e) => setField('name', e.target.value)}
              className={inp} placeholder="如 claude / glm / gpt" />
          </Field>
          <Field label="apikey" hint={mode === 'create' ? undefined : '留空保留源配置的密钥'}>
            <div className="flex gap-2 items-stretch">
              <input
                value={s.fields.apikey ?? ''}
                onChange={(e) => setField('apikey', e.target.value)}
                type={showKey ? 'text' : 'password'}
                className={inp + ' font-mono flex-1'}
                placeholder={mode === 'edit' ? `当前: ${s.fields.apikey || '—'}` : 'sk-...'}
                autoComplete="off"
              />
              <button onClick={() => setShowKey(!showKey)} type="button" className="ga-btn shrink-0">
                {showKey ? (
                  <>
                    <EyeOff className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>隐藏</span>
                  </>
                ) : (
                  <>
                    <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>显示</span>
                  </>
                )}
              </button>
            </div>
          </Field>
          <Field label="apibase">
            <input value={s.fields.apibase ?? ''} onChange={(e) => setField('apibase', e.target.value)}
              className={inp + ' font-mono'} placeholder="https://api.anthropic.com" />
          </Field>
          <Field label="model">
            <input value={s.fields.model ?? ''} onChange={(e) => setField('model', e.target.value)}
              className={inp + ' font-mono'} placeholder="claude-opus-4-7[1m]" />
          </Field>
        </>
      )}

      {/* type-specific */}
      {(s.type === 'native_claude' || s.type === 'claude') && (
        <>
          <Field label="thinking_type">
            <select
              value={s.fields.thinking_type ?? ''}
              onChange={(e) => {
                const nextType = e.target.value || undefined
                if (nextType === 'enabled') {
                  const trimmed = budgetDraft.trim()
                  if (!trimmed) {
                    const seededBudget = s.fields.thinking_budget_tokens ?? 32768
                    setBudgetDraft(String(seededBudget))
                  }
                  setField('thinking_type', nextType)
                } else {
                  setField('thinking_type', nextType)
                  if (budgetError) {
                    setBudgetError('')
                  }
                }
              }}
              className={`${inp} ga-select`}
            >
              <option value="">（不设置）</option>
              <option value="adaptive">adaptive（推荐）</option>
              <option value="enabled">enabled（需配 thinking_budget_tokens）</option>
              <option value="disabled">disabled</option>
            </select>
          </Field>
          {s.fields.thinking_type === 'enabled' && (
            <Field label="thinking_budget_tokens">
              <input
                ref={budgetRef}
                type="number"
                min={1024}
                aria-label="thinking_budget_tokens"
                value={budgetDraft}
                aria-invalid={Boolean(budgetError) || undefined}
                aria-describedby={budgetError ? 'mykey-budget-error' : undefined}
                onChange={(e) => {
                  const raw = e.target.value
                  setBudgetDraft(raw)
                  if (budgetError) setBudgetError('')
                  const trimmed = raw.trim()
                  if (trimmed === '') {
                    setField('thinking_budget_tokens', undefined)
                    return
                  }
                  if (/^\d+$/.test(trimmed)) {
                    setField('thinking_budget_tokens', Number(trimmed))
                  }
                }}
                className={inp}
              />
              {budgetError && <p id="mykey-budget-error" role="alert" className="ga-field-error">{budgetError}</p>}
            </Field>
          )}
          <Field label="fake_cc_system_prompt">
            <label className="inline-flex items-center gap-2 text-sm">
              <input type="checkbox" checked={!!s.fields.fake_cc_system_prompt}
                onChange={(e) => setField('fake_cc_system_prompt', e.target.checked || undefined)} />
              <span className="text-ink">CC switch / 反代渠道必须勾选</span>
            </label>
          </Field>
        </>
      )}

      {(s.type === 'native_oai' || s.type === 'oai') && (
        <>
          <Field label="api_mode">
            <select value={s.fields.api_mode ?? 'chat_completions'} onChange={(e) => setField('api_mode', e.target.value)} className={`${inp} ga-select`}>
              <option value="chat_completions">chat_completions（默认）</option>
              <option value="responses">responses（OpenAI Responses API）</option>
            </select>
          </Field>
          <Field label="reasoning_effort">
            <select value={s.fields.reasoning_effort ?? ''} onChange={(e) => setField('reasoning_effort', e.target.value || undefined)} className={`${inp} ga-select`}>
              <option value="">（不设置）</option>
              {['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'].map((v) => <option key={v} value={v}>{v}</option>)}
            </select>
          </Field>
        </>
      )}

      {s.type === 'mixin' && <MixinFields s={s} setS={setS} allSessions={allSessions} />}

      <details className="mt-3">
        <summary className="text-xs text-ink-muted cursor-pointer">高级（max_retries / read_timeout / temperature / max_tokens / context_win / proxy）</summary>
        <div className="pt-2 grid grid-cols-2 gap-2">
          <NumField label="max_retries" v={s.fields.max_retries} onChange={(v) => setField('max_retries', v)} />
          <NumField label="connect_timeout" v={s.fields.connect_timeout} onChange={(v) => setField('connect_timeout', v)} />
          <NumField label="read_timeout" v={s.fields.read_timeout} onChange={(v) => setField('read_timeout', v)} />
          <NumField label="context_win" v={s.fields.context_win} onChange={(v) => setField('context_win', v)} />
          <NumField label="temperature" v={s.fields.temperature} onChange={(v) => setField('temperature', v)} step={0.1} />
          <NumField label="max_tokens" v={s.fields.max_tokens} onChange={(v) => setField('max_tokens', v)} />
          <Field label="proxy" >
            <input value={s.fields.proxy ?? ''} onChange={(e) => setField('proxy', e.target.value || undefined)}
              className={inp + ' font-mono'} placeholder="http://127.0.0.1:7890（可空）" />
          </Field>
          <Field label="stream">
            <label className="inline-flex items-center gap-2 text-sm">
              <input type="checkbox" checked={s.fields.stream !== false}
                onChange={(e) => setField('stream', e.target.checked ? undefined : false)} />
              <span className="text-ink">默认开启；遇 SSE 截断关掉保命</span>
            </label>
          </Field>
        </div>
      </details>

      {err && <div role="alert" className="mt-3 text-xs text-status-danger bg-status-danger-soft border border-status-danger-line rounded p-2 break-words">{err}</div>}

      <div className="mt-5 flex justify-end gap-2">
        <button type="button" onClick={requestClose} disabled={saving} className="ga-btn">取消</button>
        <button type="button" onClick={save} disabled={saving} className="ga-btn-primary">
          <Save className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{saving ? '保存中…' : '保存并应用'}</span>
        </button>
      </div>
    </ModalOverlay>
  )
}

function MixinFields({ s, setS, allSessions }: { s: MyKeySession; setS: (v: MyKeySession) => void; allSessions: MyKeySession[] }) {
  const llmNos: string[] = Array.isArray(s.fields.llm_nos) ? s.fields.llm_nos.map(String) : []
  const candidates = Array.from(new Set(
    allSessions
      .filter((x) => x.type !== 'mixin')
      .map((x) => String(x.fields.name || '').trim())
      .filter(Boolean),
  ))
  const setNos = (next: string[]) => setS({ ...s, fields: { ...s.fields, llm_nos: next } })
  const move = (i: number, dir: -1 | 1) => {
    const next = [...llmNos]
    const j = i + dir
    if (j < 0 || j >= next.length) return
    ;[next[i], next[j]] = [next[j], next[i]]
    setNos(next)
  }
  return (
    <>
      <Field label="llm_nos（按优先级排列；填 session 的 name）">
        <div className="space-y-1.5">
          {llmNos.map((n, i) => (
            <div key={i} className="flex items-center gap-1">
              <input value={n} onChange={(e) => {
                const next = [...llmNos]; next[i] = e.target.value; setNos(next)
              }} list="mixin-name-candidates" className={inp + ' font-mono flex-1'} />
              <button type="button" onClick={() => move(i, -1)} disabled={i === 0} aria-label="上移" title="上移"
                className="ga-btn-icon"><ArrowUp className="h-3.5 w-3.5" aria-hidden="true" /></button>
              <button type="button" onClick={() => move(i, 1)} disabled={i === llmNos.length - 1} aria-label="下移" title="下移"
                className="ga-btn-icon"><ArrowDown className="h-3.5 w-3.5" aria-hidden="true" /></button>
              <CloseIconButton
                label={`移除 ${n || `第 ${i + 1} 项`}`}
                variant="compact"
                iconSize={14}
                onClick={() => setNos(llmNos.filter((_, k) => k !== i))}
                className="px-2 py-1.5 rounded border border-status-danger-line text-status-danger hover:bg-status-danger-soft"
              />
            </div>
          ))}
          {candidates.length > 0 && (
            <div className="flex flex-wrap gap-1 pt-1">
              {candidates.map((name) => (
                <button
                  key={name}
                  type="button"
                  onClick={() => {
                    if (llmNos.includes(name)) return
                    setNos([...llmNos, name])
                  }}
                  className="ga-btn-chip"
                  title="点击加入 llm_nos"
                >
                  + {name}
                </button>
              ))}
            </div>
          )}
          {candidates.length > 0 && (
            <datalist id="mixin-name-candidates">
              {candidates.map((name) => <option key={name} value={name} />)}
            </datalist>
          )}
        </div>
      </Field>
      <NumField label="max_retries" v={s.fields.max_retries} onChange={(v) => setS({ ...s, fields: { ...s.fields, max_retries: v } })} />
      <NumField label="base_delay (秒)" v={s.fields.base_delay} onChange={(v) => setS({ ...s, fields: { ...s.fields, base_delay: v } })} step={0.1} />
      <NumField label="spring_back (秒)" v={s.fields.spring_back} onChange={(v) => setS({ ...s, fields: { ...s.fields, spring_back: v } })} />
    </>
  )
}

function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <div className="mb-3">
      <div className="text-xs text-ink-faint mb-1">{label}</div>
      {children}
      {hint && <div className="text-[10px] text-ink-faint mt-1">{hint}</div>}
    </div>
  )
}

function NumField({ label, v, onChange, step }: { label: string; v: any; onChange: (v: any) => void; step?: number }) {
  return (
    <Field label={label}>
      <input
        type="number"
        step={step ?? 1}
        value={v ?? ''}
        onChange={(e) => {
          if (e.target.value === '') { onChange(undefined); return }
          const parsed = step ? parseFloat(e.target.value) : parseInt(e.target.value, 10)
          if (Number.isFinite(parsed)) onChange(parsed)
        }}
        className={inp}
        placeholder="（默认）"
      />
    </Field>
  )
}

function stripUiOnly(fields: Record<string, any>): Record<string, any> {
  const out: Record<string, any> = {}
  for (const [k, v] of Object.entries(fields)) {
    if (v === undefined) continue
    if (typeof v === 'string' && v.trim() === '' && k !== 'apikey') continue
    out[k] = v
  }
  return out
}

function fieldsEqual(a: Record<string, any>, b: Record<string, any>): boolean {
  const na = stripUiOnly(a)
  const nb = stripUiOnly(b)
  if ((na.apikey ?? '') === '' && (nb.apikey ?? '') === '') {
    delete na.apikey
    delete nb.apikey
  }
  const keysA = Object.keys(na).sort()
  const keysB = Object.keys(nb).sort()
  if (keysA.length !== keysB.length) return false
  return keysA.every((k, i) => k === keysB[i] && JSON.stringify(na[k]) === JSON.stringify(nb[k]))
}
