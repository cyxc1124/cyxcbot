import { useCallback, useMemo, useState, type FormEvent } from 'react'
import { getSettings, patchSettings } from '../api/client'
import type { Settings } from '../api/types'
import {
  RUST_PLAYER_COMMAND_FIELDS,
  type RustPlayerCommandId,
} from '../constants/commandAliases'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { createRetryHandler } from '../utils/retryLoad'
import {
  buildForm,
  commandChanges,
  parseLines,
  type CommandForm,
  type CommandFormValue,
} from '../pages/settings/commandsForm'
import { useMountAsync } from './useMountAsync'

export function useRustPlayerCommands() {
  const { showToast } = useToast()
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [savedForm, setSavedForm] = useState<CommandForm | null>(null)
  const [form, setForm] = useState<CommandForm>({})

  const [saveError, setSaveError] = useState('')
  const applySettings = useCallback((settings: Settings) => {
    const next = buildForm(settings, RUST_PLAYER_COMMAND_FIELDS)
    setSavedForm(next)
    setForm(next)
  }, [])

  const load = useCallback(async () => {
    try {
      applySettings(await getSettings())
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载失败') || '加载失败')
    } finally {
      setLoading(false)
    }
  }, [applySettings])

  const retryLoad = useMemo(() => createRetryHandler(load, setLoading), [load])

  useMountAsync(load)

  const updateField = (id: RustPlayerCommandId, patch: Partial<CommandFormValue>) => {
    setForm((current) => ({
      ...current,
      [id]: { ...current[id]!, ...patch },
    }))
  }

  const handleReset = (id: RustPlayerCommandId) => {
    const field = RUST_PLAYER_COMMAND_FIELDS.find((item) => item.id === id)
    if (!field) return
    updateField(id, { enabled: true, text: field.defaultTriggers.join('\n') })
  }

  const payload = useMemo(() => commandChanges(form, savedForm), [form, savedForm])
  const dirty = Object.keys(payload).length > 0

  const handleSubmit = useCallback(
    async (event: FormEvent) => {
      event.preventDefault()
      if (!savedForm || loading || error || saving) return
      if (!dirty) {
        showToast('info', '群管命令没有变化')
        return
      }

      setSaveError('')
      for (const field of RUST_PLAYER_COMMAND_FIELDS) {
        const value = form[field.id]
        if (value?.enabled && parseLines(value.text).length === 0) {
          setSaveError(`「${field.label}」已启用但未填写触发词`)
          showToast('error', `「${field.label}」已启用但未填写触发词`)
          return
        }
      }

      setSaving(true)
      try {
        const updated = await patchSettings({ command_aliases: payload })
        applySettings(updated)
        showToast('success', '群管命令已保存')
      } catch (err) {
        setSaveError(formatApiError(err, '保存失败'))
      } finally {
        setSaving(false)
      }
    },
    [applySettings, dirty, error, form, loading, payload, savedForm, saving, showToast],
  )

  return {
    form,
    dirty,
    saveError,
    discard: () => {
      if (savedForm) setForm(savedForm)
      setSaveError('')
    },
    loading,
    error,
    saving,
    retryLoad,
    updateField,
    handleReset,
    handleSubmit,
  }
}
