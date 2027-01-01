import { useCallback, useMemo, useState, type FormEvent } from 'react'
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
  onTargetsChanged?: (completed: string) => Promise<boolean>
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

  const load = useCallback(async (completed?: string) => {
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
      return true
    } catch (err) {
      const message = formatApiError(err, '加载失败')
      setError(completed ? `${completed}，订阅列表刷新失败。${message}` : message)
      return false
    } finally {
      setLoading(false)
    }
  }, [type, setLoading])

  const loadList = useCallback(async () => { await load() }, [load])
  const retryLoad = useMemo(() => createRetryHandler(loadList, setLoading), [loadList, setLoading])

  const refreshAfterWrite = async (completed: string, saved?: SubscriptionTarget, refreshStatus = true) => {
    if (saved) {
      setTargets((current) => current.some((item) => item.id === saved.id)
        ? current.map((item) => item.id === saved.id ? saved : item)
        : [...current, saved])
    }
    const [listOK, statusOK] = await Promise.all([
      load(completed),
      refreshStatus && onTargetsChanged ? onTargetsChanged(completed) : true,
    ])
    if (listOK && statusOK) showToast('success', completed)
  }

  useMountAsync(loadList)

  const selectedTarget =
    selectedId !== null ? targets.find((t) => t.id === selectedId) ?? null : null

  const resetForm = useCallback(() => {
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
      setEditingTarget(target)
      setSelectedId(target.id)
      setForm(formFromTarget(target, type))
      setShowForm(true)
    },
    [type],
  )

  const selectTarget = useCallback((target: SubscriptionTarget) => {
    setShowForm(false)
    setEditingTarget(null)
    setSelectedId(target.id)
  }, [])

  const clearSelection = useCallback(() => {
    setSelectedId(null)
    setShowForm(false)
    setEditingTarget(null)
  }, [])

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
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

      let saved: SubscriptionTarget
      if (type === 'dynamic') {
        saved = editingTarget
          ? await updateDynamicTarget(editingTarget, { uid: idValue, ...payload, name: form.name })
          : await createDynamicTarget({ uid: idValue, ...payload })
      } else if (type === 'x') {
        saved = editingTarget
          ? await updateXTarget(editingTarget, { username: idValue, ...payload, name: form.name })
          : await createXTarget({ username: idValue, ...payload })
      } else {
        saved = editingTarget
          ? await updateLiveTarget(editingTarget, { room_id: idValue, ...payload, name: form.name })
          : await createLiveTarget({ room_id: idValue, ...payload })
      }

      setSelectedId(saved.id)
      resetForm()
      await refreshAfterWrite(editingTarget ? '订阅已更新' : '订阅已创建', saved)
    } catch (err) {
      showToast('error', formatApiError(err, '保存失败'))
    } finally {
      setSaving(false)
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
    await refreshAfterWrite('订阅已删除')
  }

  const updateSwitch = async (target: SubscriptionTarget, patch: { enabled: boolean } | { at_all: boolean }) => {
    setTogglingId(target.id)
    try {
      const update = type === 'dynamic' ? updateDynamicTarget : type === 'x' ? updateXTarget : updateLiveTarget
      const saved = await update(target, patch)
      const enabledChanged = 'enabled' in patch
      await refreshAfterWrite(enabledChanged ? '状态已更新' : '@全体 设置已更新', saved, enabledChanged)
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
      const saved = await refreshXTargetProfile(target)
      await refreshAfterWrite('用户资料已更新', saved)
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
    toggleEnabled: (target: SubscriptionTarget, enabled: boolean) => updateSwitch(target, { enabled }),
    toggleAtAll: (target: SubscriptionTarget, atAll: boolean) => updateSwitch(target, { at_all: atAll }),
    refreshProfile,
  }
}
