import { useEffect, useRef, useState } from 'react'
import { getRunningPushBatches } from '../../api/client'
import type { PushBatch } from '../../api/types'
import { formatApiError } from '../../utils/apiError'

type ReadPage = (signal: AbortSignal) => Promise<void>

export function usePushPolling(readPage: ReadPage, fallback: string) {
  const [runningBatches, setRunningBatches] = useState<PushBatch[]>([])
  const [result, setResult] = useState<{ query: ReadPage; hasPage: boolean; error: string }>()
  const active = useRef<{ refresh: () => Promise<void>; stop: () => void } | null>(null)
  const writes = useRef(0)

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined
    let request: { batches: AbortController; page: AbortController } | null = null
    const stop = () => {
      clearTimeout(timer)
      request?.batches.abort()
      request?.page.abort()
      request = null
    }
    const showError = (error: string) => {
      setResult((prev) => ({
        query: readPage,
        hasPage: prev?.query === readPage && prev.hasPage,
        error,
      }))
    }
    const loadPage = async (page: AbortController) => {
      try {
        await readPage(page.signal)
        if (!page.signal.aborted) setResult({ query: readPage, hasPage: true, error: '' })
        return true
      } catch (err) {
        if (!page.signal.aborted) {
          // 页面内的 Promise.all 首次失败时，取消尚未返回的其他读取。
          page.abort()
          showError(formatApiError(err, fallback))
        }
        return false
      }
    }
    const refresh = async (canRetry = true) => {
      if (request || writes.current) return
      clearTimeout(timer)
      const current = { batches: new AbortController(), page: new AbortController() }
      request = current
      // 通常只需在批次查询后读一次页面。分页较慢时让列表先显示。
      let earlyPage: Promise<boolean> | undefined
      timer = setTimeout(() => { earlyPage = loadPage(current.page) }, 150)
      let batches: PushBatch[] | undefined
      let batchError = ''
      try {
        batches = await getRunningPushBatches(current.batches.signal)
      } catch (err) {
        batchError = formatApiError(err, '加载运行批次失败')
      }
      if (request !== current) return
      clearTimeout(timer)
      if (batches) setRunningBatches(batches)
      if (batches?.length === 0 && earlyPage) {
        // 首次打开或写入后也可能恰逢末批结束，提前发出的请求即使晚返回也可能是旧快照。
        current.page.abort()
        current.page = new AbortController()
        earlyPage = undefined
      }
      const loaded = await (earlyPage ?? loadPage(current.page))
      if (request !== current) return
      request = null
      if (loaded && batchError) showError(batchError)

      if (batches?.length) {
        timer = setTimeout(refresh, 2000)
      } else if (canRetry && (!loaded || !batches)) {
        timer = setTimeout(() => void refresh(false), 2000)
      }
    }
    active.current = { refresh, stop }
    void refresh()
    return () => {
      active.current = null
      stop()
    }
  }, [readPage, fallback])

  function beginWrite() {
    writes.current += 1
    active.current?.stop()
  }

  async function finishWrite(batch?: PushBatch | null) {
    writes.current -= 1
    if (!active.current) return
    if (batch) {
      setRunningBatches((prev) => {
        const rest = prev.filter((b) => b.id !== batch.id)
        return batch.status === 'running' ? [batch, ...rest] : rest
      })
    }
    // 中止期间可能已切换筛选条件，始终刷新当前页面。
    if (!writes.current) await active.current.refresh()
  }

  return {
    runningBatches, beginWrite, finishWrite,
    refresh: () => active.current?.refresh(),
    hasPage: result?.query === readPage && result.hasPage,
    loading: result?.query !== readPage,
    error: result?.query === readPage ? result.error : '',
  }
}
