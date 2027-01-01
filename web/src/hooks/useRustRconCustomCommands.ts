import { changedFields, fieldsChanged } from '../utils/formChanges'
import { useCallback, useMemo, useState, type FormEvent } from 'react'
import {
  createRustRconCustomCommand,
  deleteRustRconCustomCommand,
  getRustRconBindings,
  getRustRconCustomCommands,
  updateRustRconCustomCommand,
} from '../api/client'
import type { RustRconCustomCommand, RustRconCustomCommandUpdate } from '../api/types'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { useRustRconRows } from './useRustRconRows'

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

export interface RustRconCustomCommandFormState {
  name: string
  template: string
  binding_id: string
  allowedQqText: string
  enabled: boolean
}

export function emptyRustRconCustomCommandForm(
  defaultBindingId = '',
): RustRconCustomCommandFormState {
  return {
    name: '',
    template: 'giveto {steamid} ',
    binding_id: defaultBindingId,
    allowedQqText: '',
    enabled: true,
  }
}

function formFromItem(item: RustRconCustomCommand): RustRconCustomCommandFormState {
  return {
    name: item.name,
    template: item.template,
    binding_id: String(item.binding_id),
    allowedQqText: formatQqInput(item.allowed_qq_ids),
    enabled: item.enabled,
  }
}

async function readCommands() {
  const [commands, bindings] = await Promise.all([getRustRconCustomCommands(), getRustRconBindings()])
  return { items: commands.items, bindings }
}

export function useRustRconCustomCommands() {
  const { showToast } = useToast()
  const { items, bindings, loading, error, retryLoad, saved, removed, togglingIds, handleToggleEnabled } =
    useRustRconRows(readCommands, updateRustRconCustomCommand)
  const [editing, setEditing] = useState<RustRconCustomCommand | null>(null)
  const [showForm, setShowForm] = useState(false)
  const [form, setForm] = useState<RustRconCustomCommandFormState>(
    emptyRustRconCustomCommandForm(),
  )
  const [saving, setSaving] = useState(false)
  const [deleteTarget, setDeleteTarget] = useState<RustRconCustomCommand | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [saveError, setSaveError] = useState('')

  const defaultBindingId = useMemo(() => {
    const enabled = bindings.filter((item) => item.enabled)
    const source = enabled.length > 0 ? enabled : bindings
    return source[0] ? String(source[0].id) : ''
  }, [bindings])

  const bindingLabel = useCallback(
    (bindingId: number) => {
      const binding = bindings.find((item) => item.id === bindingId)
      if (!binding) return `#${bindingId}`
      return binding.name ? `${binding.alias}（${binding.name}）` : binding.alias
    },
    [bindings],
  )

  const resetForm = useCallback(() => {
    setForm(emptyRustRconCustomCommandForm(defaultBindingId))
    setEditing(null)
    setShowForm(false)
  }, [defaultBindingId])

  const openCreate = useCallback(() => {
    setForm(emptyRustRconCustomCommandForm(defaultBindingId))
    setEditing(null)
    setSaveError('')
    setShowForm(true)
  }, [defaultBindingId])

  const openEdit = useCallback((item: RustRconCustomCommand) => {
    if (togglingIds.has(item.id)) return
    setForm(formFromItem(item))
    setEditing(item)
    setSaveError('')
    setShowForm(true)
  }, [togglingIds])

  const handleSubmit = useCallback(
    async (event: FormEvent) => {
      event.preventDefault()
      if (saving || (editing && togglingIds.has(editing.id))) return
      const bindingId = Number(form.binding_id)
      if (!form.name.trim()) {
        setSaveError('请填写指令名')
        return
      }
      if (!form.template.trim()) {
        setSaveError('请填写命令模板')
        return
      }
      if (!Number.isInteger(bindingId) || bindingId <= 0) {
        setSaveError('请选择 RCON 服务器绑定')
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
        const values = {
          name: form.name.trim(),
          template: form.template.trim(),
          binding_id: bindingId,
          enabled: form.enabled,
        }
        if (editing) {
          const patch: RustRconCustomCommandUpdate = changedFields<typeof values>(values, editing)
          if (formatQqInput(allowedQqIds) !== formatQqInput(editing.allowed_qq_ids)) patch.allowed_qq_ids = allowedQqIds
          if (!Object.keys(patch).length) {
            resetForm()
            return
          }
          saved(await updateRustRconCustomCommand(editing.id, patch))
          showToast('success', '自定义指令已更新')
        } else {
          saved(await createRustRconCustomCommand({ ...values, allowed_qq_ids: allowedQqIds }))
          showToast('success', '自定义指令已添加')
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
      await deleteRustRconCustomCommand(deleteTarget.id)
      showToast('success', '自定义指令已删除')
      removed(deleteTarget.id)
      setDeleteTarget(null)
    } catch (err) {
      showToast('error', formatApiError(err, '删除失败'))
    } finally {
      setDeleting(false)
    }
  }, [deleteTarget, deleting, removed, showToast, togglingIds])

  const savedForm = editing ? formFromItem(editing) : emptyRustRconCustomCommandForm(defaultBindingId)
  return {
    dirty: showForm && fieldsChanged(form, savedForm),
    saveError,
    discard: () => {
      setForm(savedForm)
      setSaveError('')
    },
    items,
    bindings,
    bindingLabel,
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
