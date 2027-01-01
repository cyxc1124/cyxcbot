interface PendingFiltersProps {
  search: string
  start?: string
  end?: string
  onRestore: () => void
}

export function PendingFilters({ search, start, end, onRestore }: PendingFiltersProps) {
  const applied = [
    search && `关键词「${search}」`,
    start && `从 ${start.replace('T', ' ')}`,
    end && `至 ${end.replace('T', ' ')}`,
  ].filter(Boolean).join('，')

  const unfiltered = start === undefined && end === undefined ? '未按关键词筛选' : '未按关键词或时间筛选'
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 rounded-[10px] bg-[var(--status-warning-bg)] px-3 py-2 text-xs text-[var(--status-warning-fg)]">
      <p role="status" className="min-w-0 flex-1 basis-64 leading-5 wrap-anywhere">
        筛选条件尚未应用。当前列表{applied ? `仍按${applied}筛选` : unfiltered}。
        请点击「筛选」或恢复原条件后再操作消息。
      </p>
      <button type="button" className="btn-secondary btn-compact" onClick={onRestore}>恢复原条件</button>
    </div>
  )
}
