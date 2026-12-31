import { useCallback, useMemo, useState, type FormEvent } from 'react'
import { getSettings, patchSettings } from '../api/client'
import type { CommandAliasEntry, Settings } from '../api/types'
import {
  RUST_PLAYER_COMMAND_FIELDS,
  type RustPlayerCommandId,
} from '../constants/commandAliases'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { createRetryHandler } from '../utils/retryLoad'
import {
  buildForm,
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

  const handleSubmit = useCallback(
    async (event: FormEvent) => {
      event.preventDefault()
      if (!savedForm || loading || error || saving) return

      const payload: Record<string, Partial<CommandAliasEntry>> = {}
      for (const field of RUST_PLAYER_COMMAND_FIELDS) {
        const value = form[field.id]
        const previous = savedForm[field.id]
        if (!value || !previous) continue
        const triggers = parseLines(value.text)
        if (value.enabled && triggers.length === 0) {
          showToast('error', `「${field.label}」已启用但未填写触发词`)
          return
        }
        const change: Partial<CommandAliasEntry> = {}
        if (value.enabled !== previous.enabled) change.enabled = value.enabled
        if (triggers.join('\n') !== previous.text) change.triggers = triggers
        if (Object.keys(change).length) payload[field.id] = change
      }
      if (!Object.keys(payload).length) {
        showToast('info', '群管命令没有变化')
        return
      }

      setSaving(true)
      try {
        const updated = await patchSettings({ command_aliases: payload })
        applySettings(updated)
        showToast('success', '群管命令已保存')
      } catch (err) {
        showToast('error', formatApiError(err, '保存失败'))
      } finally {
        setSaving(false)
      }
    },
    [applySettings, error, form, loading, savedForm, saving, showToast],
  )

  return {
    form,
    loading,
    error,
    saving,
    retryLoad,
    updateField,
    handleReset,
    handleSubmit,
  }
}
