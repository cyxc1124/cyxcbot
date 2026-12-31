import type { ReactNode } from 'react'
import { AppBrand, AppFooter } from './AppBrand'
import { ThemeModeSwitch } from './ThemeModeSwitch'

export function AuthShell({ subtitle, children }: { subtitle: string; children: ReactNode }) {
  return (
    <div className="flex min-h-dvh flex-col bg-background">
      <header className="flex shrink-0 items-center justify-between gap-3 px-4 py-4 sm:px-8">
        <div className="flex items-center gap-2">
          <img
            src="/brand-avatar.png"
            alt=""
            aria-hidden="true"
            width={26}
            height={26}
            className="size-[26px] rounded-[7px] border border-border bg-background object-contain"
          />
          <span className="text-sm font-semibold tracking-[-0.015em] text-foreground">cyxcbot</span>
        </div>
        <ThemeModeSwitch />
      </header>
      <main className="flex flex-1 items-center justify-center px-4 py-8">
        <section
          className="w-full max-w-[420px] rounded-[16px] border border-border bg-card px-6 py-8 text-card-foreground sm:px-8 sm:py-9"
          aria-labelledby="auth-heading"
        >
          <h1 id="auth-heading" className="sr-only">机器草 · {subtitle}</h1>
          <div className="mb-7">
            <AppBrand subtitle={subtitle} />
          </div>
          {children}
        </section>
      </main>
      <AppFooter />
    </div>
  )
}
