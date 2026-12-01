import type { RefObject } from 'react'
import { ChevronDown, ChevronUp, CircleHelp, Minimize2, ShieldAlert, Terminal } from 'lucide-react'
import clsx from 'clsx'
import type { AntiApprovalPrompt } from '@/api/client'
import { AntiDiffView } from '@/components/AntiDiffView'

export interface AntiApprovalDockProps {
  approval: AntiApprovalPrompt
  queueCount?: number
  queueIndex?: number
  onSelectIndex?: (index: number) => void
  pending: boolean
  collapsed: boolean
  onToggleCollapsed: () => void
  onMinimize?: () => void
  embedded?: boolean
  onDecide: (decision: 'allow' | 'allow_always' | 'reject' | 'cancel', optionId?: string, persist?: boolean) => void
  dockRef?: RefObject<HTMLElement>
}

export function AntiApprovalDock({
  approval,
  queueCount = 1,
  queueIndex = 0,
  onSelectIndex,
  pending,
  collapsed,
  onToggleCollapsed,
  onMinimize,
  embedded = false,
  onDecide,
  dockRef,
}: AntiApprovalDockProps) {
  const isQuestion = approval.prompt_type === 'question'
  const questionOptions = isQuestion ? (approval.question?.options ?? []) : []
  const questionText = isQuestion ? approval.question?.question?.trim() : undefined
  const detailText = approval.details?.trim()
  const commandText = approval.command?.trim()
  const showCommand = Boolean(commandText && commandText !== detailText)
  const showQuestionText = Boolean(questionText && questionText !== detailText)
  const hasOptionDescriptions = questionOptions.some(opt => Boolean(opt.description?.trim()))
  const hasBody = Boolean(
    detailText || showCommand || showQuestionText || hasOptionDescriptions || approval.diff || approval.security_warning,
  )
  const Icon = isQuestion ? CircleHelp : ShieldAlert
  const subagentLabel = approval.source_subagent_label?.trim() || null
  const persistableRule = approval.persistable_rule?.trim() || null
  const showQueueNav = queueCount > 1 && Boolean(onSelectIndex)

  return (
    <section
      ref={dockRef}
      tabIndex={-1}
      role="region"
      aria-label="交互审批"
      data-anti-approval-dock
      className={clsx(
        'flex max-h-[38vh] shrink-0 flex-col rounded-xl border bg-bg-card shadow-[0_-4px_16px_rgba(45,34,22,0.08)] outline-none focus-visible:ring-2 focus-visible:ring-accent/40',
        !embedded && 'mx-3 mt-2',
        isQuestion ? 'border-accent/45' : 'border-status-warning-line/85',
      )}
    >
      <div className="flex shrink-0 items-center justify-between gap-2 px-3.5 py-2 text-xs">
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <span
            aria-hidden="true"
            className={clsx(
              'h-2 w-2 shrink-0 animate-pulse rounded-full',
              isQuestion ? 'bg-accent' : 'bg-status-warning',
            )}
          />
          <Icon
            size={15}
            className={clsx('shrink-0', isQuestion ? 'text-accent' : 'text-status-warning')}
            aria-hidden="true"
          />
          <span
            className={clsx(
              'shrink-0 rounded-full px-1.5 py-0.5 text-[10px] font-semibold leading-none',
              isQuestion
                ? 'bg-accent-soft/80 text-accent'
                : 'bg-status-warning-soft text-status-warning',
            )}
          >
            {isQuestion ? '待选择' : '待审批'}
            {queueCount > 1 ? ` ${queueIndex + 1}/${queueCount}` : ''}
          </span>
          {subagentLabel && (
            <span
              className="shrink-0 rounded-full bg-bg-soft px-1.5 py-0.5 text-[10px] font-medium leading-none text-ink-muted"
              title={`来自子代理 ${subagentLabel}`}
            >
              子代理: {subagentLabel}
            </span>
          )}
          <span className="min-w-0 truncate font-semibold text-ink" title={approval.title}>
            {approval.title}
          </span>
        </div>
        <div className="flex shrink-0 items-center gap-1">
          {showQueueNav && (
            <>
              <button
                type="button"
                className="ga-btn-link px-1 py-0.5 text-[11px] text-ink-muted hover:text-ink"
                disabled={queueIndex <= 0}
                onClick={() => onSelectIndex?.(Math.max(0, queueIndex - 1))}
              >
                上一项
              </button>
              <button
                type="button"
                className="ga-btn-link px-1 py-0.5 text-[11px] text-ink-muted hover:text-ink"
                disabled={queueIndex >= queueCount - 1}
                onClick={() => onSelectIndex?.(Math.min(queueCount - 1, queueIndex + 1))}
              >
                下一项
              </button>
            </>
          )}
          {hasBody && (
            <button
              type="button"
              className="ga-btn-link inline-flex shrink-0 items-center gap-1 px-1.5 py-0.5 text-[11px] text-ink-muted hover:text-ink"
              aria-expanded={!collapsed}
              aria-label={collapsed ? '展开审批详情' : '收起审批详情'}
              onClick={onToggleCollapsed}
            >
              <span>{collapsed ? '展开详情' : '收起详情'}</span>
              {collapsed
                ? <ChevronUp size={13} aria-hidden="true" />
                : <ChevronDown size={13} aria-hidden="true" />}
            </button>
          )}
          {onMinimize && (
            <button
              type="button"
              data-anti-dock-minimize="approval"
              className="ga-btn-icon h-6 w-6 rounded-md text-ink-muted hover:text-ink"
              title="最小化以便查看上方对话"
              aria-label="最小化交互审批"
              onClick={onMinimize}
            >
              <Minimize2 size={12} aria-hidden="true" />
            </button>
          )}
        </div>
      </div>

      {!collapsed && hasBody && (
        <div className="min-h-0 flex-1 space-y-1.5 overflow-y-auto px-3.5 pb-2.5 text-xs">
          {commandText && (
            <div
              data-anti-approval-command
              className="flex items-start gap-1.5 rounded-lg border border-line/65 bg-bg-soft px-2.5 py-1.5 font-mono text-[11px] text-ink"
            >
              <Terminal size={12} className="mt-0.5 shrink-0 text-ink-faint" aria-hidden="true" />
              <code className="min-w-0 flex-1 whitespace-pre-wrap break-all">{commandText}</code>
            </div>
          )}
          {detailText && detailText !== commandText && (
            <div className="break-all font-mono text-[11px] text-ink-muted">{detailText}</div>
          )}
          {showQuestionText && (
            <p className="text-xs text-ink">{questionText}</p>
          )}
          {hasOptionDescriptions && (
            <ul className="space-y-1 rounded-lg border border-line/55 bg-bg-soft/60 px-2.5 py-1.5 text-[11px]">
              {questionOptions.map(opt => (
                <li key={opt.id} className="text-ink-muted">
                  <span className="font-medium text-ink">{opt.label}</span>
                  {opt.description?.trim() && <span>：{opt.description.trim()}</span>}
                </li>
              ))}
            </ul>
          )}
          {approval.diff && (
            <AntiDiffView diff={approval.diff} maxHeightClass="max-h-40" />
          )}
          {approval.security_warning && (
            <p className="rounded-md border border-status-warning-line/60 bg-status-warning-soft/60 px-2 py-1 text-[11px] text-status-warning">
              {approval.security_warning}
            </p>
          )}
        </div>
      )}

      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-b-xl border-t border-line/45 bg-bg-soft/55 px-3.5 py-2">
        {isQuestion ? (
          <>
            <span className="text-[11px] text-ink-muted">
              或直接在下方输入框输入自定义回答
            </span>
            <div className="flex flex-wrap items-center justify-end gap-1.5">
              <button
                type="button"
                className="ga-btn-sm"
                disabled={pending}
                title="跳过本次提问，不选择任何预设项"
                onClick={() => onDecide('cancel')}
              >
                跳过提问
              </button>
              {questionOptions.map(opt => (
                <button
                  key={opt.id}
                  type="button"
                  className="ga-btn-sm-primary"
                  disabled={pending}
                  title={opt.description?.trim() || opt.label}
                  onClick={() => onDecide('allow', opt.id)}
                >
                  {opt.label}
                </button>
              ))}
            </div>
          </>
        ) : (
          <div className="ml-auto flex flex-wrap items-center justify-end gap-1.5">
            <button
              type="button"
              className="ga-btn-sm-danger"
              disabled={pending}
              onClick={() => onDecide('reject')}
            >
              拒绝
            </button>
            {approval.allow_always && (
              <button
                type="button"
                className="ga-btn-sm"
                disabled={pending}
                onClick={() => onDecide('allow_always', undefined, false)}
              >
                本会话始终允许
              </button>
            )}
            {approval.allow_always && persistableRule && (
              <button
                type="button"
                className="ga-btn-sm"
                disabled={pending}
                title={`将 ${persistableRule} 写入工作区 settings.json 白名单（跨会话与子代理生效）`}
                onClick={() => onDecide('allow_always', undefined, true)}
              >
                永久写入白名单
              </button>
            )}
            <button
              type="button"
              className="ga-btn-sm-primary"
              disabled={pending}
              onClick={() => onDecide('allow')}
            >
              允许一次
            </button>
          </div>
        )}
      </div>
    </section>
  )
}
