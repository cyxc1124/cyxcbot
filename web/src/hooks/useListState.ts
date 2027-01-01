import { createContext, useContext, useLayoutEffect, useRef, useState } from 'react'

// 只在当前管理员的页面内存中保存筛选条件和位置，不缓存表单或勾选的操作对象。
export const ListMemory = createContext<Map<string, unknown> | null>(null)

export function useListState<T>(key: string, initial: T) {
  const memory = useContext(ListMemory)
  const [value, setValue] = useState<T>(() => memory?.has(key) ? memory.get(key) as T : initial)
  useLayoutEffect(() => { memory?.set(key, value) }, [key, memory, value])
  return [value, setValue] as const
}

export function usePanelScroll<T extends HTMLElement>(list: string, ready: boolean, follow = false) {
  const panel = useRef<T>(null)
  const memory = useContext(ListMemory)
  useLayoutEffect(() => {
    const element = panel.current
    if (!element || !memory || !ready) return
    const key = 'panel:' + list
    if (follow) {
      memory.delete(key)
      return
    }
    const offset = memory.get(key)
    if (typeof offset === 'number') element.scrollTop = offset
    return () => { memory.set(key, element.scrollTop) }
  }, [list, ready, memory, follow])
  return panel
}

export function useListScroll(list: string, active = true) {
  const memory = useContext(ListMemory)
  useLayoutEffect(() => {
    if (!memory) return
    if (!active) {
      window.scrollTo(0, 0)
      return
    }
    const key = 'scroll:' + list
    const target = Number(memory.get(key) ?? 0)
    const controller = new AbortController()
    const options = { signal: controller.signal, passive: true }
    const remember = () => memory.set(key, window.scrollY)
    window.scrollTo(0, target)
    if (window.scrollY >= target - 1) {
      window.addEventListener('scroll', remember, options)
      return () => controller.abort()
    }

    // 列表异步加载后页面才足够高。用户开始操作就停止定位。
    const restoring = new AbortController()
    const stop = () => {
      observer.disconnect()
      restoring.abort()
      window.clearTimeout(timeout)
      window.addEventListener('scroll', remember, options)
    }
    const observer = new ResizeObserver(() => {
      window.scrollTo(0, target)
      if (window.scrollY >= target - 1) stop()
    })
    const timeout = window.setTimeout(stop, 6000)
    observer.observe(document.body)
    for (const event of ['wheel', 'pointerdown', 'keydown', 'touchstart']) {
      window.addEventListener(event, stop, { signal: restoring.signal, passive: true })
    }
    return () => {
      controller.abort()
      stop()
    }
  }, [active, list, memory])
}
