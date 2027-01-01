import { useCallback, useMemo, useRef, useState, type FormEvent } from 'react'
import {
  createDynamicTarget,
  createLiveTarget,
  createXTarget,
  deleteDynamicTarget,
  deleteLiveTarget,
  deleteXTarget,
  getDynamicTargets,
  getFriends,
  getGroups,
  getLiveTargets,
  getXTargets,
  refreshXTargetProfile,
  updateDynamicTarget,
  updateLiveTarget,
  updateXTarget,
} from '../api/client'
import type { Friend, Group } from '../api/types'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { useLoadingOnKeyChange } from './useLoadingOnKeyChange'
import { useMountAsync } from './useMountAsync'
import { createRetryHandler } from '../utils/retryLoad'
import {
  emptyForm,
  formFromTarget,
  getTargetId,
  targetFormChanged,
  targetTypeMeta,
  type SubscriptionTarget,
  type TargetFormState,
  type TargetType,
} from '../components/targetMapping/types'

interface UseTargetMappingsOptions {
  type: TargetType
  onTargetsChanged?: () => void | Promise<void>
}

interface PendingDelete {
  target: SubscriptionTarget
  loading?: boolean
  error?: string
}

async function fetchTargets(type: TargetType) {
  if (type === 'dynamic') return getDynamicTargets()
  if (type === 'x') return getXTargets()
  return getLiveTargets()
}

