import type { ReactNode } from 'react'

interface SaveActionsProps {
  dirty: boolean
  busy: boolean
  error?: string
  onDiscard?: () => void
  sticky?: boolean
  children: ReactNode
}

/** 每个编辑区只操作自己的草稿。长表单在所在编辑区内吸底。 */
export function SaveActions({ dirty, busy, error, onDiscard, sticky, children }: SaveActionsProps) {
  return (
    <div className={sticky ? 'save-bar' : 'space-y-2'}>
      {error && (
        <p role="alert" className="max-h-28 overflow-y-auto break-words rounded-lg bg-[var(--status-danger-bg)] px-3 py-2 text-sm text-[var(--status-danger-fg)]">
          {error}
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        {dirty && <span role="status" className="badge-warning mr-auto">有未保存修改</span>}
        <div className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-2">
          {dirty && onDiscard && (
            <button type="button" className="btn-secondary" disabled={busy} onClick={onDiscard}>放弃修改</button>
          )}
          {children}
        </div>
      </div>
    </div>
  )
}
