import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ApiClientError, cancelPushSettingsCommand, getPushSettings, updatePushSettings } from '../../api/client'
import type { PushSettings, PushSettingsCommand, PushSettingsValues } from '../../api/types'
import { useAuth } from '../../contexts/AuthContext'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { usePendingPushSettings } from './pendingPushSettings'
import { createCommandId, validatePushSettingsInput } from './pushHelpers'

const interval = 'push_target_interval_seconds'
const rate = 'push_auto_rate_limit_enabled'
const timeout = 'dynamic_online_push_timeout_minutes'
const fields = [interval, rate, timeout] as const
type Field = keyof PushSettingsValues
type Draft = {
  [K in Field]?: {
    raw: K extends typeof rate ? boolean : string
    original: PushSettingsValues[K]
    restoredFrom?: string
  }
}

function matches(value: string | boolean, saved: number | boolean) {
  return typeof value === 'boolean'
    ? value === saved
    : /^\d+$/.test(value) && Number(value) === saved
}

function pick(values: PushSettingsValues, keys: readonly Field[]): Partial<PushSettingsValues> {
  return Object.fromEntries(keys.map(key => [key, values[key]]))
}

function restoreDraft(command?: PushSettingsCommand): Draft {
  // A reload command carries saved settings, not edits made by this administrator.
  if (!command?.expected || command.expected_version !== undefined) return {}
  return Object.fromEntries(fields.flatMap(key => {
    const value = command[key]
    const original = command.expected?.[key]
    if (value === undefined || original === undefined) return []
    return [[key, { raw: key === rate ? value : String(value), original, restoredFrom: command.command_id }]]
  }))
}

export function isSynced(settings: PushSettings) {
  return settings.push_synced && settings.push_version === settings.push_effective_version &&
    fields.every(key => settings[key] === settings.push_effective[key])
}

