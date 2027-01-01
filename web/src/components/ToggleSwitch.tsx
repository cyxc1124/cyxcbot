import { useEffect, useState } from 'react'

interface ToggleSwitchProps {
  checked: boolean
  onChange: (checked: boolean) => void | Promise<boolean | void>
  immediate?: boolean
  disabled?: boolean
  busy?: boolean
  ariaLabelledBy?: string
}

type Feedback = { requested: boolean; phase: 'saving' | 'saved' | 'failed' }

function ImmediateSwitch({ onChange, busy, ...props }: ToggleSwitchProps) {
  const [feedback, setFeedback] = useState<Feedback | null>(null)
  const pending = feedback?.phase === 'saving'
  const failed = feedback?.phase === 'failed'
  // 另一项操作（如批量关闭）改变状态后，不再展示本次保存的结果。
  const matches = feedback && (pending || (feedback.requested === props.checked) !== failed)

  useEffect(() => {
    if (!feedback || pending) return
    const timer = window.setTimeout(() => setFeedback(null), failed ? 4500 : 1800)
    return () => window.clearTimeout(timer)
  }, [feedback, pending, failed])

  const save = async (requested: boolean) => {
    setFeedback({ requested, phase: 'saving' })
    try {
      const result = await onChange(requested)
      setFeedback({ requested, phase: result === false ? 'failed' : 'saved' })
    } catch {
      setFeedback({ requested, phase: 'failed' })
    }
  }

  return (
    <span className="inline-flex shrink-0 flex-col items-center gap-1">
      <ToggleSwitch {...props} busy={pending || busy} onChange={save} />
      {matches && (
        <span
          role="status"
          className={`whitespace-nowrap text-[11px] leading-4 ${pending ? 'text-muted-foreground' : failed ? 'text-[var(--status-danger-fg)]' : 'text-[var(--status-success-fg)]'}`}
        >
          {pending ? '保存中…' : failed ? '保存失败，已恢复' : '已保存'}
        </span>
      )}
    </span>
  )
}

/** Shared switch uses high-contrast monochrome track & thumb and exposes its checked state. */
export function ToggleSwitch({ immediate, ...props }: ToggleSwitchProps) {
  if (immediate) return <ImmediateSwitch {...props} />
  const { checked, onChange, disabled, busy, ariaLabelledBy } = props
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
