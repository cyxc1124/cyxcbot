import { useState, type ComponentProps } from 'react'
import { Icon } from './Icon'
import { ValidatedInput } from './ValidatedForm'

export function PasswordInput({
  className = '',
  secretLabel,
  ...props
}: Omit<ComponentProps<typeof ValidatedInput>, 'type'> & { secretLabel?: string }) {
  const [visible, setVisible] = useState(false)
  if (secretLabel && visible && !props.value) setVisible(false)
  return (
    <div className="relative">
      <span className="pointer-events-none absolute top-0 left-3 flex h-11 items-center text-icon-muted">
        <Icon name="lock-closed" className="size-4" />
      </span>
      <ValidatedInput
        {...props}
        type={visible ? 'text' : 'password'}
        className={`input h-11 pl-9 pr-11 text-sm ${className}`}
      />
      <button
        type="button"
        aria-label={(visible ? '隐藏' : '显示') + (secretLabel ?? '密码')}
        aria-pressed={visible}
        aria-controls={props.id}
        disabled={props.disabled || (!!secretLabel && !props.value)}
        onClick={() => setVisible((value) => !value)}
        className="absolute top-0 right-0 flex h-11 w-10 items-center justify-center rounded-r-lg text-icon-muted transition-colors hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring"
      >
        <Icon name={visible ? 'eye-slash' : 'eye'} className="size-4" />
      </button>
    </div>
  )
}
