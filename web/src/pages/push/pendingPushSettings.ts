import { useSyncExternalStore } from 'react'
import type { PushSettingsCommand } from '../../api/types'

type Pending = { command: PushSettingsCommand; cancelling: boolean }

// Keep only the unresolved command across navigation, never the editor's read baseline.
// A full reload can also recover it when the tab permits session storage.
const requests = new Map<string, Pending | undefined>()
const listeners = new Set<() => void>()

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

function read(key: string) {
  if (!requests.has(key)) {
    let request: Pending | undefined
    try {
      const value = JSON.parse(sessionStorage.getItem(key) ?? 'null')
      if (typeof value?.command?.command_id === 'string' && typeof value.cancelling === 'boolean') {
        request = value
      }
    } catch { /* Storage may be unavailable. */ }
    requests.set(key, request)
  }
  return requests.get(key)
}

function put(key: string, request?: Pending) {
  requests.set(key, request)
  try {
    if (request) sessionStorage.setItem(key, JSON.stringify(request))
    else sessionStorage.removeItem(key)
  } catch { /* In-memory recovery still works across route changes. */ }
  listeners.forEach(listener => listener())
}

export function usePendingPushSettings(username: string) {
  const key = 'cyxcbot_push_settings_' + username
  const current = useSyncExternalStore(subscribe, () => read(key), () => read(key))
  return {
    current,
    start(command: PushSettingsCommand, cancelling = false) {
      const attempt = { command, cancelling }
      put(key, attempt)
      return () => {
        // A detached editor must not acknowledge a newer retry or cancellation.
        if (read(key) === attempt) put(key)
      }
    },
  }
}
