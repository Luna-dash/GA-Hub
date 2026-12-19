import { memo, type ComponentProps } from 'react'
import { createPortal } from 'react-dom'
import { RotateCw } from '@/components/ActionIcons'
import { AntiModelSelector } from '@/components/AntiModelSelector'

type Props = ComponentProps<typeof AntiModelSelector> & {
  target: HTMLDivElement | null
  loadFailed: boolean
  onRetry: () => void
}

export const AgyConversationHeader = memo(function AgyConversationHeader({ target, loadFailed, onRetry, ...selector }: Props) {
  if (!target) return null
  return createPortal(<>
    <AntiModelSelector {...selector} />
    {loadFailed && (
      <button type="button" className="ga-btn-icon h-[35px] w-[35px] rounded-[9px]" title="重试加载模型" aria-label="重试加载模型" onClick={onRetry}>
        <RotateCw size={16} aria-hidden="true" />
      </button>
    )}
  </>, target)
})
