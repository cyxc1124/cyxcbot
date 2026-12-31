import { useId, useLayoutEffect, useRef, type ReactNode } from 'react'

type ConfirmDialogProps = {
  open: boolean
  title: string
  message: ReactNode
  confirmLabel?: string
  cancelLabel?: string
  error?: string
  loading?: boolean
  allowCloseWhileLoading?: boolean
  confirmDisabled?: boolean
  confirmVariant?: 'primary' | 'danger'
  onConfirm: () => void
  onCancel: () => void
}

export function ConfirmDialog({
  open,
  title,
  message,
  confirmLabel = '确认',
  cancelLabel = '取消',
  error,
  loading = false,
  allowCloseWhileLoading = false,
  confirmDisabled = false,
  confirmVariant = 'danger',
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null)
  const titleId = useId()
  useLayoutEffect(() => {
    const dialog = dialogRef.current
    if (!open || !dialog) return

    // showModal 让浏览器隔离背景控件，关闭时恢复触发按钮的焦点。
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    dialog.showModal()
    return () => {
      dialog.close()
      document.body.style.overflow = previousOverflow
    }
  }, [open])

  if (!open) return null
  const canClose = !loading || allowCloseWhileLoading

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      className="fixed inset-0 m-auto w-[calc(100%-2rem)] max-w-md overflow-visible bg-transparent p-0 text-popover-foreground backdrop:bg-black/45 backdrop:backdrop-blur-[1px]"
      onCancel={(event) => {
        event.preventDefault()
        if (canClose) onCancel()
      }}
      onClick={(event) => {
        if (canClose && event.target === event.currentTarget) onCancel()
      }}
    >
      <div className="max-h-[90dvh] space-y-5 overflow-y-auto rounded-[14px] border border-border bg-popover p-4 shadow-[var(--popover-shadow)] sm:p-6">
        <div className="space-y-2 text-left whitespace-normal">
          <h3 id={titleId} className="text-[17px] leading-6 font-semibold text-foreground">
            {title}
          </h3>
          <div className="text-sm leading-relaxed text-muted-foreground">{message}</div>
        </div>
        {error && <p role="alert" className="break-words text-sm text-[var(--status-danger-fg)]">{error}</p>}
        <div className="flex flex-wrap justify-end gap-2.5 border-t border-border pt-4">
          <button type="button" className="btn-secondary" disabled={!canClose} onClick={onCancel}>
            {cancelLabel}
          </button>
          <button type="button" className={confirmVariant === 'danger' ? 'btn-danger' : 'btn-primary'} disabled={loading || confirmDisabled} onClick={onConfirm}>
            {loading ? '处理中…' : confirmLabel}
          </button>
        </div>
      </div>
    </dialog>
  )
}
