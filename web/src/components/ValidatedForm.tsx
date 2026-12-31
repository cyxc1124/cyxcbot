import {
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentProps,
  type FormEvent,
  type InvalidEvent,
} from 'react'
import { fieldErrorMessage } from '../utils/fieldErrorMessage'

export function ValidatedForm({ onSubmit, ...props }: ComponentProps<'form'>) {
  return (
    <form
      {...props}
      noValidate
      onSubmit={(event) => {
        const form = event.currentTarget
        // checkValidity 触发各字段的 invalid 事件，但不会显示浏览器的校验气泡。
        if (!form.checkValidity()) {
          event.preventDefault()
          form.querySelector<HTMLElement>('input:invalid, textarea:invalid, select:invalid')?.focus()
          return
        }
        onSubmit?.(event)
      }}
    />
  )
}

type Field = HTMLInputElement | HTMLTextAreaElement

function useFieldError<T extends Field>(value: ComponentProps<'input'>['value'], describedBy?: string) {
  const ref = useRef<T>(null)
  const errorId = useId()
  const [message, setMessage] = useState('')

  // 放弃修改或重置筛选时，受控值的变化不会触发 input 事件。
  useLayoutEffect(() => {
    const field = ref.current
    if (!field || !message) return
    const form = field.form
    const clear = () => setMessage('')
    if (!field.willValidate || field.validity.valid) {
      clear()
      return
    }
    form?.addEventListener('reset', clear)
    return () => form?.removeEventListener('reset', clear)
  }, [message, value])

  return {
    attributes: {
      ref,
      'aria-invalid': message ? true : undefined,
      'aria-describedby': message ? [describedBy, errorId].filter(Boolean).join(' ') : describedBy,
      onInvalid(event: InvalidEvent<Field>) {
        event.preventDefault()
        setMessage(fieldErrorMessage(event.currentTarget))
      },
      onInput(event: FormEvent<Field>) {
        if (message) setMessage(fieldErrorMessage(event.currentTarget))
      },
    },
    error: message && (
      <span role="alert" id={errorId} className="mt-1 block text-xs leading-5 text-[var(--status-danger-fg)]">
        {message}
      </span>
    ),
  }
}

export function ValidatedInput(props: Omit<ComponentProps<'input'>, 'ref' | 'onInput' | 'onInvalid'>) {
  const { attributes, error } = useFieldError<HTMLInputElement>(props.value, props['aria-describedby'])
  return (
    <>
      <input {...props} {...attributes} />
      {error}
    </>
  )
}

export function ValidatedTextarea(props: Omit<ComponentProps<'textarea'>, 'ref' | 'onInput' | 'onInvalid'>) {
  const { attributes, error } = useFieldError<HTMLTextAreaElement>(props.value, props['aria-describedby'])
  return (
    <>
      <textarea {...props} {...attributes} />
      {error}
    </>
  )
}
