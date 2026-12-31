interface ToggleSwitchProps {
  checked: boolean
  onChange: (checked: boolean) => void
  disabled?: boolean
  busy?: boolean
  ariaLabelledBy?: string
}

/** Shared switch uses high-contrast monochrome track & thumb and exposes its checked state. */
export function ToggleSwitch({ checked, onChange, disabled, busy, ariaLabelledBy }: ToggleSwitchProps) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-busy={busy || undefined}
      aria-labelledby={ariaLabelledBy}
      disabled={disabled || busy}
      onClick={(event) => {
        event.stopPropagation()
        if (!disabled && !busy) onChange(!checked)
      }}
      className={`relative inline-flex h-[26px] w-[44px] shrink-0 items-center rounded-full transition-colors duration-150 ease-out focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring ${
        checked ? 'bg-primary' : 'bg-[#DEDFE4] dark:bg-[#3A3C46]'
      } ${disabled ? 'cursor-not-allowed opacity-50' : busy ? 'cursor-wait' : 'cursor-pointer'}`}
    >
      <span
        aria-hidden
        className={`pointer-events-none absolute top-1/2 left-[3px] size-[20px] -translate-y-1/2 rounded-full transition-transform duration-150 ease-out ${
          checked
            ? 'translate-x-[18px] bg-primary-foreground'
            : 'translate-x-0 bg-white dark:bg-[#D3D4D8]'
        }`}
        style={{
          boxShadow: '0 1px 3px rgba(0, 0, 0, 0.18), 0 0 0 0.5px rgba(0, 0, 0, 0.05)',
        }}
      />
    </button>
  )
}
