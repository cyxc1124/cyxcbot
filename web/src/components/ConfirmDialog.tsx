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
      className="fixed inset-0 m-auto w-[calc(100%-2rem)] max-w-md overflow-visible bg-transparent backdrop:bg-background/80 backdrop:backdrop-blur-xs"
      onCancel={(event) => {
        event.preventDefault()
        if (canClose) onCancel()
      }}
      onClick={(event) => {
        if (canClose && event.target === event.currentTarget) onCancel()
      }}
    >
      <div className="card max-h-[90dvh] space-y-5 overflow-y-auto shadow-xl">
        <div className="space-y-2">
          <h3 id={titleId} className="text-lg font-semibold text-foreground">
            {title}
          </h3>
          <div className="text-sm text-muted-foreground">{message}</div>
        </div>
        {error && <p role="alert" className="break-words text-sm text-red-600 dark:text-red-400">{error}</p>}
        <div className="flex justify-end gap-3">
          <button type="button" className="btn-secondary" disabled={!canClose} onClick={onCancel}>
            {cancelLabel}
          </button>
          <button type="button" className="btn-danger" disabled={loading || confirmDisabled} onClick={onConfirm}>
            {loading ? '处理中…' : confirmLabel}
          </button>
        </div>
      </div>
    </dialog>
  )
}
