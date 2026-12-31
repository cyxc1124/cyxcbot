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
      className="fixed inset-0 m-auto w-[calc(100%-1.5rem)] max-w-md overflow-visible bg-transparent p-0 backdrop:bg-black/45 backdrop:backdrop-blur-[1px]"
      onKeyDown={keepFocusInside}
      onCancel={(event) => {
        event.preventDefault()
        onDismiss()
      }}
      onClick={(event) => {
        if (event.target === event.currentTarget) onDismiss()
      }}
    >
      <div className="max-h-[calc(100dvh-2rem)] space-y-4 overflow-y-auto rounded-[14px] border border-border bg-popover p-5 text-popover-foreground shadow-[var(--popover-shadow)] sm:p-6">
        <div className="flex items-start justify-between gap-3">
          <div className="flex min-w-0 items-center gap-2.5">
            <span className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-[var(--status-warning-bg)] text-[var(--status-warning-fg)]">
              <Icon name="warning" className="size-4" />
            </span>
            <h3 id="push-backlog-modal-title" className="text-[17px] leading-6 font-semibold text-foreground">
              有积压消息尚未发送
            </h3>
          </div>
          <button
            type="button"
            className="inline-flex size-8 shrink-0 items-center justify-center rounded-[7px] text-icon-muted transition-colors duration-150 hover:bg-hover hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
            aria-label="关闭"
            onClick={onDismiss}
          >
            <Icon name="x" className="size-4" />
          </button>
        </div>

        <p id="push-backlog-modal-body" aria-live="polite" className="text-sm leading-6 text-body tabular-nums">
          还有 {count} 条消息等待你处理。你可以前往「待发送」选择补发、保留或忽略。
        </p>

        <div className="flex flex-wrap justify-end gap-2.5 border-t border-border pt-4">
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
