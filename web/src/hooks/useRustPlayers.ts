import { decimalInteger } from '../utils/decimalInteger'
import { useCallback, useMemo, useState } from 'react'
import {
  deleteRustSteamBinding,
  getRustCheckInConfig,
  getRustPlayerOverview,
  getRustRconBindings,
  updateRustCheckInConfig,
  updateRustPlayerPoints,
} from '../api/client'
import type {
  RustCheckInConfig,
  RustPlayerOverviewItem,
  RustRconBinding,
} from '../api/types'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { createRetryHandler } from '../utils/retryLoad'
import { fieldsChanged } from '../utils/formChanges'
import { useMountAsync } from './useMountAsync'

const MAX_RUST_PLAYER_POINTS = 1_000_000

function pointsValidationError(value: number): string | null {
  if (!Number.isFinite(value) || !Number.isInteger(value) || value < 0) {
    return '积分必须为非负整数'
  }
  if (value > MAX_RUST_PLAYER_POINTS) {
    return `积分不能超过 ${MAX_RUST_PLAYER_POINTS}`
  }
  return null
}

function rowKey(item: RustPlayerOverviewItem): string {
  return `${item.group_id ?? ''}:${item.user_id}`
}

function configValues(config: RustCheckInConfig) {
  return {
    min_points: String(config.min_points),
    max_points: String(config.max_points),
    online_bonus_points: String(config.online_bonus_points),
    steam_bind_bonus_points: String(config.steam_bind_bonus_points),
    rcon_binding_id: String(config.rcon_binding_id),
  }
}

