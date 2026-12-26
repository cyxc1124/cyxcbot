import { useCallback, useLayoutEffect, useRef, useState, type FormEvent } from 'react'
import { getSettings } from '../api/client'
import type { Settings } from '../api/types'
import {
  RUST_PLAYER_COMMAND_FIELDS,
  type RustPlayerCommandId,
} from '../constants/commandAliases'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import {
  buildCommandPatch,
  buildForm,
  commandSettingsDiffer,
  type CommandForm,
  type CommandFormValue,
} from '../pages/settings/commandsForm'
import { useCommandSave } from './useCommandSave'
import { useMountAsync } from './useMountAsync'

export function useRustPlayerCommands() {
  const { showToast } = useToast()
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [syncedSettings, setSyncedSettings] = useState<Settings | null>(null)
  const [form, setForm] = useState<CommandForm>({})

  const onRead = useCallback((settings: Settings) => {
    setSyncedSettings(settings)
    setForm(buildForm(settings, RUST_PLAYER_COMMAND_FIELDS))
  }, [])
  const { busy: saving, conflict, unconfirmed, submit, verify, reload } = useCommandSave(onRead, '群管命令已保存')

  const read = useRef<AbortController | null>(null)
  useLayoutEffect(() => () => read.current?.abort(), [])
  const load = useCallback(async () => {
    read.current?.abort()
    const controller = new AbortController()
    read.current = controller
    try {
      const data = await getSettings(controller.signal)
      if (controller.signal.aborted) return
      onRead(data)
      setError('')
    } catch (err) {
      if (!controller.signal.aborted) setError(formatApiError(err, '加载失败'))
    } finally {
      if (!controller.signal.aborted) setLoading(false)
    }
  }, [onRead])

  const retryLoad = useCallback(() => {
    setLoading(true)
    void load()
  }, [load])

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

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault()
    if (!syncedSettings) return
    const patch = buildCommandPatch(syncedSettings, form, RUST_PLAYER_COMMAND_FIELDS, undefined, unconfirmed)
    if ('message' in patch) return showToast(patch.type, patch.message)
    await submit(patch)
  }

  return {
    form,
    loading,
    error,
    saving,
    conflict,
    unconfirmed: !!unconfirmed,
    differs: commandSettingsDiffer(syncedSettings, RUST_PLAYER_COMMAND_FIELDS),
    verify,
    reload,
    retryLoad,
    updateField,
    handleReset,
    handleSubmit,
  }
}
