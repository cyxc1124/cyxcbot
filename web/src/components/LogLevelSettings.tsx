import { useEffect, useState } from 'react'
import { getSettings, patchSettings } from '../api/client'
import type { LogLevel, Settings } from '../api/types'
import { useToast } from '../contexts/ToastContext'
import { formatApiError } from '../utils/apiError'
import { LOG_LEVEL_CLASS, OUTPUT_LOG_LEVELS } from '../pages/logsDisplay'
import { LoadErrorBanner } from './LoadErrorBanner'

type OutputLevels = Pick<Settings, 'log_level' | 'log_file_level'>
type SaveError = { attempted: LogLevel; message: string }

export function LogLevelSettings({ refreshKey }: { refreshKey: number }) {
  const { showToast } = useToast()
  const [saved, setSaved] = useState<OutputLevels | null>(null)
  const [pending, setPending] = useState<Partial<OutputLevels>>({})
  const [loadedKey, setLoadedKey] = useState<number | null>(null)
  const [error, setError] = useState('')
  const [saveErrors, setSaveErrors] = useState<Partial<Record<keyof OutputLevels, SaveError>>>({})

  const loading = loadedKey !== refreshKey
  const saving = Boolean(pending.log_level || pending.log_file_level)
  useEffect(() => {
    // Wait for both independent PATCHes before reading their committed values.
    if (!loading || saving) return
    const controller = new AbortController()
    const { signal } = controller
    const load = async () => {
      try {
        const data = await getSettings(signal)
        if (signal.aborted) return
        setSaved({ log_level: data.log_level, log_file_level: data.log_file_level })
        // A timed-out save may have committed, or another tab may have applied it.
        setSaveErrors((current) => ({
          log_level: current.log_level?.attempted === data.log_level ? undefined : current.log_level,
          log_file_level: current.log_file_level?.attempted === data.log_file_level ? undefined : current.log_file_level,
        }))
        setError('')
      } catch (err) {
        if (signal.aborted) return
        setSaved(null)
        setError(formatApiError(err, '加载日志设置失败'))
      }
      setLoadedKey(refreshKey)
    }
    void load()
    return () => controller.abort()
  }, [loading, saving, refreshKey])

  const handleChange = async (key: keyof OutputLevels, level: LogLevel) => {
    if (!saved || loading || pending[key] || saved[key] === level) return
    setPending((current) => ({ ...current, [key]: level }))
    setSaveErrors((current) => ({ ...current, [key]: undefined }))
    try {
      const data = await patchSettings({ [key]: level })
      setSaved((current) => current && ({ ...current, [key]: data[key] }))
      showToast('success', `${key === 'log_level' ? '终端' : '文件'}日志级别已切换为 ${data[key]}`)
    } catch (err) {
      setSaveErrors((current) => ({ ...current, [key]: { attempted: level, message: formatApiError(err, '保存日志设置失败，请重试') } }))
    } finally {
      setPending((current) => ({ ...current, [key]: undefined }))
    }
  }

  return (
    <section aria-label="日志输出级别" className="flex flex-col gap-3 border-t border-border pt-4">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <h3 className="text-sm font-semibold text-foreground">输出级别</h3>
        <span className="text-xs text-muted-foreground">
          {loading ? '加载中…' : saved ? `终端 ${saved.log_level} · 文件 ${saved.log_file_level}` : '未加载'}
        </span>
      </div>
      <div className="flex flex-col items-start gap-3" aria-busy={loading}>
        <p id="log-output-help" className="text-xs text-muted-foreground">
          点击级别即保存并立即生效，终端、文件与 Web 显示筛选各自独立。
        </p>
        {!loading && error && <LoadErrorBanner message={error} onRetry={() => setLoadedKey(null)} />}
        <div className="grid w-full gap-3 xl:grid-cols-2">
          {(['log_level', 'log_file_level'] as const).map((key) => (
            <fieldset
              key={key}
              disabled={!saved || loading || Boolean(pending[key])}
              className="min-w-0 max-w-full"
              aria-describedby="log-output-help"
              aria-busy={Boolean(pending[key])}
            >
              <legend className="mb-2 text-xs font-medium text-foreground">
                {key === 'log_level' ? '终端日志级别' : '文件日志级别'}
              </legend>
              <div className="log-level-group">
                {OUTPUT_LOG_LEVELS.map((level) => (
                  <label key={level} className={`log-level-chip ${LOG_LEVEL_CLASS[level]}`}>
                    <input
                      type="radio"
                      name={key}
                      value={level}
                      checked={(pending[key] ?? (loading ? undefined : saved?.[key])) === level}
                      onChange={() => handleChange(key, level)}
                      className="peer sr-only"
                    />
                    <span className="log-level-choice">
                      <span className="size-1.5 shrink-0 rounded-full bg-current" aria-hidden="true" />
                      {level}
                    </span>
                  </label>
                ))}
              </div>
              {pending[key] && <p role="status" className="mt-2 text-xs text-muted-foreground">保存中…</p>}
              {saveErrors[key] && <p role="alert" className="mt-2 text-xs text-[var(--status-danger-fg)]">{saveErrors[key]?.message}</p>}
            </fieldset>
          ))}
        </div>
        <p className="text-xs text-muted-foreground">文件日志未启用时仅保存级别；较低级别会产生更多日志。</p>
      </div>
    </section>
  )
}
