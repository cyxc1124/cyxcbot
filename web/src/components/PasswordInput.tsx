import { useState, type InputHTMLAttributes } from 'react'
import { Icon } from './Icon'

export function PasswordInput({
  className = '',
  ...props
}: Omit<InputHTMLAttributes<HTMLInputElement>, 'type'>) {
  const [visible, setVisible] = useState(false)
  return (
    <div className="relative">
      <span className="pointer-events-none absolute inset-y-0 left-3 flex items-center text-icon-muted">
        <Icon name="lock-closed" className="size-4" />
      </span>
      <input
        {...props}
        type={visible ? 'text' : 'password'}
        className={`input h-11 pl-9 pr-11 text-sm ${className}`}
      />
      <button
        type="button"
        aria-label={visible ? '隐藏密码' : '显示密码'}
        aria-pressed={visible}
        aria-controls={props.id}
        disabled={props.disabled}
        onClick={() => setVisible((value) => !value)}
        className="absolute inset-y-0 right-0 flex w-10 items-center justify-center rounded-r-lg text-icon-muted transition-colors hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring"
      >
        <Icon name={visible ? 'eye-slash' : 'eye'} className="size-4" />
      </button>
    </div>
  )
}
