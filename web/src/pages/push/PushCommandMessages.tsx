import type { PushQueueItem } from '../../api/types'

export function PushCommandMessages({ items }: { items: PushQueueItem[] }) {
  return (
    <div className="space-y-1.5 text-xs">
      <p className="font-medium text-foreground">原命令中的消息</p>
      <ul className="max-h-36 divide-y divide-border/70 overflow-y-auto rounded-[9px] border border-border bg-surface-subtle px-3">
        {items.map(item => (
          <li key={item.id} className="space-y-0.5 py-2 break-words">
            <span className="block font-medium text-foreground tabular-nums break-all">
              消息 #{item.id} · 来源 {item.source_name || item.source_key}
            </span>
            <p className="text-muted-foreground break-words">
              {item.summary || `事件 ID ${item.event_id}`}
            </p>
          </li>
        ))}
      </ul>
    </div>
  )
}
