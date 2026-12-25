import { useRef, useState } from 'react'
import { ApiClientError, getSettings, patchSettings, reloadCommandSettings } from '../api/client'
import type { Settings } from '../api/types'
import { useToast } from '../contexts/ToastContext'
import type { CommandPatch } from '../pages/settings/commandsForm'
import { formatApiError } from '../utils/apiError'

export function useCommandSave(onRead: (settings: Settings) => void, success: string) {
  const { showToast } = useToast()
  const [unconfirmed, setUnconfirmed] = useState<CommandPatch>()
  const [busy, setBusy] = useState(false)
  const busyRef = useRef(false)

  const submit = async (patch: CommandPatch) => {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    try {
      const result = await patchSettings(patch)
      setUnconfirmed(undefined)
      onRead(result)
      showToast('success', success)
    } catch (error) {
      if (error instanceof ApiClientError && error.status >= 400 && error.status < 500) {
        showToast('error', formatApiError(error, '保存失败'))
      } else {
        // A server write may have committed without an acknowledged reload.
        // The next explicit save includes these same fields, including reversals.
        setUnconfirmed(patch)
        showToast('error', '命令设置结果未确认，请重新读取或确认后保存')
      }
    } finally {
      busyRef.current = false
      setBusy(false)
    }
  }

  const verify = async () => {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    try {
      onRead(await getSettings())
    } catch (error) {
      showToast('error', formatApiError(error, '读取命令设置失败'))
    } finally {
      busyRef.current = false
      setBusy(false)
    }
  }

  const reload = async () => {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    try {
      onRead(await reloadCommandSettings())
      showToast('info', '已重新加载数据库中的设置，请核对当前状态')
    } catch (error) {
      showToast('error', formatApiError(error, '重新加载命令设置失败'))
    } finally {
      busyRef.current = false
      setBusy(false)
    }
  }

  return { busy, submit, verify, reload, unconfirmed }
}
