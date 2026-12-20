import type { KeyboardEvent } from 'react'
import { Icon } from './Icon'

interface PushBacklogModalProps {
  open: boolean
  count: number
  onGoToQueue: () => void
  onDismiss: () => void
}

// 在移除元素之前关闭原生对话框，让浏览器恢复打开前的焦点。
function showBacklogModal(dialog: HTMLDialogElement | null) {
  if (!dialog) return
  const previousOverflow = document.body.style.overflow
  dialog.showModal()
  document.body.style.overflow = 'hidden'
  return () => {
    dialog.close()
    document.body.style.overflow = previousOverflow
  }
}

function keepFocusInside(event: KeyboardEvent<HTMLDialogElement>) {
  if (event.key === 'Escape') event.stopPropagation()
  if (event.key !== 'Tab') return
  const buttons = event.currentTarget.querySelectorAll('button')
  const first = buttons[0]
  const last = buttons[buttons.length - 1]
  if (event.target === (event.shiftKey ? first : last) || event.target === event.currentTarget) {
    event.preventDefault()
    const next = event.shiftKey ? last : first
    next.focus()
  }
}

export function PushBacklogModal({
  open,
  count,
  onGoToQueue,
  onDismiss,
}: PushBacklogModalProps) {
  if (!open || count <= 0) return null

  return (
    <dialog
      ref={showBacklogModal}
      role="dialog"
      aria-modal="true"
      aria-labelledby="push-backlog-modal-title"
      aria-describedby="push-backlog-modal-body"
      className="fixed inset-0 m-auto w-[calc(100%-2rem)] max-w-md overflow-visible bg-transparent backdrop:bg-background/80 backdrop:backdrop-blur-xs"
      onKeyDown={keepFocusInside}
      onCancel={(event) => {
        event.preventDefault()
        onDismiss()
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget) onDismiss()
      }}
    >
      <div className="card max-h-[90dvh] space-y-5 overflow-y-auto shadow-xl">
        <div className="flex items-start justify-between gap-3">
          <h3 id="push-backlog-modal-title" className="text-lg font-semibold text-foreground">
            有积压消息尚未发送
          </h3>
          <button
            type="button"
            className="btn-ghost -mt-1 -mr-2 min-h-8 px-2"
            aria-label="关闭"
            onClick={onDismiss}
          >
            <Icon name="x" className="size-4" />
          </button>
        </div>

        <p id="push-backlog-modal-body" aria-live="polite" className="text-sm leading-6 text-muted-foreground">
          还有 {count} 条消息等待你处理。你可以前往「待发送」选择补发、保留或忽略。
        </p>

        <div className="flex flex-wrap justify-end gap-3">
          <button type="button" className="btn-secondary" onClick={onDismiss}>
            稍后处理
          </button>
          <button type="button" className="btn-primary" onClick={onGoToQueue}>
            前往处理
          </button>
        </div>
      </div>
    </dialog>
  )
}
