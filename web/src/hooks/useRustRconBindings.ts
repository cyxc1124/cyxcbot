import { decimalInteger } from '../utils/decimalInteger'
import { changedFields, fieldsChanged } from '../utils/formChanges'
import { useCallback, useState, type FormEvent } from 'react'
import {
  createRustRconBinding,
  deleteRustRconBinding,
  getRustRconBindings,
  updateRustRconBinding,
} from '../api/client'
import type { RustRconBinding, RustRconBindingUpdate } from '../api/types'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { useRustRconRows } from './useRustRconRows'

const DEFAULT_PORT = 28016

function parseQqInput(raw: string): string[] {
  return [
    ...new Set(
      raw
        .split('\n')
        .map((item) => item.trim())
        .filter((item) => item.length > 0),
    ),
  ]
}

function formatQqInput(qqList: string[]): string {
  return qqList.join('\n')
}

function validateQqList(list: string[]): string | null {
  if (list.length === 0) return '请至少填写一个允许执行的 QQ 号'
  const invalid = list.filter((qq) => !/^\d+$/.test(qq))
  if (invalid.length > 0) return `QQ 号格式无效: ${invalid.join(', ')}`
  return null
}

export interface RustRconFormState {
  alias: string
  name: string
  host: string
  port: string
  password: string
  allowedQqText: string
  enabled: boolean
}

export function emptyRustRconForm(): RustRconFormState {
  return {
    alias: '',
    name: '',
    host: '',
    port: String(DEFAULT_PORT),
    password: '',
    allowedQqText: '',
    enabled: true,
  }
}

function formFromBinding(binding: RustRconBinding): RustRconFormState {
  return {
    alias: binding.alias,
    name: binding.name ?? '',
    host: binding.host,
    port: String(binding.port),
    password: '',
    allowedQqText: formatQqInput(binding.allowed_qq_ids),
    enabled: binding.enabled,
  }
}

async function readBindings() {
  return { items: await getRustRconBindings() }
}

export function useRustRconBindings() {
  const { showToast } = useToast()
  const { items: bindings, loading, error, retryLoad, saved, removed, togglingIds, handleToggleEnabled } =
    useRustRconRows(readBindings, updateRustRconBinding)
  const [editing, setEditing] = useState<RustRconBinding | null>(null)
  const [showForm, setShowForm] = useState(false)
  const [form, setForm] = useState<RustRconFormState>(emptyRustRconForm)
  const [saving, setSaving] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<RustRconBinding | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [saveError, setSaveError] = useState('')

  const resetForm = useCallback(() => {
    setShowForm(false)
    setEditing(null)
    setForm(emptyRustRconForm())
  }, [])

  const openCreate = useCallback(() => {
    setEditing(null)
    setForm(emptyRustRconForm())
    setSaveError('')
    setShowForm(true)
  }, [])

  const openEdit = useCallback((binding: RustRconBinding) => {
    if (togglingIds.has(binding.id)) return
    setEditing(binding)
    setForm(formFromBinding(binding))
    setSaveError('')
    setShowForm(true)
  }, [togglingIds])

  const handleSubmit = useCallback(
    async (event: FormEvent) => {
      event.preventDefault()
      if (saving || (editing && togglingIds.has(editing.id))) return
      const alias = form.alias.trim()
      const host = form.host.trim()
      const port = decimalInteger(form.port)
      const name = form.name.trim()

      if (!alias) {
        setSaveError('请填写触发词')
        return
      }
      if (!host) {
        setSaveError('请填写服务器地址')
        return
      }
      if (!Number.isFinite(port) || port < 1 || port > 65535) {
        setSaveError('端口须为 1–65535 的十进制整数')
        return
      }
      if (!editing && !form.password.trim()) {
        setSaveError('请填写 RCON 密码')
        return
      }

      const allowedQqIds = parseQqInput(form.allowedQqText)
      const qqError = validateQqList(allowedQqIds)
      if (qqError) {
        setSaveError(qqError)
        return
      }

      setSaveError('')
      setSaving(true)
      try {
        const values = { alias, host, port, enabled: form.enabled, name: name || null }
        if (editing) {
          const patch: RustRconBindingUpdate = changedFields<typeof values>(values, editing)
          if (formatQqInput(allowedQqIds) !== formatQqInput(editing.allowed_qq_ids)) patch.allowed_qq_ids = allowedQqIds
          if (form.password.trim()) patch.password = form.password
          if (!Object.keys(patch).length) {
            resetForm()
            return
          }
          saved(await updateRustRconBinding(editing.id, patch))
          showToast('success', 'RCON 绑定已更新')
        } else {
          saved(await createRustRconBinding({ ...values, password: form.password, allowed_qq_ids: allowedQqIds }))
          showToast('success', 'RCON 绑定已创建')
        }
        resetForm()
      } catch (err) {
        setSaveError(formatApiError(err, '保存失败'))
      } finally {
        setSaving(false)
      }
    },
    [editing, form, resetForm, saved, saving, showToast, togglingIds],
  )

  const handleDelete = useCallback(async () => {
    if (!deleteTarget || deleting || togglingIds.has(deleteTarget.id)) return
    setDeleting(true)
    try {
      await deleteRustRconBinding(deleteTarget.id)
      showToast('success', 'RCON 绑定已删除')
      removed(deleteTarget.id)
      setDeleteTarget(null)
    } catch (err) {
      showToast('error', formatApiError(err, '删除失败'))
    } finally {
      setDeleting(false)
    }
  }, [deleteTarget, deleting, removed, showToast, togglingIds])

  const savedForm = editing ? formFromBinding(editing) : emptyRustRconForm()
  return {
    dirty: showForm && fieldsChanged(form, savedForm),
    saveError,
    discard: () => {
      setForm(savedForm)
      setSaveError('')
    },
    bindings,
    loading,
    error,
    retryLoad,
    showForm,
    editingId: editing?.id ?? null,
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
