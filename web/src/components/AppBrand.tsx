import type { ReactNode } from 'react'

export function AppBrand({
  compact = false,
  version = import.meta.env.VITE_BUILD_VERSION || 'dev',
  subtitle,
}: { compact?: boolean; version?: ReactNode; subtitle?: string }) {
  return (
    <div className={compact ? 'flex min-w-0 items-center gap-2.5' : 'flex flex-col items-center text-center'}>
      <img
        src="/brand-avatar.png"
        alt="机器草头像"
        width={72}
        height={72}
        className={`${compact ? 'size-7 rounded-[8px]' : 'mb-3.5 size-14 rounded-2xl'} shrink-0 border border-border bg-background object-contain`}
      />
      <div className="min-w-0">
        <div className={`flex flex-wrap items-center gap-1.5 ${compact ? '' : 'justify-center'}`}>
          <span className={`${compact ? 'text-[15px] leading-5' : 'text-[22px] leading-7'} font-semibold tracking-[-0.02em] text-foreground`}>
            机器草
          </span>
          <span
            className={`${compact ? 'px-1.5 py-px text-[10px]' : 'px-2 py-0.5 text-[11px]'} max-w-full break-all rounded-[5px] border border-border bg-muted/70 font-mono font-normal leading-tight text-muted-foreground`}
          >
            {version}
          </span>
        </div>
        {subtitle && (
          <p className={`${compact ? 'mt-0.5 text-[11px] leading-4' : 'mt-1.5 text-[13px] leading-5'} text-muted-foreground`}>
            {subtitle}
          </p>
        )}
      </div>
    </div>
  )
}

export function AppFooter() {
  return (
    <footer className="border-t border-border/60 px-4 py-4 text-center text-xs text-muted-foreground">
      © 2026 cyxcbot. All rights reserved.
    </footer>
  )
}