export function useTargetMappings({ type, onTargetsChanged }: UseTargetMappingsOptions) {
  const { showToast } = useToast()
  const [groups, setGroups] = useState<Group[]>([])
  const [friends, setFriends] = useState<Friend[]>([])
  const [targets, setTargets] = useState<SubscriptionTarget[]>([])
  const [loading, setLoading] = useLoadingOnKeyChange(type)
  const [error, setError] = useState('')
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [showForm, setShowForm] = useState(false)
  const [editingTarget, setEditingTarget] = useState<SubscriptionTarget | null>(null)
  const [form, setForm] = useState<TargetFormState>(() => emptyForm(type))
  const [saving, setSaving] = useState(false)
  const [pendingDelete, setPendingDelete] = useState<PendingDelete | null>(null)
  const [togglingId, setTogglingId] = useState<number | null>(null)
  const [refreshingId, setRefreshingId] = useState<number | null>(null)

  const { idLabel, targetLabel, nameSource } = targetTypeMeta(type)

  const load = useCallback(async () => {
    try {
      const [g, f, items] = await Promise.all([getGroups(), getFriends(), fetchTargets(type)])
      setGroups(g)
      setFriends(f)
      setTargets(items)
      setSelectedId((prev) => {
        if (prev !== null && !items.some((t) => t.id === prev)) return null
        return prev
      })
      setError('')
    } catch (err) {
      setError(formatApiError(err, '加载失败'))
    } finally {
      setLoading(false)
    }
  }, [type, setLoading])

  const retryLoad = useMemo(() => createRetryHandler(load, setLoading), [load, setLoading])

  const notifyTargetsChanged = useCallback(async () => {
    if (onTargetsChanged) {
      await onTargetsChanged()
    }
  }, [onTargetsChanged])

  useMountAsync(load)

  const selectedTarget =
    selectedId !== null ? targets.find((t) => t.id === selectedId) ?? null : null

  // 取消后再新建或重开同一行也属于另一份草稿。
  const editorVersion = useRef(0)
  const resetForm = useCallback(() => {
    editorVersion.current++
    setSaving(false)
    setShowForm(false)
    setEditingTarget(null)
    setForm(emptyForm(type))
  }, [type])

  const openCreate = useCallback(() => {
    resetForm()
    setSelectedId(null)
    setShowForm(true)
  }, [resetForm])

  const openEdit = useCallback(
    (target: SubscriptionTarget) => {
      editorVersion.current++
      setSaving(false)
      setEditingTarget(target)
      setSelectedId(target.id)
      setForm(formFromTarget(target, type))
      setShowForm(true)
    },
    [type],
  )

  const selectTarget = useCallback((target: SubscriptionTarget) => {
    resetForm()
    setSelectedId(target.id)
  }, [resetForm])

  const clearSelection = useCallback(() => {
    resetForm()
    setSelectedId(null)
  }, [resetForm])

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    if (saving) return
    const submittedVersion = editorVersion.current
    setSaving(true)
    try {
      const idValue = form.id.trim()
      if (!idValue || (form.group_ids.length === 0 && form.user_ids.length === 0)) {
        showToast('error', `请填写${idLabel}并选择至少一个群组或好友`)
        return
      }

      const payload = {
        name: form.name || undefined,
        enabled: form.enabled,
        at_all: form.at_all,
        group_ids: form.group_ids,
        user_ids: form.user_ids,
      }

      if (type === 'dynamic') {
        if (editingTarget) {
          await updateDynamicTarget(editingTarget, { uid: idValue, ...payload, name: form.name })
          showToast('success', '订阅已更新')
        } else {
          const created = await createDynamicTarget({ uid: idValue, ...payload })
          if (submittedVersion === editorVersion.current) setSelectedId(created.id)
          showToast('success', '订阅已创建')
        }
      } else if (type === 'x') {
        if (editingTarget) {
          await updateXTarget(editingTarget, {
            username: idValue,
            ...payload,
            name: form.name,
          })
          showToast('success', '订阅已更新')
        } else {
          const created = await createXTarget({ username: idValue, ...payload })
          if (submittedVersion === editorVersion.current) setSelectedId(created.id)
          showToast('success', '订阅已创建')
        }
      } else if (editingTarget) {
        await updateLiveTarget(editingTarget, {
          room_id: idValue,
          ...payload,
          name: form.name,
        })
        showToast('success', '订阅已更新')
      } else {
        const created = await createLiveTarget({ room_id: idValue, ...payload })
        if (submittedVersion === editorVersion.current) setSelectedId(created.id)
        showToast('success', '订阅已创建')
      }

      if (submittedVersion === editorVersion.current) resetForm()
      await load()
      await notifyTargetsChanged()
    } catch (err) {
      showToast('error', formatApiError(err, '保存失败'))
    } finally {
      if (submittedVersion === editorVersion.current) setSaving(false)
    }
  }

  const requestDelete = (target: SubscriptionTarget) => setPendingDelete({ target })
  const cancelDelete = () => setPendingDelete(null)

  const handleDelete = async () => {
    if (!pendingDelete || pendingDelete.loading) return
    const { target } = pendingDelete
    setPendingDelete({ target, loading: true })
    try {
      if (type === 'dynamic') {
        await deleteDynamicTarget(target)
      } else if (type === 'x') {
        await deleteXTarget(target)
      } else {
        await deleteLiveTarget(target)
      }
    } catch (err) {
      setPendingDelete({ target, error: formatApiError(err, '删除失败') })
      return
    }

    setPendingDelete(null)
    if (selectedId === target.id) clearSelection()
    setTargets((items) => items.filter((item) => item.id !== target.id))
    showToast('success', '订阅已删除')
    await load()
    await notifyTargetsChanged().catch((err) => {
      showToast('error', formatApiError(err, '刷新监控状态失败'))
    })
  }

  const toggleEnabled = async (target: SubscriptionTarget, enabled: boolean) => {
    setTogglingId(target.id)
    try {
      if (type === 'dynamic') {
        await updateDynamicTarget(target, { enabled })
      } else if (type === 'x') {
        await updateXTarget(target, { enabled })
      } else {
        await updateLiveTarget(target, { enabled })
      }
      showToast('success', '状态已更新')
      await load()
      await notifyTargetsChanged()
    } catch (err) {
      showToast('error', err instanceof Error ? err.message : '更新失败')
    } finally {
      setTogglingId(null)
    }
  }

  const toggleAtAll = async (target: SubscriptionTarget, at_all: boolean) => {
    setTogglingId(target.id)
    try {
      if (type === 'dynamic') {
        await updateDynamicTarget(target, { at_all })
      } else if (type === 'x') {
        await updateXTarget(target, { at_all })
      } else {
        await updateLiveTarget(target, { at_all })
      }
      showToast('success', '@全体 设置已更新')
      await load()
    } catch (err) {
      showToast('error', err instanceof Error ? err.message : '更新失败')
    } finally {
      setTogglingId(null)
    }
  }

  const refreshProfile = async (target: SubscriptionTarget) => {
    if (type !== 'x') return
    setRefreshingId(target.id)
    try {
      await refreshXTargetProfile(target)
      showToast('success', '用户资料已更新')
      await load()
      await notifyTargetsChanged()
    } catch (err) {
      showToast('error', formatApiError(err, '更新用户资料失败'))
    } finally {
      setRefreshingId(null)
    }
  }

  return {
    groups,
    friends,
    targets,
    loading,
    error,
    retryLoad,
    selectedId,
    selectedTarget,
    showForm,
    dirty: showForm && targetFormChanged(form, editingTarget ? formFromTarget(editingTarget, type) : emptyForm(type)),
    editingId: editingTarget?.id ?? null,
    form,
    setForm,
    editOriginalId: editingTarget ? getTargetId(editingTarget, type) : '',
    saving,
    togglingId,
    refreshingId,
    type,
    idLabel,
    targetLabel,
    nameSource,
    openCreate,
    openEdit,
    selectTarget,
    clearSelection,
    resetForm,
    handleSubmit,
    pendingDelete,
    requestDelete,
    cancelDelete,
    handleDelete,
    toggleEnabled,
    toggleAtAll,
    refreshProfile,
  }
}
