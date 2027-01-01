import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { useLoadingOnKeyChange } from '../../hooks/useLoadingOnKeyChange'
import { useMountAsync } from '../../hooks/useMountAsync'
import {
  getSettings,
  logoutBilibili,
  patchSettings,
  reapplyXMonitor,
} from '../../api/client'
import type { Settings } from '../../api/types'
import { useToast } from '../../contexts/ToastContext'
import { formatApiError } from '../../utils/apiError'

type SettingsPatch = Parameters<typeof patchSettings>[0]

interface SettingsContextValue {
  settings: Settings | null
  setSettings: React.Dispatch<React.SetStateAction<Settings | null>>
  loading: boolean
  error: string
  load: () => Promise<void>
  retryLoad: () => void
  saving: boolean
  formDisabled: boolean
  /** 仅提交传入字段，避免跨设置页脏数据互相覆盖 */
  savePartial: (payload: SettingsPatch, reportError: (message: string) => void) => Promise<boolean>
  retryXMonitor: () => Promise<void>
  loggingOut: boolean
  showLogoutConfirm: boolean
  setShowLogoutConfirm: (open: boolean) => void
  handleLogout: () => Promise<void>
}

const SettingsContext = createContext<SettingsContextValue | null>(null)

export function SettingsProvider({ children }: { children: ReactNode }) {
  const { showToast } = useToast()
  const [settings, setSettings] = useState<Settings | null>(null)
  const [loading, setLoading] = useLoadingOnKeyChange('settings')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [loggingOut, setLoggingOut] = useState(false)
  const [showLogoutConfirm, setShowLogoutConfirm] = useState(false)

  const reading = useRef<AbortController | null>(null)
  useEffect(() => () => reading.current?.abort(), [])

  const load = useCallback(async () => {
    reading.current?.abort()
    const controller = new AbortController()
    reading.current = controller
    try {
      const data = await getSettings(controller.signal)
      if (controller.signal.aborted) return
      setSettings(data)
      setError('')
    } catch (err) {
      if (!controller.signal.aborted) setError(formatApiError(err, '加载失败'))
    } finally {
      if (!controller.signal.aborted) setLoading(false)
    }
  }, [setLoading])

  useMountAsync(load)

  const retryLoad = useCallback(() => {
    setLoading(true)
    void load()
  }, [load, setLoading])

  const savePartial = useCallback(async (payload: SettingsPatch, reportError: (message: string) => void) => {
    reportError('')
    setSaving(true)
    try {
      const updated = await patchSettings(payload)
      // 总开关与模型卡片可并发保存，不能用总开关回执中的整份旧列表覆盖卡片。
      setSettings(current => current && payload.ai_image_vision_enabled !== undefined
        ? { ...updated, ai_image_vision_providers: current.ai_image_vision_providers }
        : updated)
      showToast('success', '设置已保存')
      return true
    } catch (err) {
      const message = formatApiError(err, '保存失败')
      reportError(message)
      showToast('error', message)
      return false
    } finally {
      setSaving(false)
    }
  }, [showToast])

  const retryXMonitor = useCallback(async () => {
    setSaving(true)
    try {
      const updated = await reapplyXMonitor()
      setSettings(updated)
      if (updated.x_monitor_session_pending) {
        showToast('error', 'X 监控会话仍未生效，请检查代理设置')
      } else {
        showToast('success', '已重新应用当前 X 监控设置')
      }
    } catch (err) {
      showToast('error', formatApiError(err, '重新应用 X 监控设置失败'))
    } finally {
      setSaving(false)
    }
  }, [showToast])

  const handleLogout = useCallback(async () => {
    setLoggingOut(true)
    try {
      const result = await logoutBilibili()
      setShowLogoutConfirm(false)
      showToast('success', result.message)
      await load()
    } catch (err) {
      showToast('error', err instanceof Error ? err.message : '退出失败')
    } finally {
      setLoggingOut(false)
    }
  }, [load, showToast])

  const value = useMemo(
    () => ({
      settings,
      setSettings,
      loading,
      error,
      load,
      retryLoad,
      saving,
      formDisabled: !settings,
      savePartial,
      retryXMonitor,
      loggingOut,
      showLogoutConfirm,
      setShowLogoutConfirm,
      handleLogout,
    }),
    [
      settings,
      loading,
      error,
      load,
      retryLoad,
      saving,
      savePartial,
      retryXMonitor,
      loggingOut,
      showLogoutConfirm,
      handleLogout,
    ],
  )

  return <SettingsContext.Provider value={value}>{children}</SettingsContext.Provider>
}

export function useSettingsForm() {
  const ctx = useContext(SettingsContext)
  // 设置页共享数据，提交错误只属于发起操作的表单。
  const [saveError, setSaveError] = useState('')
  if (!ctx) {
    throw new Error('useSettingsForm must be used within SettingsProvider')
  }
  return {
    ...ctx, saveError, setSaveError,
    savePartial: (payload: SettingsPatch) => ctx.savePartial(payload, setSaveError),
  }
}
