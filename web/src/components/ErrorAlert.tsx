import { Icon } from './Icon'

interface ErrorAlertProps {
  message: string
  onRetry?: () => void
}

export function ErrorAlert({ message, onRetry }: ErrorAlertProps) {
  return (
    <div
      role="alert"
      className="rounded-[10px] border border-[var(--status-danger-fg)]/20 bg-[var(--status-danger-bg)] px-3.5 py-3"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-2 text-sm text-[var(--status-danger-fg)]">
          <Icon name="warning" className="mt-0.5 size-4 shrink-0" />
          <p className="min-w-0 break-words">{message}</p>
        </div>
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="btn-compact inline-flex shrink-0 items-center rounded-md border border-[var(--status-danger-fg)]/25 bg-background/70 px-2.5 py-1 text-xs font-medium text-[var(--status-danger-fg)] transition-colors hover:bg-background focus-visible:outline-2 focus-visible:outline-ring"
          >
            重试
          </button>
        )}
      </div>
    </div>
  )
}
