import { Icon } from './Icon'

interface LoadErrorBannerProps {
  message?: string
  onRetry?: () => void
}

export function LoadErrorBanner({
  message = '后端服务暂不可用，数据暂时无法加载',
  onRetry,
}: LoadErrorBannerProps) {
  return (
    <div
      role="alert"
      className="rounded-[10px] border border-[var(--status-warning-fg)]/20 bg-[var(--status-warning-bg)] px-3.5 py-2.5"
    >
      <div className="flex items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2 text-sm text-[var(--status-warning-fg)]">
          <Icon name="warning" className="size-4 shrink-0" />
          <p className="min-w-0 break-words">{message}</p>
        </div>
        {onRetry && (
          <button
            type="button"
            onClick={onRetry}
            className="btn-compact inline-flex shrink-0 items-center rounded-md border border-[var(--status-warning-fg)]/25 bg-background/70 px-2.5 py-1 text-xs font-medium text-[var(--status-warning-fg)] transition-colors hover:bg-background focus-visible:outline-2 focus-visible:outline-ring"
          >
            重试
          </button>
        )}
      </div>
    </div>
  )
}
