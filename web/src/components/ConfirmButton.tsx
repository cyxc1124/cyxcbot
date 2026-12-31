import { useState, type ComponentProps, type ReactNode } from 'react'
import { ConfirmDialog } from './ConfirmDialog'

type ConfirmButtonProps = Omit<ComponentProps<'button'>, 'type' | 'onClick'> & {
  dialogTitle: string
  message: ReactNode
  confirmLabel: string
  onConfirm: () => void | Promise<unknown>
}

export function ConfirmButton({
  dialogTitle,
  message,
  confirmLabel,
  onConfirm,
  disabled,
  ...button
}: ConfirmButtonProps) {
  const [state, setState] = useState<'closed' | 'open' | 'submitting'>('closed')
  const submitting = state === 'submitting'

  const confirm = async () => {
    if (state !== 'open' || disabled) return
    setState('submitting')
    try {
      await onConfirm()
    } finally {
      setState('closed')
    }
  }

  return (
    <>
      <button
        {...button}
        type="button"
        aria-haspopup="dialog"
        disabled={disabled || submitting}
        onClick={() => setState('open')}
      />
      {state !== 'closed' && (
        <ConfirmDialog
          open
          title={dialogTitle}
          message={message}
          confirmLabel={confirmLabel}
          confirmDisabled={disabled}
          loading={submitting}
          onConfirm={() => void confirm()}
          onCancel={() => setState('closed')}
        />
      )}
    </>
  )
}
