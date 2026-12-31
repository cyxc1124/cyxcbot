import { useSyncExternalStore } from 'react'
import { getSavedThemeMode, setThemeMode, subscribeThemeMode, type ThemeMode } from '../lib/theme'
import { Icon } from './Icon'

const modes: { value: ThemeMode; label: string; icon?: 'sun' | 'moon' }[] = [
  { value: 'system', label: '跟随系统' },
  { value: 'light', label: '白色', icon: 'sun' },
  { value: 'dark', label: '黑色', icon: 'moon' },
]

export function ThemeModeSwitch() {
  const mode = useSyncExternalStore(subscribeThemeMode, getSavedThemeMode, () => 'light')
  return (
    <div
      role="group"
      aria-label="颜色模式"
      className="inline-flex shrink-0 items-center gap-0.5 rounded-lg border border-input bg-surface-subtle p-0.5"
    >
      {modes.map(({ value, label, icon }) => {
        const active = mode === value
        return (
          <button
            key={value}
            type="button"
            aria-label={label}
            aria-pressed={active}
            title={label}
            onClick={() => setThemeMode(value)}
            className={`inline-flex h-7 min-w-7 items-center justify-center rounded-[6px] px-1.5 text-xs font-medium transition-[background-color,color,box-shadow] duration-150 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring sm:h-8 sm:min-w-8 sm:px-2 ${
              active
                ? 'bg-background text-foreground shadow-[var(--control-shadow)]'
                : 'text-muted-foreground hover:bg-hover hover:text-foreground'
            }`}
          >
            {icon ? (
              <Icon name={icon} className="size-3.5" />
            ) : (
              <span className="px-0.5 whitespace-nowrap">
                <span className="theme-follow-prefix">跟随</span>系统
              </span>
            )}
          </button>
        )
      })}
    </div>
  )
}
