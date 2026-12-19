import { useEffect, useRef } from 'react'
import { Icon } from './Icon'

interface PushBacklogModalProps {
  open: boolean
  count: number
  onGoToQueue: () => void
  onDismiss: () => void
}

export function PushBacklogModal({
  open,
  count,
  onGoToQueue,
  onDismiss,
}: PushBacklogModalProps) {
  const visible = open && count > 0
  const dialogRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    if (!visible) return

    const previouslyFocused =
      document.activeElement instanceof HTMLElement ? document.activeElement : null
    dialogRef.current?.focus()

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        onDismiss()
      }
    }

    document.addEventListener('keydown', onKeyDown)
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'

    return () => {
      document.removeEventListener('keydown', onKeyDown)
      document.body.style.overflow = previousOverflow
      if (previouslyFocused && document.contains(previouslyFocused)) {
        previouslyFocused.focus()
      }
    }
  }, [onDismiss, visible])

  if (!visible) return null

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center p-4"
      role="presentation"
      onClick={onDismiss}
    >
      <div className="absolute inset-0 bg-background/80 backdrop-blur-xs" />
      <div
        ref={dialogRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby="push-backlog-modal-title"
        aria-describedby="push-backlog-modal-body"
        className="card relative z-10 w-full max-w-md space-y-5 shadow-xl outline-none"
        onClick={(event) => event.stopPropagation()}
      >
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

        <p id="push-backlog-modal-body" className="text-sm leading-6 text-muted-foreground">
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
    </div>
  )
}
