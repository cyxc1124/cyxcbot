import { useCallback, useRef, useState, type FormEvent } from 'react'
import { fieldsChanged } from '../utils/formChanges'
import { applySavedRow } from '../utils/listRefresh'
import {
  createRustShopItem,
  deleteRustShopItem,
  getRustShopItems,
  updateRustShopItem,
} from '../api/client'
import type { RustShopItem, RustShopItemUpdate } from '../api/types'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { useMountAsync } from './useMountAsync'

export interface RustShopFormState {
  name: string
  item_id: string
  points_cost: string
  sort_order: string
  enabled: boolean
}

export function emptyRustShopForm(): RustShopFormState {
  return {
    name: '',
    item_id: '',
    points_cost: '1',
    sort_order: '0',
    enabled: true,
  }
}

function formFromItem(item: RustShopItem): RustShopFormState {
  return {
    name: item.name,
    item_id: item.item_id,
    points_cost: String(item.points_cost),
    sort_order: String(item.sort_order),
    enabled: item.enabled,
  }
}

export function useRustShopItems() {
  const { showToast } = useToast()
  const [items, setItems] = useState<RustShopItem[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [showForm, setShowForm] = useState(false)
  const [editingItem, setEditingItem] = useState<RustShopItem | null>(null)
  const [form, setForm] = useState<RustShopFormState>(emptyRustShopForm)
  const [saving, setSaving] = useState(false)
  const [togglingIds, setTogglingIds] = useState<Set<number>>(() => new Set())
  const [deleteTarget, setDeleteTarget] = useState<RustShopItem | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [saveError, setSaveError] = useState('')

  const latestLoad = useRef(0)
  const load = useCallback(async () => {
    const request = ++latestLoad.current
    try {
      const data = await getRustShopItems()
      if (request !== latestLoad.current) return
      setItems(data.items)
      setError('')
    } catch (err) {
      if (request === latestLoad.current) setError(formatApiError(err, '加载失败'))
    } finally {
      if (request === latestLoad.current) setLoading(false)
    }
  }, [])

  const retryLoad = useCallback(() => {
    setLoading(true)
    void load()
  }, [load])

  useMountAsync(load)

  const resetForm = useCallback(() => {
    setForm(emptyRustShopForm())
    setEditingItem(null)
    setShowForm(false)
  }, [])

  const openCreate = useCallback(() => {
    setForm(emptyRustShopForm())
    setEditingItem(null)
    setSaveError('')
    setShowForm(true)
  }, [])

  const openEdit = useCallback((item: RustShopItem) => {
    if (togglingIds.has(item.id)) return
    setForm(formFromItem(item))
    setEditingItem(item)
    setSaveError('')
    setShowForm(true)
  }, [togglingIds])

  const handleSubmit = useCallback(
    async (event: FormEvent) => {
      event.preventDefault()
      if (saving) return
      const pointsCost = Number(form.points_cost)
      const sortOrder = Number(form.sort_order)
      if (!form.name.trim()) {
        setSaveError('请填写商品中文名')
        return
      }
      if (!form.item_id.trim()) {
        setSaveError('请填写物品 ID')
        return
      }
      if (!Number.isInteger(pointsCost) || pointsCost <= 0) {
        setSaveError('所需积分须为正整数')
        return
      }
      if (!Number.isInteger(sortOrder)) {
        setSaveError('排序须为整数')
        return
      }

      const name = form.name.trim()
      const itemId = form.item_id.trim()
      setSaveError('')
      setSaving(true)
      try {
        let saved: RustShopItem
        if (editingItem === null) {
          saved = await createRustShopItem({
            name,
            item_id: itemId,
            points_cost: pointsCost,
            sort_order: sortOrder,
            enabled: form.enabled,
          })
          showToast('success', '商品已添加')
        } else {
          // 以打开表单时的快照为准，不能把后续刷新改变的字段当成用户修改。
          const patch: RustShopItemUpdate = {}
          if (name !== editingItem.name) patch.name = name
          if (itemId !== editingItem.item_id) patch.item_id = itemId
          if (pointsCost !== editingItem.points_cost) patch.points_cost = pointsCost
          if (sortOrder !== editingItem.sort_order) patch.sort_order = sortOrder
          if (form.enabled !== editingItem.enabled) patch.enabled = form.enabled
          if (!Object.keys(patch).length) {
            resetForm()
            return
          }
          saved = await updateRustShopItem(editingItem.id, patch)
          showToast('success', '商品已更新')
        }
        setItems((rows) => applySavedRow(rows, saved))
        resetForm()
      } catch (err) {
        setSaveError(formatApiError(err, '保存失败'))
        return
      } finally {
        setSaving(false)
      }
      await load()
    },
    [editingItem, form, load, resetForm, saving, showToast],
  )

  const handleToggleEnabled = useCallback(
    async (item: RustShopItem) => {
      if (togglingIds.has(item.id)) return
      setTogglingIds((ids) => new Set(ids).add(item.id))
      try {
        const saved = await updateRustShopItem(item.id, { enabled: !item.enabled })
        setItems((rows) => applySavedRow(rows, saved))
      } catch (err) {
        showToast('error', formatApiError(err, '更新失败'))
        return false
      } finally {
        setTogglingIds((ids) => {
          const next = new Set(ids)
          next.delete(item.id)
          return next
        })
      }
      await load()
    },
    [load, showToast, togglingIds],
  )

  const handleDelete = useCallback(async () => {
    if (!deleteTarget) return
    setDeleting(true)
    try {
      await deleteRustShopItem(deleteTarget.id)
      setItems((rows) => rows.filter((row) => row.id !== deleteTarget.id))
      showToast('success', '商品已删除')
      setDeleteTarget(null)
      await load()
    } catch (err) {
      showToast('error', formatApiError(err, '删除失败'))
    } finally {
      setDeleting(false)
    }
  }, [deleteTarget, load, showToast])

  const savedForm = editingItem ? formFromItem(editingItem) : emptyRustShopForm()
  return {
    dirty: showForm && fieldsChanged(form, savedForm),
    saveError,
    discard: () => {
      setForm(savedForm)
      setSaveError('')
    },
    items,
    loading,
    error,
    retryLoad,
    showForm,
    editingId: editingItem?.id ?? null,
    form,
    setForm,
    saving,
    togglingIds,
    deleteTarget,
    setDeleteTarget,
    deleting,
    openCreate,
    openEdit,
    resetForm,
    handleSubmit,
    handleToggleEnabled,
    handleDelete,
  }
}
