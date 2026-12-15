import { useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { CronExpressionParser } from 'cron-parser'
import { api } from '@/api/client'
import type { TaskSchedule, TaskScheduleType } from '@/api/types'
import { CloseIconButton, Save } from '@/components/ActionIcons'
import { CronPreview } from '@/components/CronPreview'
import { ModalOverlay } from '@/components/ModalOverlay'
import { useDirtyClose } from '@/hooks/useDirtyClose'
import { queryKeys } from '@/queries/queryKeys'
import { toast } from '@/stores/toastStore'
import { extractErrorMessage } from '@/utils/errors'

const inp = 'ga-input'

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="mb-3">
      <div className="text-xs text-ink-faint mb-1">{label}</div>
      {children}
    </div>
  )
}

export function TaskDialog({ initial, onClose }: { initial: Partial<TaskSchedule>; onClose: () => void }) {
  const qc = useQueryClient()
  const [initialSnapshot] = useState<Partial<TaskSchedule>>(() => ({
    type: 'cron',
    enabled: true,
    name: '',
    prompt: '',
    cron: '0 8 * * *',
    interval_minutes: 60,
    ...initial,
  }))
  const [s, setS] = useState<Partial<TaskSchedule>>(initialSnapshot)
  const execution = s.execution ?? { kind: 'agent' as const }
  const drafts = useRef<Partial<Record<'agent' | 'action', NonNullable<TaskSchedule['execution']>>>>({})
  const actionMode = execution.kind === 'action'
  const models = useQuery({ queryKey: ['tasks', 'models'], queryFn: api.llms, enabled: !actionMode })
  const actions = useQuery({ queryKey: ['tasks', 'actions'], queryFn: api.taskActions, enabled: actionMode })
  const registered = actions.data?.actions ?? []
  const selected = execution.kind === 'action' ? registered.find((a) => a.id === execution.action_id) : undefined
  const [saving, setSaving] = useState(false)
  const [errors, setErrors] = useState<Partial<Record<'name' | 'cron' | 'interval_minutes' | 'prompt', string>>>({})
  const [argErrors, setArgErrors] = useState<Record<string, string>>({})
  const argRefs = useRef(new Map<string, HTMLInputElement | HTMLSelectElement>())
  const [submitError, setSubmitError] = useState('')
  const nameRef = useRef<HTMLInputElement>(null)
  const cronRef = useRef<HTMLInputElement>(null)
  const intervalRef = useRef<HTMLInputElement>(null)
  const promptRef = useRef<HTMLTextAreaElement>(null)

  const numEq = (a?: number, b?: number) => (Number.isNaN(a) && Number.isNaN(b)) || a === b
  const isDirty = (s.name ?? '') !== (initialSnapshot.name ?? '')
    || JSON.stringify(s.execution) !== JSON.stringify(initialSnapshot.execution)
    || s.type !== initialSnapshot.type
    || Boolean(s.enabled) !== Boolean(initialSnapshot.enabled)
    || (s.prompt ?? '') !== (initialSnapshot.prompt ?? '')
    || (s.type === 'cron' && (s.cron ?? '') !== (initialSnapshot.cron ?? ''))
    || (s.type === 'interval' && !numEq(s.interval_minutes, initialSnapshot.interval_minutes))
  const { requestClose } = useDirtyClose({ dirty: isDirty, busy: saving, onClose })

  const save = async () => {
    if (saving) return
    const type = (s.type ?? 'cron') as TaskScheduleType
    const nextErrors: Partial<Record<'name' | 'cron' | 'interval_minutes' | 'prompt', string>> = {}
    let firstInvalid: HTMLElement | null = null
    if (!(s.name || '').trim()) {
      nextErrors.name = '请填写任务名称。'
      firstInvalid ??= nameRef.current
    }
    if (type === 'cron') {
      try {
        CronExpressionParser.parse((s.cron || '').trim())
      } catch {
        nextErrors.cron = 'Cron 表达式无效，例如 0 8 * * *。'
        firstInvalid ??= cronRef.current
      }
    } else if (type === 'interval') {
      const mins = Number(s.interval_minutes)
      if (!Number.isInteger(mins) || mins < 1) {
        nextErrors.interval_minutes = '执行周期必须为不小于 1 的整数分钟数。'
        firstInvalid ??= intervalRef.current
      }
    }
    if (!actionMode && !(s.prompt || '').trim()) {
      nextErrors.prompt = '请填写任务 Prompt。'
      firstInvalid ??= promptRef.current
    }
    if (Object.keys(nextErrors).length > 0) {
      setErrors(nextErrors)
      firstInvalid?.focus()
      return
    }
    if (execution.kind === 'action') {
      if (!selected) {
        setSubmitError('请选择可用的注册动作。')
        return
      }
      const invalid = Object.entries(selected.parameters).flatMap(([key, param]) => {
        const value = execution.args?.[key] ?? ''
        const message = !value ? '请填写此参数。'
          : param.kind === 'integer' && !/^-?[0-9]{1,18}$/.test(value) ? '请输入整数（最多 18 位数字）。'
          : param.kind === 'choice' && !param.choices.includes(value) ? '请选择可用选项。'
          : Array.from(value).length > 2048 || value.includes('\0') ? '参数格式无效或超过 2048 字符。' : ''
        return message ? [[key, message] as const] : []
      })
      setArgErrors(Object.fromEntries(invalid))
      if (invalid.length) {
        setSubmitError('')
        argRefs.current.get(invalid[0][0])?.focus()
        return
      }
    }
    setErrors({})
    setSubmitError('')
    setSaving(true)
    try {
      await api.upsertTaskSchedule({
        ...s,
        type,
        execution,
        prompt: actionMode ? '' : s.prompt,
        interval_minutes: Number.isNaN(s.interval_minutes) ? undefined : s.interval_minutes,
      })
      toast.success(initial.id ? '已更新定时任务' : '已创建定时任务')
      qc.invalidateQueries({ queryKey: queryKeys.tasks.schedules })
      onClose()
    } catch (e: unknown) {
      setSubmitError(extractErrorMessage(e, '保存失败'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <ModalOverlay onClose={requestClose} closeOnBackdrop={false} labelledBy="task-dialog-title" panelClassName="p-6 w-[38rem] max-w-[92vw] max-h-[92vh] overflow-y-auto">
      <div className="flex items-center justify-between gap-3 border-b border-line/70 pb-3 mb-4">
        <h3 id="task-dialog-title" className="text-base font-semibold text-ink">{initial.id ? '编辑定时任务' : '新建定时任务'}</h3>
        <CloseIconButton label="关闭弹窗" variant="ghost" iconSize={16} disabled={saving} onClick={requestClose} />
      </div>
      <Field label="名称">
        <input
          ref={nameRef}
          value={s.name || ''}
          onChange={(e) => {
            setS({ ...s, name: e.target.value })
            if (errors.name) setErrors((prev) => ({ ...prev, name: undefined }))
          }}
          aria-invalid={Boolean(errors.name) || undefined}
          aria-describedby={errors.name ? 'task-name-error' : undefined}
          className={inp}
          placeholder="每日早报"
        />
        {errors.name && <p id="task-name-error" role="alert" className="ga-field-error">{errors.name}</p>}
      </Field>
      <Field label="类型">
        <select
          value={s.type}
          onChange={(e) => {
            setS({ ...s, type: e.target.value as TaskScheduleType })
            setErrors((prev) => ({ ...prev, cron: undefined, interval_minutes: undefined }))
          }}
          className={`${inp} ga-select`}
        >
          <option value="cron">定时 (Cron)</option>
          <option value="interval">周期 (Interval)</option>
        </select>
      </Field>
      {s.type === 'cron' && (
        <Field label="Cron 表达式">
          <input
            ref={cronRef}
            value={s.cron || ''}
            onChange={(e) => {
              setS({ ...s, cron: e.target.value })
              if (errors.cron) setErrors((prev) => ({ ...prev, cron: undefined }))
            }}
            aria-invalid={Boolean(errors.cron) || undefined}
            aria-describedby={errors.cron ? 'task-cron-error' : undefined}
            className={inp + ' font-mono'}
            placeholder="分 时 日 月 周（本地时区）"
          />
          {errors.cron && <p id="task-cron-error" role="alert" className="ga-field-error">{errors.cron}</p>}
          <CronPreview expr={s.cron || ''} />
        </Field>
      )}
      {s.type === 'interval' && (
        <Field label="间隔分钟">
          <input
            ref={intervalRef}
            type="number"
            min={1}
            value={Number.isNaN(s.interval_minutes) ? '' : s.interval_minutes ?? 60}
            onChange={(e) => {
              setS({ ...s, interval_minutes: e.currentTarget.valueAsNumber })
              if (errors.interval_minutes) setErrors((prev) => ({ ...prev, interval_minutes: undefined }))
            }}
            aria-invalid={Boolean(errors.interval_minutes) || undefined}
            aria-describedby={errors.interval_minutes ? 'task-interval-error' : undefined}
            className={inp}
          />
          {errors.interval_minutes && <p id="task-interval-error" role="alert" className="ga-field-error">{errors.interval_minutes}</p>}
        </Field>
      )}
      <Field label="执行方式">
        <select
          className={inp}
          value={execution.kind}
          onChange={(e) => {
            const kind = e.target.value === 'action' ? 'action' : 'agent'
            drafts.current[execution.kind] = execution
            setS({ ...s, execution: drafts.current[kind] ?? (kind === 'action' ? { kind, action_id: '', args: {} } : { kind }) })
            setArgErrors({})
            setSubmitError('')
          }}
        >
          <option value="agent">Agent（调用模型）</option>
          <option value="action">注册动作（不调用模型）</option>
        </select>
      </Field>
      {execution.kind === 'agent' && (
        <Field label="模型">
          <select
            className={inp}
            value={execution.llm_key ?? ''}
            onChange={(e) => setS({ ...s, execution: { kind: 'agent', llm_key: e.target.value || null } })}
          >
            <option value="">沿用定时任务会话的模型</option>
            {execution.llm_key && !models.data?.llms.some((m) => m.key === execution.llm_key) && (
              <option value={execution.llm_key}>{execution.llm_key}（当前列表未找到）</option>
            )}
            {models.data?.llms.map((m) => <option key={m.key} value={m.key}>{m.name || m.key}</option>)}
          </select>
          {models.isError && <p className="ga-field-error">模型列表暂不可用。</p>}
        </Field>
      )}
      {execution.kind === 'action' && (
        <>
          <Field label="注册动作">
            <select
              className={inp}
              value={execution.action_id}
              onChange={(e) => {
                setArgErrors({})
                setSubmitError('')
                setS({ ...s, execution: { kind: 'action', action_id: e.target.value, args: {} } })
              }}
            >
              <option value="">请选择</option>
              {execution.action_id && !selected && <option value={execution.action_id}>{execution.action_id}（不可用）</option>}
              {registered.map((a) => <option key={a.id} value={a.id}>{a.label}</option>)}
            </select>
            <button
              type="button"
              className="ga-btn-xs mt-1"
              disabled={actions.isFetching}
              onClick={() => void actions.refetch()}
            >
              刷新动作列表
            </button>
            {actions.isError ? (
              <p role="alert" className="ga-field-error">{extractErrorMessage(actions.error, '无法读取注册动作。')} 请检查 Gyra 数据目录中的 task_actions.json。</p>
            ) : !actions.isPending && !registered.length && (
              <p className="ga-field-error">尚未配置注册动作。请在 Gyra 数据目录中维护 task_actions.json（不支持直接登记 .bat、.cmd 或 .ps1）。</p>
            )}
          </Field>
          {Object.entries(selected?.parameters ?? {}).map(([key, param], index) => {
            const value = execution.args?.[key] ?? ''
            const error = Object.hasOwn(argErrors, key) ? argErrors[key] : undefined
            const errorId = `task-action-arg-${index}-error`
            const props = {
              className: inp,
              value,
              'aria-label': param.label || key,
              'aria-invalid': Boolean(error) || undefined,
              'aria-describedby': error ? errorId : undefined,
              ref: (element: HTMLInputElement | HTMLSelectElement | null) => {
                if (element) argRefs.current.set(key, element)
                else argRefs.current.delete(key)
              },
              onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
                setS({ ...s, execution: { ...execution, args: { ...execution.args, [key]: e.target.value } } })
                if (error) setArgErrors((prev) => ({ ...prev, [key]: '' }))
              },
            }
            return (
              <Field key={key} label={param.label || key}>
                {param.kind === 'choice' ? (
                  <select {...props}>
                    <option value="">请选择</option>
                    {param.choices.map((choice) => <option key={choice}>{choice}</option>)}
                  </select>
                ) : (
                  <input {...props} inputMode={param.kind === 'integer' ? 'numeric' : undefined} />
                )}
                {error && <p id={errorId} role="alert" className="ga-field-error">{error}</p>}
              </Field>
            )
          })}
        </>
      )}
      {!actionMode && (
        <Field label="任务 Prompt">
          <textarea
            ref={promptRef}
            value={s.prompt || ''}
            onChange={(e) => {
              setS({ ...s, prompt: e.target.value })
              if (errors.prompt) setErrors((prev) => ({ ...prev, prompt: undefined }))
            }}
            aria-invalid={Boolean(errors.prompt) || undefined}
            aria-describedby={errors.prompt ? 'task-prompt-error' : undefined}
            rows={5}
            className={inp + ' resize-none text-xs leading-relaxed'}
            placeholder="每天抓取 XXX 信息，总结成 5 条要点；如果有重要变化，请在结论里标出。"
          />
          {errors.prompt && <p id="task-prompt-error" role="alert" className="ga-field-error">{errors.prompt}</p>}
        </Field>
      )}
      <Field label="启用">
        <label className="inline-flex items-center gap-2 text-sm">
          <input type="checkbox" checked={!!s.enabled} onChange={(e) => setS({ ...s, enabled: e.target.checked })} />
          <span className="text-ink">保存后立即生效</span>
        </label>
      </Field>
      {submitError && (
        <p role="alert" className="mt-2 rounded-lg border border-status-danger-line bg-status-danger-soft px-3 py-2 text-xs text-status-danger">
          {submitError}
        </p>
      )}
      <div className="flex justify-end gap-2 mt-4">
        <button type="button" onClick={requestClose} disabled={saving} className="ga-btn">取消</button>
        <button type="button" onClick={save} disabled={saving} className="ga-btn-primary">
          <Save className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{saving ? '保存中…' : '保存'}</span>
        </button>
      </div>
    </ModalOverlay>
  )
}