export function usePushSettingsEditor() {
  const { showToast } = useToast()
  const { user } = useAuth()
  const requests = usePendingPushSettings(user!.username)
  const pending = requests.current?.command
  const cancelling = requests.current?.cancelling
  const client = useQueryClient()
  // A detached receipt may predate a later admin's update. Fetch a new snapshot
  // even if the previous read is still in flight, keeping the draft's own baselines.
  const [editor, setEditor] = useState(() => ({ id: createCommandId(), revision: requests.revision }))
  const queryKey = ['push-settings-editor', editor.id, requests.revision]
  const mounted = useRef(true)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => getPushSettings(signal),
    networkMode: 'always',
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    retry: false,
  })
  const mutation = useMutation({
    mutationFn: (command: PushSettingsCommand) => updatePushSettings(command),
    networkMode: 'always',
    retry: false,
  })
  const cancellation = useMutation({ mutationFn: cancelPushSettingsCommand, networkMode: 'always', retry: false })
  const saved = query.data
  const [draft, setDraft] = useState<Draft>(() => restoreDraft(pending))
  const [warning, setWarning] = useState<'read' | 'confirm'>()
  const [error, setError] = useState('')
  const locked = useRef(false)
  const busy = query.isFetching || mutation.isPending || cancellation.isPending
  const intervalRaw = draft[interval]?.raw ?? String(saved?.[interval] ?? '')
  const timeoutRaw = draft[timeout]?.raw ?? String(saved?.[timeout] ?? '')
  const autoRateLimit = draft[rate]?.raw ?? saved?.[rate] ?? false
  const values = { [interval]: Number(intervalRaw), [timeout]: Number(timeoutRaw), [rate]: autoRateLimit }
  const edited = fields.filter(key => draft[key] && values[key] !== saved?.[key])
  // 已提交、等待核实的命令可以恢复，只保护尚未提交的输入。
  const dirty = fields.some(key => {
    const entry = draft[key]
    const baseline = pending?.[key] ?? saved?.[key]
    return entry && baseline !== undefined && !matches(entry.raw, baseline)
  })
  const changed = edited.some(key => draft[key]?.original !== saved?.[key])
  const conflict = warning ?? (changed ? 'confirm' : undefined)
  const reloading = pending?.expected_version !== undefined
  const retry = pending && !cancelling && (reloading || (
    fields.every(key => pending[key] === undefined || pending[key] === values[key]) &&
    edited.every(key => pending[key] !== undefined)
  ))

  function edit(key: Field, value: string | boolean) {
    if (!saved) return
    const reset = !locked.current && pending?.[key] === undefined && matches(value, saved[key])
    setDraft(previous => ({
      ...previous,
      [key]: reset ? undefined : {
        raw: value,
        // A new edit uses the value seen here, not the old request's precondition.
        original: previous[key]?.restoredFrom ? saved[key] : previous[key]?.original ?? saved[key],
      },
    }))
    setError('')
  }

  // Only an acknowledged write may advance a late edit of the same field.
  function accept(keys: readonly Field[], applied?: PushSettingsCommand) {
    setDraft(previous => {
      const next = { ...previous }
      for (const key of keys) {
        const field = previous[key]
        if (field === draft[key]) delete next[key]
        else if (field && applied?.[key] !== undefined) {
          Object.assign(next, { [key]: { ...field, original: applied[key] } })
        }
      }
      return next
    })
  }

  function acceptMatching(current: PushSettings, committedId?: string) {
    accept(fields.filter(key => {
      const field = draft[key]
      return field && (matches(field.raw, current[key]) || (committedId && field.restoredFrom === committedId))
    }))
  }

  // The fresh read may already contain another admin's rollback. A committed
  // field must retire even then, while a rejected edit still needs confirmation.
  if (saved && editor.revision !== requests.revision) {
    const { receipt } = requests
    setEditor({ ...editor, revision: requests.revision })
    acceptMatching(saved, receipt?.outcome === 'committed' ? receipt.id : undefined)
    if (receipt?.outcome === 'conflict' && edited.some(key => draft[key]?.restoredFrom === receipt.id)) {
      setWarning('confirm')
    }
  }

  async function verify() {
    const result = await query.refetch()
    if (!mounted.current || result.isError || !result.data || pending) return
    const current = result.data
    acceptMatching(current)
    if (warning) {
      const differs = fields.some(key => draft[key] && !matches(draft[key].raw, current[key]))
      setWarning(differs ? 'confirm' : undefined)
    } else if (!edited.some(key => values[key] !== current[key] && draft[key]?.original !== current[key]) &&
      isSynced(current)) showToast('info', '已核实，数据库与当前生效设置一致')
  }

  async function cancel(command: PushSettingsCommand) {
    const finish = requests.start(command, true)
    try {
      const current = await cancellation.mutateAsync(command)
      const version = current.command_version
      const validVersion = current.cancelled
        ? version === null
        : version != null && Number.isSafeInteger(version) && version > 0 && version <= current.push_version
      if (current.command_id !== command.command_id || typeof current.cancelled !== 'boolean' || !validVersion) {
        setError('撤销回执与请求不匹配，请重试撤销。')
        return
      }
      finish(!mounted.current, current.cancelled ? 'unwritten' : 'committed')
      if (!mounted.current) return
      client.setQueryData(queryKey, current)
      acceptMatching(current, current.cancelled ? undefined : command.command_id)
      const superseded = !current.cancelled && fields.some(key =>
        command[key] !== undefined && command[key] !== current[key] && draft[key]?.restoredFrom !== command.command_id)
      setWarning(superseded ? 'confirm' : undefined)
      showToast('info', current.cancelled
        ? '已撤销上次请求。请核对输入后保存新修改。'
        : '上次请求已写入，无法撤销。请核对已保存和当前生效值。')
    } catch (err) {
      setError(formatApiError(err, '撤销推送设置请求失败'))
    }
  }

  async function write(command: PushSettingsCommand) {
    const finish = requests.start(command)
    let result: PushSettings
    setWarning(undefined)
    try {
      result = await mutation.mutateAsync(command)
    } catch (err) {
      // Only a persisted refusal rules out an earlier attempt still waiting to commit.
      const terminal = err instanceof ApiClientError && err.code === 'push_settings_rejected'
      if (err instanceof ApiClientError && (terminal ||
        (!pending && err.status >= 400 && err.status < 500 && err.status !== 408))) {
        finish(!mounted.current, err.status === 409 ? 'conflict' : 'unwritten')
        if (err.status === 409) {
          setWarning('read')
          return
        }
      }
      setError(formatApiError(err, '保存推送设置失败'))
      return
    }
    if (result.command_id !== command.command_id) {
      setError('保存回执与请求不匹配，请核实服务器设置。')
      return
    }
    const submitted = fields.filter(key => command[key] !== undefined)
    const changed = submitted.some(key => result[key] !== command[key])
    const applied = result.push_applied === true && isSynced(result)
    const superseded = result.replayed && result.command_version != null && result.command_version < result.push_version
    if (changed || applied || superseded) finish(!mounted.current, 'committed')
    if (!mounted.current) return
    client.setQueryData(queryKey, result)
    // A committed field can outlive its reload. Retire it before a later
    // verification sees the pre-edit value and mistakes it for a fresh edit.
    if (command.expected_version === undefined && (applied || superseded)) {
      accept(submitted.filter(key => result[key] === command[key]), command)
    }
    if (changed) {
      setWarning('confirm')
      return
    }
    if (!applied) {
      setError('服务器尚未确认本次设置生效，请核实后重试。')
      return
    }
    showToast('success', '推送设置已保存并热生效（不会自动放行待发送消息）')
  }

  async function run(action: 'verify' | 'reload' | 'save' | 'cancel') {
    if (locked.current || busy) return
    locked.current = true
    setError('')
    try {
      if (action === 'verify') return await verify()
      if (action === 'cancel' || (action === 'save' && pending && !retry)) {
        if (pending) await cancel(pending)
        return
      }
      if (!saved || conflict === 'read' || query.isError) return
      if (action === 'reload') {
        if (pending || conflict || isSynced(saved)) return
        const persisted = pick(saved, fields)
        return await write({
          ...persisted, expected: persisted, expected_version: saved.push_version, command_id: createCommandId(),
        })
      }
      const invalid = validatePushSettingsInput(intervalRaw, timeoutRaw)
      if (invalid && !reloading) return setError(invalid)
      if (pending) return await write(pending)
      if (!edited.length) {
        showToast('info', '推送设置没有变化')
        return
      }
      const expected = Object.fromEntries(edited.map(key => [key, conflict ? saved[key] : draft[key]?.original]))
      await write({ ...pick(values, edited), expected, command_id: createCommandId() })
    } finally {
      locked.current = false
    }
  }

  return {
    saved, busy, dirty, error, conflict, pending, retry, reloading, cancelling,
    rechecking: !saved && requests.revision !== editor.revision,
    loadError: query.isError ? formatApiError(query.error, '加载推送设置失败') : '',
    intervalRaw, timeoutRaw, autoRateLimit,
    setInterval: (value: string) => edit(interval, value),
    setTimeout: (value: string) => edit(timeout, value),
    setRate: (value: boolean) => edit(rate, value),
    verify: () => run('verify'),
    reload: () => run('reload'),
    save: () => run('save'),
    cancel: () => run('cancel'),
    discard: () => {
      if (pending || locked.current) return
      setDraft({})
      setWarning(undefined)
      setError('')
    },
  }
}
