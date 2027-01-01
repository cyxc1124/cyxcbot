import { useCallback, useMemo, useRef, useState, type FormEvent } from 'react'
import {
  ApiClientError,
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
import { applySavedRow } from '../utils/listRefresh'
import { useLoadingOnKeyChange } from './useLoadingOnKeyChange'
import { useMountAsync } from './useMountAsync'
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

// 已有来源占用同一标识也会返回 409。此时修正输入即可，无需替换草稿。
function isVersionConflict(error: unknown) {
  return error instanceof ApiClientError && error.status === 409 &&
    !['UID already exists', 'Room already exists', 'Username already exists'].includes(error.message)
}

interface PendingDelete {
  target: SubscriptionTarget
  loading?: boolean
  error?: string
  conflict?: boolean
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
  const [listFailure, setListFailure] = useState<{ completed?: string; detail: string } | null>(null)
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [showForm, setShowForm] = useState(false)
  const [editingTarget, setEditingTarget] = useState<SubscriptionTarget | null>(null)
  const [form, setForm] = useState<TargetFormState>(() => emptyForm(type))
  const [saving, setSaving] = useState(false)
  const [pendingDelete, setPendingDelete] = useState<PendingDelete | null>(null)
  const [pendingWrites, setPendingWrites] = useState<Map<number, 'toggle' | 'refresh'>>(() => new Map())

  const { idLabel, targetLabel, nameSource } = targetTypeMeta(type)

  const applySaved = (saved: SubscriptionTarget) => {
    setTargets((rows) => applySavedRow(rows, saved))
  }

  const [saveError, setSaveError] = useState('')
  const [conflict, setConflict] = useState<'prompt' | 'kept' | null>(null)
  const latestLoad = useRef(0)
  const load = useCallback(async (completed?: string) => {
    const request = ++latestLoad.current
    try {
      const [g, f, items] = await Promise.all([getGroups(), getFriends(), fetchTargets(type)])
      if (request !== latestLoad.current) return null
      setGroups(g)
      setFriends(f)
      setTargets(items)
      setSelectedId((prev) => {
        if (prev !== null && !items.some((t) => t.id === prev)) return null
        return prev
      })
      setListFailure(null)
      return items
    } catch (err) {
      if (request === latestLoad.current) {
        setListFailure({ completed, detail: formatApiError(err, '加载失败') })
      }
      return null
    } finally {
      if (request === latestLoad.current) setLoading(false)
    }
  }, [type, setLoading])

  const retryLoad = useCallback(() => {
    setLoading(true)
    void load(listFailure?.completed)
  }, [listFailure?.completed, load, setLoading])

  const refreshAfterWrite = async (completed: string, refreshStatus = true) => {
    // 新写入已完成，旧错误条上的重试不能再接管本次刷新。
    setListFailure(null)
    const [rows, statusOK] = await Promise.all([
      load(completed),
      refreshStatus && onTargetsChanged ? onTargetsChanged(completed) : true,
    ])
    if (rows && statusOK) showToast('success', completed)
  }

  const loadList = useCallback(async () => { await load() }, [load])
  useMountAsync(loadList)

  const selectedTarget = useMemo(
    () => selectedId !== null ? targets.find((t) => t.id === selectedId) ?? null : null,
    [selectedId, targets],
  )

  // 取消后再新建或重开同一行也属于另一份草稿。
  const editorVersion = useRef(0)
  const resetForm = useCallback(() => {
    editorVersion.current++
    setSaveError('')
    setConflict(null)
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
      setSaveError('')
      setConflict(null)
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

  const original = editingTarget ? formFromTarget(editingTarget, type) : emptyForm(type)
  const dirty = showForm && targetFormChanged(form, original)
  const discard = () => {
    setForm(original)
    setSaveError('')
    setConflict(null)
  }

  const reloadEdit = async () => {
    if (!editingTarget || saving) return
    const version = editorVersion.current
    setSaving(true)
    const rows = await load()
    if (version !== editorVersion.current) return
    setSaving(false)
    if (!rows) {
      setSaveError('重新读取订阅失败，已保留当前草稿。')
      return
    }
    const current = rows.find(row => row.id === editingTarget.id && row.created_at === editingTarget.created_at)
    if (!current) {
      setSaveError('原订阅已删除或重建。已保留当前草稿，请核对后再新建订阅。')
      return
    }
    openEdit(current)
  }

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    if (saving || !dirty) return
    setSaveError('')
    setConflict(null)

    const submittedVersion = editorVersion.current
    let saved: SubscriptionTarget
    setSaving(true)
    try {
      const idValue = form.id.trim()
      if (!idValue || (form.group_ids.length === 0 && form.user_ids.length === 0)) {
        setSaveError(`请填写${idLabel}并选择至少一个群组或好友`)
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

      applySaved(saved)
      if (submittedVersion === editorVersion.current) {
        setSelectedId(saved.id)
        resetForm()
      }
    } catch (err) {
      if (submittedVersion === editorVersion.current) {
        setSaveError(formatApiError(err, '保存失败'))
        if (editingTarget && isVersionConflict(err)) setConflict('prompt')
      }
      return
    } finally {
      if (submittedVersion === editorVersion.current) setSaving(false)
    }
    await refreshAfterWrite(editingTarget ? '订阅已更新' : '订阅已创建')
  }

  const requestDelete = (target: SubscriptionTarget) => setPendingDelete({ target })
  const cancelDelete = () => setPendingDelete(null)

  const handleDelete = async () => {
    if (!pendingDelete || pendingDelete.loading) return
    if (pendingDelete.conflict) {
      setPendingDelete(null)
      await load()
      return
    }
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
      setPendingDelete({
        target, error: formatApiError(err, '删除失败'),
        conflict: isVersionConflict(err),
      })
      return
    }

    setPendingDelete(null)
    if (selectedId === target.id) clearSelection()
    setTargets((items) => items.filter((item) => item.id !== target.id))
    await refreshAfterWrite('订阅已删除')
  }

  const writeRow = async (
    target: SubscriptionTarget,
    action: 'enabled' | 'at_all' | 'refresh',
    write: () => Promise<SubscriptionTarget>,
  ) => {
    if (pendingWrites.has(target.id)) return false
    setPendingWrites((pending) => new Map(pending).set(target.id, action === 'refresh' ? 'refresh' : 'toggle'))
    try {
      applySaved(await write())
    } catch (err) {
      showToast('error', formatApiError(err, action === 'refresh' ? '更新用户资料失败' : '更新失败'))
      if (isVersionConflict(err)) {
        setListFailure({ detail: '订阅版本冲突，请重新读取列表并核对当前设置。' })
      }
      return false
    } finally {
      setPendingWrites((pending) => {
        const next = new Map(pending)
        next.delete(target.id)
        return next
      })
    }

    const message = { enabled: '状态已更新', at_all: '@全体 设置已更新', refresh: '用户资料已更新' }
    await refreshAfterWrite(message[action], action !== 'at_all')
  }

  const toggleEnabled = (target: SubscriptionTarget, enabled: boolean) =>
    writeRow(target, 'enabled', () => {
      if (type === 'dynamic') return updateDynamicTarget(target, { enabled })
      if (type === 'x') return updateXTarget(target, { enabled })
      return updateLiveTarget(target, { enabled })
    })

  const toggleAtAll = (target: SubscriptionTarget, at_all: boolean) =>
    writeRow(target, 'at_all', () => {
      if (type === 'dynamic') return updateDynamicTarget(target, { at_all })
      if (type === 'x') return updateXTarget(target, { at_all })
      return updateLiveTarget(target, { at_all })
    })

  const refreshProfile = async (target: SubscriptionTarget) => {
    if (type === 'x') await writeRow(target, 'refresh', () => refreshXTargetProfile(target))
  }

  return {
    groups,
    friends,
    targets,
    loading,
    error: listFailure?.completed
      ? `${listFailure.completed}，订阅列表刷新失败。${listFailure.detail}`
      : listFailure?.detail ?? '',
    retryLoad,
    selectedId,
    selectedTarget,
    showForm,
    dirty,
    saveError,
    discard,
    conflict,
    reviewConflict: () => setConflict('prompt'),
    keepDraft: () => {
      setConflict('kept')
      setSaveError('已保留当前草稿。原订阅版本已失效，请核对其他管理员的修改。')
    },
    reloadEdit,
    editingId: editingTarget?.id ?? null,
    form,
    setForm,
    editOriginalId: editingTarget ? getTargetId(editingTarget, type) : '',
    saving,
    pendingWrites,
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
