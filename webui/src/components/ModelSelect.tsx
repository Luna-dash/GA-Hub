import { type ButtonHTMLAttributes } from 'react'
import clsx from 'clsx'
import { ThemedSelect } from './ThemedSelect'
import { SessionChannelIcon, sessionChannel } from './SessionChannelIcon'
import '@/styles/model-select.css'

interface ModelOption { key: string; name: string }
interface CommonModelSelectProps extends Omit<ButtonHTMLAttributes<HTMLButtonElement>, 'onChange' | 'value'> {
  llms: ReadonlyArray<ModelOption>
}
interface MainModelSelectProps extends CommonModelSelectProps {
  value: string | undefined
  onChange: (llmKey: string) => void
}

export function modelPresentation(name: string) {
  const slash = name.indexOf('/')
  const type = slash < 0 ? '' : name.slice(0, slash)
  const channel = sessionChannel(type)
  return { channel, label: channel ? name.slice(slash + 1) || name : name }
}

function ModelMark({ name }: { name: string }) {
  const { channel } = modelPresentation(name)
  return (
    <span className={clsx('model-select-mark', channel && `model-select-mark--${channel}`)}>
      <SessionChannelIcon type={channel ?? ''} />
    </span>
  )
}

function ModelSelect({ llms, value, onChange, fixedWidth, ...props }: CommonModelSelectProps & {
  value: string; onChange: (key: string) => void; fixedWidth?: boolean
}) {
  return <ThemedSelect {...props} options={llms} value={value} onChange={onChange}
    fixedWidth={fixedWidth}
    disabled={props.disabled || llms.length === 0}
    displayName={(option) => modelPresentation(option.name).label}
    placeholder={llms.length ? '选择模型' : '暂无模型'}
    renderMark={(option) => <ModelMark name={option?.name ?? ''} />} />
}

export function MainModelSelect({ value, onChange, className, ...props }: MainModelSelectProps) {
  return <ModelSelect {...props} fixedWidth className={clsx('w-[216px] max-w-full', className)} value={value ?? ''} onChange={onChange} />
}
