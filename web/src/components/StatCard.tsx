import type { ReactNode } from 'react'

type SubtitleItem = string | ReactNode

interface StatCardProps {
  title: string
  value: string | number
  subtitle?: SubtitleItem | SubtitleItem[]
}

export function StatCard({ title, value, subtitle }: StatCardProps) {
  const subtitles = subtitle ? (Array.isArray(subtitle) ? subtitle : [subtitle]) : []

  return (
    <div className="metric-card flex flex-col justify-between gap-2">
      <p className="text-[13px] font-medium text-muted-foreground">{title}</p>
      <p className="text-[26px] leading-8 font-semibold tracking-[-0.025em] tabular-nums text-foreground">
        {value}
      </p>
      {subtitles.length > 0 && (
        <div className="space-y-0.5">
          {subtitles.map((line, index) => (
            <p key={typeof line === 'string' ? line : index} className="text-xs leading-5 text-muted-foreground">
              {line}
            </p>
          ))}
        </div>
      )}
    </div>
  )
}
