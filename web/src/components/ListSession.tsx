import { useLayoutEffect, useState, type ReactNode } from 'react'
import { useLocation } from 'react-router-dom'
import { ListMemory } from '../hooks/useListState'

function ScrollReset() {
  const { pathname } = useLocation()
  useLayoutEffect(() => {
    const previous = history.scrollRestoration
    history.scrollRestoration = 'manual'
    return () => { history.scrollRestoration = previous }
  }, [])
  useLayoutEffect(() => { window.scrollTo(0, 0) }, [pathname])
  return null
}

export function ListSession({ children }: { children: ReactNode }) {
  const [memory] = useState(() => new Map<string, unknown>())
  return (
    <ListMemory.Provider value={memory}>
      <ScrollReset />
      {children}
    </ListMemory.Provider>
  )
}
