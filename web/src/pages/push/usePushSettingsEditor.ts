import { useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ApiClientError, getPushSettings, updatePushSettings } from '../../api/client'
import type { PushSettings, PushSettingsUpdate, PushSettingsValues } from '../../api/types'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'
import { createCommandId, validatePushSettingsInput } from './pushHelpers'

// A late batch command must never move the editor’s comparison baseline.
const queryKey = ['push-settings-editor']
const interval = 'push_target_interval_seconds'
const rate = 'push_auto_rate_limit_enabled'
const timeout = 'dynamic_online_push_timeout_minutes'
const fields = [interval, rate, timeout] as const
type Field = keyof PushSettingsValues
type Draft = { [interval]?: string; [rate]?: boolean; [timeout]?: string }
type Command = PushSettingsUpdate & { command_id: string }

function pick(values: PushSettingsValues, keys: readonly Field[]): Partial<PushSettingsValues> {
  return Object.fromEntries(keys.map(key => [key, values[key]]))
}

export function isSynced(settings: PushSettings) {
  return settings.push_synced && settings.push_version === settings.push_effective_version &&
    fields.every(key => settings[key] === settings.push_effective[key])
}

export function usePushSettingsEditor() {
  const { showToast } = useToast()
  const client = useQueryClient()
  const query = useQuery({
    queryKey,
    queryFn: ({ signal }) => getPushSettings(signal),
    // 编辑期间只在管理员主动核实时更新基准，避免后台刷新推移 expected。
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    retry: false,
  })
  const mutation = useMutation({
    mutationFn: (command: Command) => updatePushSettings(command),
    retry: false,
  })
  const saved = query.data
  const [draft, setDraft] = useState<Draft>({})
  const [pending, setPending] = useState<Command>()
  const [conflict, setConflict] = useState<'read' | 'confirm' | 'unknown'>()
  const [error, setError] = useState('')
  const locked = useRef(false)
  const busy = query.isFetching || mutation.isPending
  const intervalRaw = draft[interval] ?? String(saved?.[interval] ?? '')
  const timeoutRaw = draft[timeout] ?? String(saved?.[timeout] ?? '')
  const autoRateLimit = draft[rate] ?? saved?.[rate] ?? false
  const values = { [interval]: Number(intervalRaw), [timeout]: Number(timeoutRaw), [rate]: autoRateLimit }
  const edited = fields.filter(key => draft[key] !== undefined && values[key] !== saved?.[key])
  const reloading = pending?.expected_version !== undefined
  const retry = pending && (reloading || (
    fields.every(key => pending[key] === undefined || pending[key] === values[key]) &&
    edited.every(key => pending[key] !== undefined)
  ))

  function edit(key: Field, value: string | boolean) {
    const same = typeof value === 'boolean'
      ? value === saved?.[key]
      : /^\d+$/.test(value) && Number(value) === saved?.[key]
    const reset = !locked.current && pending?.[key] === undefined && same
    setDraft(previous => ({ ...previous, [key]: reset ? undefined : value }))
    setError('')
  }

  // 保存或核实期间到达的输入事件留给下一次提交。
  function accept(keys: readonly Field[]) {
    setDraft(previous => {
      const next = { ...previous }
      for (const key of keys) {
        if (previous[key] === draft[key]) delete next[key]
      }
      return next
    })
  }

  async function verify() {
    const result = await query.refetch()
    if (result.isError || !result.data) return
    const current = result.data
    const changed = fields.some(key => draft[key] !== undefined &&
      saved?.[key] !== current[key] && values[key] !== current[key])
    const overwritten = pending && fields.some(key => pending[key] !== undefined &&
      current[key] !== pending[key] && current[key] !== pending.expected?.[key])
    if (changed || overwritten || conflict) {
      setPending(undefined)
      setConflict('confirm')
      return
    }
    if (pending) {
      const matches = fields.every(key => pending[key] === undefined || pending[key] === current[key])
      if (!matches || !isSynced(current)) {
        if (!retry) {
          setPending(undefined)
          setConflict(matches ? 'confirm' : 'unknown')
        }
        return
      }
      setPending(undefined)
    }
    accept(fields.filter(key => values[key] === current[key]))
    if (isSynced(current)) showToast('info', '已核实，数据库与当前生效设置一致')
  }

  async function write(command: Command) {
    let result: PushSettings
    setConflict(undefined)
    try {
      result = await mutation.mutateAsync(command)
    } catch (err) {
      if (err instanceof ApiClientError && err.status === 409) {
        setPending(undefined)
        setConflict('read')
        return
      }
      if (!(err instanceof ApiClientError) || !err.status || err.status >= 500 || err.status === 408) {
        setPending(command)
      }
      setError(formatApiError(err, '保存推送设置失败'))
      return
    }
    if (result.command_id !== command.command_id) {
      setPending(command)
      setError('保存回执与请求不匹配，请核实服务器设置。')
      return
    }
    client.setQueryData(queryKey, result)
    const submitted = fields.filter(key => command[key] !== undefined)
    if (submitted.some(key => result[key] !== command[key])) {
      setPending(undefined)
      setConflict('confirm')
      return
    }
    if (result.push_applied !== true || !isSynced(result)) {
      // 原命令不能重新加载后来保存的版本，此时必须另行确认加载当前数据库值。
      const superseded = result.replayed && result.command_version !== result.push_version
      setPending(superseded ? undefined : command)
      setError('服务器尚未确认本次设置生效，请核实后重试。')
      return
    }
    setPending(undefined)
    setConflict(undefined)
    if (command.expected_version === undefined) accept(submitted)
    showToast('success', '推送设置已保存并热生效（不会自动放行待发送消息）')
  }

  async function run(action: 'verify' | 'reload' | 'save') {
    if (locked.current || busy) return
    locked.current = true
    setError('')
    try {
      if (action === 'verify') return await verify()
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
      if (pending) {
        if (retry) return await write(pending)
        // 修改了意图，先读实际落库值。用户看过差异再确认，不能把重试变成覆盖。
        return await verify()
      }
      if (!edited.length) {
        showToast('info', '推送设置没有变化')
        return
      }
      await write({ ...pick(values, edited), expected: pick(saved, edited), command_id: createCommandId() })
    } finally {
      locked.current = false
    }
  }

  return {
    saved, busy, error, conflict, pending, retry, reloading,
    loadError: query.isError ? formatApiError(query.error, '加载推送设置失败') : '',
    intervalRaw, timeoutRaw, autoRateLimit,
    setInterval: (value: string) => edit(interval, value),
    setTimeout: (value: string) => edit(timeout, value),
    setRate: (value: boolean) => edit(rate, value),
    verify: () => run('verify'),
    reload: () => run('reload'),
    save: () => run('save'),
    discard: () => {
      setDraft({})
      setConflict(undefined)
      setPending(undefined)
      setError('')
    },
  }
}
