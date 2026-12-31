interface ResourceUsageCardProps {
  label: string
  /** Normalized 0-100 value for progress bar width and color */
  percent: number | null | undefined
  detail?: string
  /** Override the displayed number (e.g. "180.0%") when percent is a normalized ratio */
  displayValue?: string
}

function barColor(percent: number): string {
  if (percent >= 85) return 'bg-[var(--status-danger-fg)]'
  if (percent >= 60) return 'bg-[var(--status-warning-fg)]'
  return 'bg-[var(--chart-blue)]'
}

function statusTone(percent: number): string {
  if (percent >= 85) return 'text-[var(--status-danger-fg)]'
  if (percent >= 60) return 'text-[var(--status-warning-fg)]'
  return 'text-foreground'
}

export function ResourceUsageCard({ label, percent, detail, displayValue }: ResourceUsageCardProps) {
  const pct = percent ?? null
  const clamped = pct !== null ? Math.min(100, Math.max(0, pct)) : null

  return (
    <div className="record-card flex flex-col gap-3">
      <div className="flex items-baseline justify-between gap-3">
        <p className="text-[13px] font-medium text-muted-foreground">{label}</p>
        <p
          className={`text-[22px] leading-7 font-semibold tracking-[-0.02em] tabular-nums ${
            clamped !== null ? statusTone(clamped) : 'text-foreground'
          }`}
        >
          {displayValue ?? (clamped !== null ? `${clamped.toFixed(1)}%` : '—')}
        </p>
      </div>

      {clamped !== null && (
        <div
          className="h-1.5 w-full overflow-hidden rounded-full bg-muted"
          role="progressbar"
          aria-valuenow={Number(clamped.toFixed(1))}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-label={label}
        >
          <div
            className={`h-full rounded-full transition-[width] duration-300 ease-out ${barColor(clamped)}`}
            style={{ width: `${clamped}%` }}
          />
        </div>
      )}

      {detail && (
        <p className="border-t border-border/70 pt-2 text-xs leading-5 text-muted-foreground tabular-nums">
          {detail}
        </p>
      )}
    </div>
  )
}