export function useRustPlayers() {
  const { showToast } = useToast()
  const [items, setItems] = useState<RustPlayerOverviewItem[]>([])
  const [checkInConfig, setCheckInConfig] = useState<RustCheckInConfig | null>(null)
  const [rconBindings, setRconBindings] = useState<RustRconBinding[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [configLoading, setConfigLoading] = useState(true)
  const [configError, setConfigError] = useState('')
  const [configForm, setConfigForm] = useState({
    min_points: '',
    max_points: '',
    online_bonus_points: '',
    steam_bind_bonus_points: '',
    rcon_binding_id: '',
  })
  const [savingConfig, setSavingConfig] = useState(false)
  const configDisabled = !checkInConfig || configLoading || Boolean(configError) || savingConfig
  const bindingUnavailable = Boolean(configForm.rcon_binding_id) &&
    configForm.rcon_binding_id !== '0' &&
    !rconBindings.some((binding) => binding.enabled && String(binding.id) === configForm.rcon_binding_id)
  const [savingRowKeys, setSavingRowKeys] = useState<Set<string>>(new Set())
  const [unbindingUserIds, setUnbindingUserIds] = useState<Set<string>>(new Set())
  const [configSaveError, setConfigSaveError] = useState('')
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({})
  const [draftPoints, setDraftPoints] = useState<Record<string, string>>({})

  const load = useCallback(async () => {
    try {
      const overview = await getRustPlayerOverview()
      setItems(overview.items)
      setDraftPoints(
        Object.fromEntries(
          overview.items.map((item) => [rowKey(item), String(item.points)]),
        ),
      )
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载玩家列表失败') || '加载玩家列表失败')
    } finally {
      setLoading(false)
    }
  }, [])

  const loadConfig = useCallback(async () => {
    try {
      const [config, bindings] = await Promise.all([getRustCheckInConfig(), getRustRconBindings()])
      setCheckInConfig(config)
      setRconBindings(bindings)
      setConfigForm(configValues(config))
      setConfigError('')
    } catch (err) {
      setConfigError(formatApiError(err, '加载签到规则或服务器绑定失败') || '加载签到规则或服务器绑定失败')
    } finally {
      setConfigLoading(false)
    }
  }, [])

  const retryLoad = useMemo(() => createRetryHandler(load, setLoading), [load])
  const retryConfig = useMemo(() => createRetryHandler(loadConfig, setConfigLoading), [loadConfig])

  useMountAsync(load)
  useMountAsync(loadConfig)

  const handleSaveConfig = useCallback(async () => {
    if (configDisabled || bindingUnavailable) return
    const minPoints = decimalInteger(configForm.min_points)
    const maxPoints = decimalInteger(configForm.max_points)
    const onlineBonusPoints = decimalInteger(configForm.online_bonus_points)
    const steamBindBonusPoints = decimalInteger(configForm.steam_bind_bonus_points)
    const rconBindingId = decimalInteger(configForm.rcon_binding_id)
    const minError = pointsValidationError(minPoints)
    if (minError) {
      setConfigSaveError(minError)
      return
    }
    const maxError = pointsValidationError(maxPoints)
    if (maxError) {
      setConfigSaveError(maxError)
      return
    }
    const bonusError = pointsValidationError(onlineBonusPoints)
    if (bonusError) {
      setConfigSaveError(bonusError)
      return
    }
    const bindBonusError = pointsValidationError(steamBindBonusPoints)
    if (bindBonusError) {
      setConfigSaveError(bindBonusError)
      return
    }
    if (minPoints > maxPoints) {
      setConfigSaveError('最小积分不能大于最大积分')
      return
    }
    if (!Number.isFinite(rconBindingId) || !Number.isInteger(rconBindingId) || rconBindingId < 0) {
      setConfigSaveError('RCON 绑定 ID 必须为非负整数')
      return
    }

    setConfigSaveError('')
    setSavingConfig(true)
    try {
      const config = await updateRustCheckInConfig({
        min_points: minPoints,
        max_points: maxPoints,
        online_bonus_points: onlineBonusPoints,
        steam_bind_bonus_points: steamBindBonusPoints,
        rcon_binding_id: rconBindingId,
      })
      setCheckInConfig(config)
      setConfigForm(configValues(config))
      showToast('success', '签到积分范围已保存')
    } catch (err) {
      setConfigSaveError(formatApiError(err, '保存失败'))
    } finally {
      setSavingConfig(false)
    }
  }, [bindingUnavailable, configDisabled, configForm, showToast])

  const handleSavePoints = useCallback(
    async (item: RustPlayerOverviewItem) => {
      if (!item.group_id) {
        showToast('error', '该用户尚无群积分记录，无法修改积分')
        return
      }
      const key = rowKey(item)
      const report = (message: string) => setRowErrors((prev) => ({ ...prev, [key]: message }))
      report('')
      const points = decimalInteger(draftPoints[key] ?? String(item.points))
      const pointsError = pointsValidationError(points)
      if (pointsError) {
        report(pointsError)
        return
      }

      setSavingRowKeys((prev) => new Set(prev).add(key))
      try {
        const updated = await updateRustPlayerPoints({
          group_id: item.group_id,
          user_id: item.user_id,
          points,
        })
        setItems((prev) =>
          prev.map((row) =>
            rowKey(row) === key ? { ...row, points: updated.points } : row,
          ),
        )
        setDraftPoints((prev) => ({ ...prev, [key]: String(updated.points) }))
        showToast('success', '积分已更新')
      } catch (err) {
        report(formatApiError(err, '保存失败'))
      } finally {
        setSavingRowKeys((prev) => {
          const next = new Set(prev)
          next.delete(key)
          return next
        })
      }
    },
    [draftPoints, showToast],
  )

  const handleUnbind = useCallback(
    async (userId: string) => {
      setUnbindingUserIds((prev) => new Set(prev).add(userId))
      try {
        await deleteRustSteamBinding(userId)
        setItems((prev) =>
          prev.map((row) => (row.user_id === userId ? { ...row, steam_id: null } : row)),
        )
        showToast('success', 'SteamID 绑定已解除')
      } catch (err) {
        showToast('error', formatApiError(err, '解除绑定失败'))
      } finally {
        setUnbindingUserIds((prev) => {
          const next = new Set(prev)
          next.delete(userId)
          return next
        })
      }
    },
    [showToast],
  )

  const configDirty = !!checkInConfig && fieldsChanged(configForm, configValues(checkInConfig))
  const dirty = configDirty ||
    items.some((item) => draftPoints[rowKey(item)] !== undefined && draftPoints[rowKey(item)] !== String(item.points))

  return {
    dirty,
    configDirty,
    configSaveError,
    discardConfig: () => {
      if (checkInConfig) setConfigForm(configValues(checkInConfig))
      setConfigSaveError('')
    },
    rowErrors,
    discardPoints: (key: string, points: number) => {
      setDraftPoints(prev => ({ ...prev, [key]: String(points) }))
      setRowErrors(prev => ({ ...prev, [key]: '' }))
    },
    items,
    checkInConfig,
    rconBindings,
    loading,
    error,
    retryLoad,
    configLoading,
    configError,
    retryConfig,
    configDisabled,
    bindingUnavailable,
    configForm,
    setConfigForm,
    savingConfig,
    savingRowKeys,
    unbindingUserIds,
    draftPoints,
    setDraftPoints,
    rowKey,
    handleSaveConfig,
    handleSavePoints,
    handleUnbind,
  }
}
