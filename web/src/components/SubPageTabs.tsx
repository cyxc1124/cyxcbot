interface SubPageTabsProps<T extends string> {
  tabs: Record<T, string>
  value: T
  onChange: (value: T) => void
}

export function SubPageTabs<T extends string>({ tabs, value, onChange }: SubPageTabsProps<T>) {
  return (
    <div
      className="flex flex-wrap items-center gap-1 border-b border-border pb-3"
      role="tablist"
    >
      {(Object.keys(tabs) as T[]).map((key) => {
        const active = value === key
        return (
          <button
            key={key}
            type="button"
            role="tab"
            aria-selected={active}
            onClick={() => onChange(key)}
            className={`inline-flex min-h-9 items-center rounded-[7px] px-3 py-1.5 text-[13.5px] leading-5 transition-colors duration-150 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring ${
              active
                ? 'bg-muted font-semibold text-foreground'
                : 'font-medium text-muted-foreground hover:bg-hover hover:text-foreground'
            }`}
          >
            {tabs[key]}
          </button>
        )
      })}
    </div>
  )
}
