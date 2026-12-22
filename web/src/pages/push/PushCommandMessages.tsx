import type { PushQueueItem } from '../../api/types'

export function PushCommandMessages({ items }: { items: PushQueueItem[] }) {
  return (
    <div className="space-y-1">
      <p className="font-medium text-foreground">原命令中的消息</p>
      <ul className="max-h-32 divide-y divide-border overflow-auto rounded-lg border border-border px-3">
        {items.map(item => (
          <li key={item.id} className="break-words py-2">
            <span className="font-medium text-foreground">消息 #{item.id} · 来源 {item.source_name || item.source_key}</span>
            <p>{item.summary || `事件 ID ${item.event_id}`}</p>
          </li>
        ))}
      </ul>
    </div>
  )
}
