import { useSyncExternalStore } from 'react'
import type { PushSettingsCommand } from '../../api/types'

type Pending = { command: PushSettingsCommand; cancelling: boolean }
type Receipt = { id: string; outcome: 'committed' | 'conflict' | 'unwritten' }
type Snapshot = { current?: Pending; revision: number; receipt?: Receipt }

// Only the unresolved command survives a reload. The revision invalidates reads
// started by another editor in this tab. The ID retires only its restored fields.
const requests = new Map<string, Snapshot>()
const listeners = new Set<() => void>()

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

function read(key: string): Snapshot {
  const cached = requests.get(key)
  if (cached) return cached
  let current: Pending | undefined
  try {
    const value = JSON.parse(sessionStorage.getItem(key) ?? 'null')
    if (typeof value?.command?.command_id === 'string' && typeof value.cancelling === 'boolean') {
      current = value
    }
  } catch { /* Storage may be unavailable. */ }
  const snapshot = { current, revision: 0 }
  requests.set(key, snapshot)
  return snapshot
}

function put(key: string, snapshot: Snapshot) {
  requests.set(key, snapshot)
  try {
    if (snapshot.current) sessionStorage.setItem(key, JSON.stringify(snapshot.current))
    else sessionStorage.removeItem(key)
  } catch { /* In-memory recovery still works across route changes. */ }
  listeners.forEach(listener => listener())
}

export function usePendingPushSettings(username: string) {
  const key = 'cyxcbot_push_settings_' + username
  const snapshot = useSyncExternalStore(subscribe, () => read(key), () => read(key))
  return {
    ...snapshot,
    start(command: PushSettingsCommand, cancelling = false) {
      const attempt = { command, cancelling }
      const { revision } = snapshot
      put(key, { current: attempt, revision })
      return (detached: boolean, outcome: Receipt['outcome']) => {
        // A detached editor must not acknowledge a newer retry or cancellation.
        if (read(key).current !== attempt) return
        put(key, detached
          ? { revision: revision + 1, receipt: { id: command.command_id, outcome } }
          : { revision })
      }
    },
  }
}
