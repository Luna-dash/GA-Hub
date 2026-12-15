import { useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { CronExpressionParser } from 'cron-parser'
import { api } from '@/api/client'
import type { HubSession, ThemeTaskConfig } from '@/api/types'
import { CloseIconButton } from '@/components/ActionIcons'
import { CronPreview } from '@/components/CronPreview'
import { ModalOverlay } from '@/components/ModalOverlay'
import { QueryLoadState } from '@/components/QueryLoadState'
import { useDirtyClose } from '@/hooks/useDirtyClose'
import { queryKeys } from '@/queries/queryKeys'
import { errorMessageFromError } from '@/utils/sessionUi'

type ScheduleType = 'cron' | 'interval'

export function ThemeTaskSettings({
  session,
  onClose,
  onSaved,
}: {
  session: HubSession | null
  onClose: () => void
  onSaved: () => void
}) {
  const isCreate = session === null
  const config = session ? (session.theme_task ?? session.previous_theme_task) : null
  const initialSchedule = config?.schedule ?? null
  const initialTitle = session?.title ?? ''
  const initialInstruction = config?.instruction ?? ''
  const initialDescription = config?.description ?? ''
  const initialKey = session?.llm_key ?? ''
  const initialSchedEnabled = Boolean(initialSchedule?.enabled)
  const initialSchedType: ScheduleType = initialSchedule?.type === 'interval' ? 'interval' : 'cron'
  const initialSchedCron = initialSchedule?.cron || '0 8 * * *'
  const initialSchedInterval = initialSchedule?.interval_minutes ?? 60

  const [title, setTitle] = useState(initialTitle)
  const [instruction, setInstruction] = useState(initialInstruction)
  const [description, setDescription] = useState(initialDescription)
  const [key, setKey] = useState(initialKey)
  const [schedEnabled, setSchedEnabled] = useState(initialSchedEnabled)
  const [schedType, setSchedType] = useState<ScheduleType>(initialSchedType)
  const [schedCron, setSchedCron] = useState(initialSchedCron)
  const [schedInterval, setSchedInterval] = useState<number>(initialSchedInterval)

  const [fieldErrors, setFieldErrors] = useState<Partial<Record<'title' | 'key' | 'instruction' | 'cron' | 'interval', string>>>({})
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  const titleRef = useRef<HTMLInputElement>(null)
  const keyRef = useRef<HTMLSelectElement>(null)
  const instructionRef = useRef<HTMLTextAreaElement>(null)
  const cronRef = useRef<HTMLInputElement>(null)
  const intervalRef = useRef<HTMLInputElement>(null)

  const numEq = (a?: number, b?: number) => (Number.isNaN(a) && Number.isNaN(b)) || a === b
  const isDirty = title !== initialTitle
    || instruction !== initialInstruction
    || description !== initialDescription
    || key !== initialKey
    || schedEnabled !== initialSchedEnabled
    || (schedEnabled && schedType !== initialSchedType)
    || (schedEnabled && schedType === 'cron' && schedCron !== initialSchedCron)
    || (schedEnabled && schedType === 'interval' && !numEq(schedInterval, initialSchedInterval))
  const { requestClose } = useDirtyClose({ dirty: isDirty, busy: saving, onClose })
  const llms = useQuery({ queryKey: queryKeys.llms, queryFn: api.llms })

  async function save() {
    if (saving) return
    const nextErrors: Partial<Record<'title' | 'key' | 'instruction' | 'cron' | 'interval', string>> = {}
    let firstInvalid: HTMLElement | null = null
    if (!title.trim()) {
      nextErrors.title = '请填写任务名称。'
      firstInvalid ??= titleRef.current
    }
    if (!llms.data?.llms.some((m) => m.key === key)) {
      nextErrors.key = '请选择有效的执行模型。'
      firstInvalid ??= keyRef.current
    }
    if (!instruction.trim()) {
      nextErrors.instruction = '请填写默认执行指令。'
      firstInvalid ??= instructionRef.current
    }
    if (schedEnabled) {
      if (schedType === 'cron') {
        try {
          CronExpressionParser.parse(schedCron.trim())
        } catch {
          nextErrors.cron = 'Cron 表达式无效，例如 0 8 * * *。'
          firstInvalid ??= cronRef.current
        }
      } else {
        const mins = Number(schedInterval)
        if (!Number.isInteger(mins) || mins < 1) {
          nextErrors.interval = '间隔分钟数必须为不小于 1 的整数。'
          firstInvalid ??= intervalRef.current
        }
      }
    }
    if (Object.keys(nextErrors).length > 0) {
      setFieldErrors(nextErrors)
      firstInvalid?.focus()
      return
    }

    const payload: ThemeTaskConfig = {
      instruction: instruction.trim(),
      description,
      ...(schedEnabled || initialSchedule
        ? {
            schedule: {
              enabled: schedEnabled,
              type: schedType,
              cron: schedCron.trim() || '0 8 * * *',
              interval_minutes: Number.isInteger(schedInterval) && schedInterval >= 1 ? schedInterval : 60,
            },
          }
        : {}),
    }

    setFieldErrors({})
    setSaving(true)
    setError('')
    try {
      if (isCreate) {
        await api.createSession({ title: title.trim(), llm_key: key, theme_task: payload })
      } else {
        if (key !== session.llm_key) await api.updateSessionModel(session.id, key)
        await api.themeConfig(session.id, payload, title.trim())
      }
      onSaved()
      onClose()
    } catch (e) {
      setError(errorMessageFromError(e))
    } finally {
      setSaving(false)
    }
  }

  const settingsField = 'mt-2 ga-input'
  const idSuffix = session?.id ?? 'new'
  const heading = isCreate ? '新建主题任务' : session.theme_task ? '任务设置' : '转入主题任务'

  return (
    <ModalOverlay
      onClose={requestClose}
      labelledBy={`theme-settings-title-${idSuffix}`}
      closeOnBackdrop={false}
      panelClassName="flex max-h-[90dvh] w-[min(600px,94vw)] flex-col overflow-hidden !rounded-2xl border border-line bg-bg shadow-2xl"
    >
      <header className="flex shrink-0 items-center justify-between gap-4 border-b border-line px-5 py-3">
        <div>
          <h2 id={`theme-settings-title-${idSuffix}`} className="text-base font-semibold">{heading}</h2>
        </div>
        <CloseIconButton
          label="关闭任务设置"
          variant="ghost"
          iconSize={15}
          disabled={saving}
          className="h-7 w-7 shrink-0 rounded-full text-ink-faint hover:bg-bg-soft hover:text-accent disabled:opacity-40"
          onClick={requestClose}
        />
      </header>
      <div className="min-h-0 overflow-y-auto px-5 pb-4 pt-4">
        <fieldset disabled={saving} className="space-y-4">
          <div className="grid gap-4 sm:grid-cols-2">
            <label className="block min-w-0 text-xs font-medium">
              任务名称
              <input
                ref={titleRef}
                className={settingsField}
                value={title}
                maxLength={200}
                placeholder="例如：每日重点资讯汇总"
                aria-invalid={Boolean(fieldErrors.title) || undefined}
                aria-describedby={fieldErrors.title ? `theme-title-error-${idSuffix}` : undefined}
                onChange={(e) => {
                  setTitle(e.target.value)
                  if (fieldErrors.title) setFieldErrors((prev) => ({ ...prev, title: undefined }))
                }}
              />
              {fieldErrors.title && <p id={`theme-title-error-${idSuffix}`} role="alert" className="ga-field-error font-normal">{fieldErrors.title}</p>}
            </label>
            <label className="block min-w-0 text-xs font-medium">
              执行模型
              <select
                ref={keyRef}
                className={`${settingsField} ga-select`}
                value={key}
                aria-invalid={Boolean(fieldErrors.key) || undefined}
                aria-describedby={fieldErrors.key ? `theme-key-error-${idSuffix}` : undefined}
                onChange={(e) => {
                  setKey(e.target.value)
                  if (fieldErrors.key) setFieldErrors((prev) => ({ ...prev, key: undefined }))
                }}
              >
                <option value="">请选择模型</option>
                {key && !llms.data?.llms.some((m) => m.key === key) && <option value={key}>模型已失效，请重新选择</option>}
                {llms.data?.llms.map((m) => (
                  <option key={m.key} value={m.key}>
                    {m.name}{llms.data.llms.filter((other) => other.name === m.name).length > 1 ? ` · ${m.key}` : ''}
                  </option>
                ))}
              </select>
              {fieldErrors.key && <p id={`theme-key-error-${idSuffix}`} role="alert" className="ga-field-error font-normal">{fieldErrors.key}</p>}
            </label>
          </div>
          {key && llms.data && !llms.data.llms.some((m) => m.key === key) && (
            <p className="text-xs text-status-warning">模型已失效，请重新选择。</p>
          )}
          <label className="block text-xs font-medium">
            默认指令
            <textarea
              ref={instructionRef}
              aria-label="默认执行指令"
              className={`${settingsField} min-h-40 max-h-[38dvh] resize-y leading-relaxed`}
              value={instruction}
              placeholder="输入每次运行要发送给 AI 的固定指令…"
              aria-invalid={Boolean(fieldErrors.instruction) || undefined}
              aria-describedby={fieldErrors.instruction ? `theme-instruction-error-${idSuffix}` : undefined}
              onChange={(e) => {
                setInstruction(e.target.value)
                if (fieldErrors.instruction) setFieldErrors((prev) => ({ ...prev, instruction: undefined }))
              }}
            />
            {fieldErrors.instruction && <p id={`theme-instruction-error-${idSuffix}`} role="alert" className="ga-field-error font-normal">{fieldErrors.instruction}</p>}
          </label>

          <div className="rounded-xl border border-line/65 bg-bg-soft/45 p-3.5 space-y-3">
            <label className="flex items-center justify-between gap-2 text-xs font-medium cursor-pointer">
              <span>定时自动运行（按默认指令续写本会话）</span>
              <input
                type="checkbox"
                aria-label="启用定时自动运行"
                checked={schedEnabled}
                onChange={(e) => {
                  setSchedEnabled(e.target.checked)
                  setFieldErrors((prev) => ({ ...prev, cron: undefined, interval: undefined }))
                }}
              />
            </label>
            {schedEnabled && (
              <div className="space-y-3 border-t border-line/45 pt-3">
                <div className="grid gap-3 sm:grid-cols-2">
                  <label className="block text-xs font-medium text-ink-muted">
                    触发方式
                    <select
                      aria-label="定时触发方式"
                      className={`${settingsField} ga-select`}
                      value={schedType}
                      onChange={(e) => {
                        setSchedType(e.target.value as ScheduleType)
                        setFieldErrors((prev) => ({ ...prev, cron: undefined, interval: undefined }))
                      }}
                    >
                      <option value="cron">定时 (Cron)</option>
                      <option value="interval">周期 (每隔 N 分钟)</option>
                    </select>
                  </label>
                  {schedType === 'cron' ? (
                    <label className="block text-xs font-medium text-ink-muted">
                      Cron 表达式
                      <input
                        ref={cronRef}
                        aria-label="定时 Cron 表达式"
                        className={`${settingsField} font-mono`}
                        value={schedCron}
                        placeholder="0 8 * * *"
                        aria-invalid={Boolean(fieldErrors.cron) || undefined}
                        onChange={(e) => {
                          setSchedCron(e.target.value)
                          if (fieldErrors.cron) setFieldErrors((prev) => ({ ...prev, cron: undefined }))
                        }}
                      />
                      {fieldErrors.cron && <p role="alert" className="ga-field-error font-normal">{fieldErrors.cron}</p>}
                    </label>
                  ) : (
                    <label className="block text-xs font-medium text-ink-muted">
                      间隔分钟
                      <input
                        ref={intervalRef}
                        type="number"
                        min={1}
                        aria-label="定时间隔分钟"
                        className={settingsField}
                        value={Number.isNaN(schedInterval) ? '' : schedInterval}
                        aria-invalid={Boolean(fieldErrors.interval) || undefined}
                        onChange={(e) => {
                          setSchedInterval(e.currentTarget.valueAsNumber)
                          if (fieldErrors.interval) setFieldErrors((prev) => ({ ...prev, interval: undefined }))
                        }}
                      />
                      {fieldErrors.interval && <p role="alert" className="ga-field-error font-normal">{fieldErrors.interval}</p>}
                    </label>
                  )}
                </div>
                {schedType === 'cron' && <CronPreview expr={schedCron} />}
              </div>
            )}
          </div>

          <details className="text-xs text-ink-faint">
            <summary className="cursor-pointer hover:text-accent">
              任务描述{description ? ` · ${description.slice(0, 35)}${description.length > 35 ? '…' : ''}` : '（可选）'}
            </summary>
            <textarea
              aria-label="任务描述"
              className={`${settingsField} min-h-20 resize-y`}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </details>
        </fieldset>
        <div className="mt-3">
          <QueryLoadState query={llms} label="模型列表" compact showDetail />
        </div>
        {error && <p role="alert" className="mt-4 rounded-xl bg-status-danger/10 p-3 text-sm text-status-danger">{error}</p>}
      </div>
      <footer className="flex shrink-0 items-center justify-end gap-2 border-t border-line bg-bg-soft/50 px-5 py-3">
        <button type="button" className="ga-btn px-4" disabled={saving} onClick={requestClose}>取消</button>
        <button type="button" className="ga-btn-primary px-5" disabled={saving} onClick={() => void save()}>
          {saving ? '保存中…' : '保存'}
        </button>
      </footer>
    </ModalOverlay>
  )
}
