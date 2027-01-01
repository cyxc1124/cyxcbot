import { useCallback, useRef, useState } from 'react'
import type { RustRconBinding } from '../api/types'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { applySavedRow } from '../utils/listRefresh'
import { useMountAsync } from './useMountAsync'

const noBindings: RustRconBinding[] = []

type List<T> = { items: T[]; bindings?: RustRconBinding[] }

export function useRustRconRows<T extends { id: number; enabled: boolean }>(
  read: () => Promise<List<T>>,
  update: (id: number, change: { enabled: boolean }) => Promise<T>,
) {
  const { showToast } = useToast()
  const [list, setList] = useState<List<T>>({ items: [] })
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const latestRead = useRef(0)
  const pending = useRef(new Set<number>())
  const [togglingIds, setTogglingIds] = useState<Set<number>>(() => new Set())

  const load = useCallback(async () => {
    const ticket = ++latestRead.current
    try {
      const data = await read()
      if (ticket !== latestRead.current) return
      setList(data)
      setError('')
    } catch (err) {
      if (ticket === latestRead.current) setError(formatApiError(err, '加载失败'))
    } finally {
      if (ticket === latestRead.current) setLoading(false)
    }
  }, [read])

  useMountAsync(load)

  const retryLoad = useCallback(() => {
    setLoading(true)
    void load()
  }, [load])

  // 写回执先更新本行，随后重读列表。旧读取不能替换已确认的新值。
  const saved = useCallback((row: T) => {
    setList(current => ({ ...current, items: applySavedRow(current.items, row) }))
    void load()
  }, [load])

  const removed = useCallback((id: number) => {
    setList(current => ({ ...current, items: current.items.filter(row => row.id !== id) }))
    void load()
  }, [load])

  const handleToggleEnabled = useCallback(async (row: T) => {
    if (pending.current.has(row.id)) return false
    pending.current.add(row.id)
    setTogglingIds(new Set(pending.current))
    ++latestRead.current
    setLoading(false)
    try {
      const result = await update(row.id, { enabled: !row.enabled })
      // 切换期间其他行可以独立写入。只更新发起请求时的行，不能覆盖后来替换的对象。
      setList(current => ({
        ...current,
        items: current.items.map(item => item === row ? result : item),
      }))
    } catch (err) {
      showToast('error', formatApiError(err, '更新失败'))
      return false
    } finally {
      pending.current.delete(row.id)
      setTogglingIds(new Set(pending.current))
    }
  }, [showToast, update])

  return {
    items: list.items,
    bindings: list.bindings ?? noBindings,
    loading, error, retryLoad, saved, removed, togglingIds, handleToggleEnabled,
  }
}
