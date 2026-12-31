import { useToast } from '../contexts/ToastContext'
import { Icon } from './Icon'

const typeStyles = {
  success: 'border-[var(--status-success-fg)]/20 bg-[var(--status-success-bg)] text-[var(--status-success-fg)]',
  error: 'border-[var(--status-danger-fg)]/20 bg-[var(--status-danger-bg)] text-[var(--status-danger-fg)]',
  info: 'border-border bg-popover text-popover-foreground',
}

export function ToastContainer() {
  const { toasts, dismissToast } = useToast()

  if (toasts.length === 0) return null

  return (
    <div
      aria-live="polite"
      className="pointer-events-none fixed top-4 left-1/2 z-50 flex w-full max-w-md -translate-x-1/2 flex-col items-stretch gap-2 px-4"
    >
      {toasts.map((toast) => (
        <div
          key={toast.id}
          className={`pointer-events-auto flex items-center justify-between gap-3 rounded-[10px] border px-3.5 py-2.5 text-sm font-medium shadow-[var(--popover-shadow)] ${typeStyles[toast.type]}`}
        >
          <span className="min-w-0 break-words">{toast.message}</span>
          <button
            type="button"
            onClick={() => dismissToast(toast.id)}
            className="inline-flex size-6 shrink-0 items-center justify-center rounded-md opacity-70 transition-opacity hover:opacity-100 focus-visible:outline-2 focus-visible:outline-ring"
            aria-label="关闭"
          >
            <Icon name="x" className="size-3.5" />
          </button>
        </div>
      ))}
    </div>
  )
}
