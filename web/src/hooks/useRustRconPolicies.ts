import { useCallback, useMemo, useState } from 'react'
import { useLoadingOnKeyChange } from './useLoadingOnKeyChange'
import { useMountAsync } from './useMountAsync'
import { createRetryHandler } from '../utils/retryLoad'
import { formatApiError } from '../utils/apiError'
import { useToast } from '../contexts/ToastContext'

export interface RustRconPolicyRow {
  customized: boolean
  enabled: boolean
}

export interface RustBatchResult {
  enabled: boolean
  succeeded: number
  failed: number
  failedIds: Set<string>
}

interface UseRustRconPoliciesOptions<T extends RustRconPolicyRow> {
  loadingKey: string
  loadItems: () => Promise<T[]>
  getItemId: (item: T) => string
  mergeItem: (existing: T, incoming: T) => T
  updateItem: (id: string, enabled: boolean, row: T) => Promise<{ item: T }>
  resetItem: (id: string) => Promise<{ item: T }>
  toggleAllSuccessMessage: (enabled: boolean) => string
}

export function useRustRconPolicies<T extends RustRconPolicyRow>({
  loadingKey,
  loadItems,
  getItemId,
  mergeItem,
  updateItem,
  resetItem,
  toggleAllSuccessMessage,
}: UseRustRconPoliciesOptions<T>) {
  const { showToast } = useToast()
  const [items, setItems] = useState<T[]>([])
  const [loading, setLoading] = useLoadingOnKeyChange(loadingKey)
  const [error, setError] = useState('')
  const [savingIds, setSavingIds] = useState<Set<string>>(new Set())
  const [togglingAll, setTogglingAll] = useState(false)
  const [batch, setBatch] = useState<RustBatchResult | null>(null)

  const markSaving = (id: string, saving: boolean) => {
    setSavingIds((current) => {
      const next = new Set(current)
      if (saving) next.add(id)
      else next.delete(id)
      return next
    })
  }

  const applyItem = useCallback(
    (item: T) => {
      setBatch((current) => {
        if (!current?.failedIds.has(getItemId(item))) return current
        const failedIds = new Set(current.failedIds)
        failedIds.delete(getItemId(item))
        return failedIds.size ? { ...current, failedIds } : null
      })
      setItems((current) =>
        current.map((row) => (getItemId(row) === getItemId(item) ? mergeItem(row, item) : row)),
      )
    },
    [getItemId, mergeItem],
  )

  const load = useCallback(async (afterBatch = false) => {
    try {
      setItems(await loadItems())
      setError('')
    } catch (err) {
      const message = formatApiError(err, '加载失败')
      setError(afterBatch ? `权限列表刷新失败，请先重试读取列表。${message}` : message)
    } finally {
      setLoading(false)
    }
  }, [loadItems, setLoading])

  useMountAsync(load)

  const retryLoad = useMemo(() => createRetryHandler(load, setLoading), [load, setLoading])

  const patchItem = async (id: string, enabled: boolean) => {
    const normalizedId = String(id)
    const row = items.find((item) => getItemId(item) === normalizedId)
    if (!row) return

    const prevRow = row
    setItems((current) =>
      current.map((item) =>
        getItemId(item) === normalizedId
          ? { ...item, enabled, customized: enabled }
          : item,
      ),
    )

    markSaving(normalizedId, true)
    try {
      const data = enabled
        ? await updateItem(normalizedId, true, row)
        : await resetItem(normalizedId)
      applyItem(data.item)
    } catch (err) {
      setItems((current) =>
        current.map((item) => (getItemId(item) === normalizedId ? prevRow : item)),
      )
      showToast('error', formatApiError(err, '保存失败'))
      return false
    } finally {
      markSaving(normalizedId, false)
    }
  }

  const handleReset = async (id: string) => {
    markSaving(id, true)
    try {
      const data = await resetItem(id)
      applyItem(data.item)
      showToast('success', '已恢复为默认（关闭）')
    } catch (err) {
      showToast('error', formatApiError(err, '恢复失败'))
    } finally {
      markSaving(id, false)
    }
  }

  const busy = loading || togglingAll || savingIds.size > 0
  const saveBatch = async (rows: T[], enabled: boolean, successMessage: string) => {
    if (busy || rows.length === 0) return
    setTogglingAll(true)
    setSavingIds(new Set(rows.map(getItemId)))
    try {
      const results = await Promise.allSettled(
        rows.map((item) =>
          enabled ? updateItem(getItemId(item), true, item) : resetItem(getItemId(item)),
        ),
      )
      const saved = new Map<string, T>()
      const failedIds = new Set<string>()
      results.forEach((result, index) => {
        const id = getItemId(rows[index])
        if (result.status === 'fulfilled') saved.set(id, result.value.item)
        else failedIds.add(id)
      })
      // 先应用每条成功回执，即使随后重读列表失败也不回退已保存的权限。
      setItems((current) => current.map((row) => {
        const updated = saved.get(getItemId(row))
        return updated ? mergeItem(row, updated) : row
      }))
      setBatch(failedIds.size ? { enabled, succeeded: saved.size, failed: failedIds.size, failedIds } : null)
      await load(true)
      if (!failedIds.size) showToast('success', successMessage)
    } finally {
      setSavingIds(new Set())
      setTogglingAll(false)
    }
  }

  const allEnabled = items.length > 0 && items.every((item) => item.enabled)
  const noneEnabled = items.length > 0 && items.every((item) => !item.enabled)
  const retryItems = batch ? items.filter((item) =>
    batch.failedIds.has(getItemId(item)) && (batch.enabled ? !item.enabled : item.enabled || item.customized),
  ) : []

  return {
    items,
    loading,
    error,
    retryLoad,
    savingIds,
    togglingAll,
    patchItem,
    handleReset,
    handleToggleAll: (enabled: boolean) => saveBatch(items, enabled, toggleAllSuccessMessage(enabled)),
    batch,
    retryCount: retryItems.length,
    retryFailed: () => {
      if (batch && !error) return saveBatch(retryItems, batch.enabled, `重试成功 ${retryItems.length} 项`)
    },
    allEnabled,
    noneEnabled,
    busy,
  }
}
