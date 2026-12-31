interface PaginationProps {
  page: number
  pageSize: number
  total: number
  onPageChange: (page: number) => void
}

export function Pagination({ page, pageSize, total, onPageChange }: PaginationProps) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize))
  const from = total === 0 ? 0 : (page - 1) * pageSize + 1
  const to = Math.min(page * pageSize, total)

  return (
    <div className="flex flex-wrap items-center justify-between gap-3 pt-1 text-xs text-muted-foreground tabular-nums">
      <span>
        显示 {from}–{to}，共 {total} 条
      </span>
      <div className="flex items-center gap-1.5">
        <button
          type="button"
          className="btn-secondary btn-compact"
          disabled={page <= 1}
          onClick={() => onPageChange(page - 1)}
        >
          上一页
        </button>
        <span className="px-2 text-xs font-medium text-body">
          第 {page} / {totalPages} 页
        </span>
        <button
          type="button"
          className="btn-secondary btn-compact"
          disabled={page >= totalPages}
          onClick={() => onPageChange(page + 1)}
        >
          下一页
        </button>
      </div>
    </div>
  )
}
