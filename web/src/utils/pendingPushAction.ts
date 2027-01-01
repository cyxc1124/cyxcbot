import type { PushQueueItem, PushQueueTarget, User } from '../api/types'

type Recipient = Pick<PushQueueTarget,
  'id' | 'channel' | 'target_type' | 'target_id' | 'status' | 'channel_available' | 'owner_batch_id'>

export type ActionItem = Pick<PushQueueItem, 'id' | 'version' | 'media_status' | 'media_note'> &
  Partial<Pick<PushQueueItem, 'source_name' | 'source_key' | 'event_id' | 'summary' | 'handler_available' | 'release_blocked_reason'>> &
  { targets: Recipient[] }

export type PushCommand = {
  id: string
  kind: 'release' | 'retry' | 'ignore'
  items: ActionItem[]
  intervalSeconds: number
  allowUncertain: boolean
}

export type PendingPushAction = { command: PushCommand; error?: string; memoryOnly?: boolean }

const storageKey = 'cyxcbot.push.action.v1'
const listeners = new Set<() => void>()
let current: { owner: string; pending: PendingPushAction | null } | undefined

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

// 只保留原请求参数及确认所需的待决目标。正文、摘要、链接、错误信息和查询缓存不落盘。
function save(owner: string, command: PushCommand): boolean {
  try {
    const items = command.items.map(({ id, version, media_status, targets }) => ({
      id, version, media_status: media_status ?? 'none', media_note: null,
      targets: targets
        .filter(t => !t.owner_batch_id && ['pending', 'failed', 'uncertain'].includes(t.status))
        .map(({ id, channel, target_type, target_id, status, channel_available }) => ({
          id, channel, target_type, target_id, status, channel_available,
        })),
    }))
    const { id, kind, intervalSeconds, allowUncertain } = command
    sessionStorage.setItem(storageKey, JSON.stringify({ owner, command: { id, kind, intervalSeconds, allowUncertain, items } }))
    return true
  } catch {
    return false
  }
}

function positive(value: number) {
  return Number.isSafeInteger(value) && value > 0
}

function validItem(item: ActionItem) {
  return item && positive(item.id) && positive(item.version) &&
    typeof item.media_status === 'string' && Array.isArray(item.targets) &&
    item.targets.every(t => t && typeof t.channel === 'string' &&
      (t.target_type === 'group' || t.target_type === 'user') &&
      typeof t.target_id === 'string' && ['pending', 'failed', 'uncertain'].includes(t.status) &&
      (t.channel_available === undefined || typeof t.channel_available === 'boolean'))
}

function restore(owner: string): PendingPushAction | null {
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) ?? 'null')
    const command: PushCommand = saved?.command
    if (saved?.owner !== owner || !command || typeof command.id !== 'string' ||
      !/^[a-f0-9]{32}$/.test(command.id) ||
      !['ignore', 'release', 'retry'].includes(command.kind) ||
      !Number.isSafeInteger(command.intervalSeconds) ||
      (command.kind === 'ignore'
        ? command.intervalSeconds !== 0 || command.allowUncertain
        : command.intervalSeconds < 1 || command.intervalSeconds > 3600) ||
      typeof command.allowUncertain !== 'boolean' || !Array.isArray(command.items) ||
      !command.items.length || command.items.length > 200 || !command.items.every(validItem) ||
      new Set(command.items.map(item => item.id)).size !== command.items.length) return null
    return { command, error: '已恢复上次提交的原命令，结果尚未确认' }
  } catch {
    return null
  }
}

function removeSaved() {
  try { sessionStorage.removeItem(storageKey) } catch { /* 当前标签页仍可使用内存状态。 */ }
}

export function clearPendingPushAction() {
  current = undefined
  removeSaved()
  listeners.forEach(listener => listener())
}

function actionOwner(user: User) {
  return JSON.stringify([user.id, user.username])
}

// 登录过期后仍可核实原请求。等服务端确认身份后再判断是否属于同一管理员。
export function reconcilePushActionOwner(user: User) {
  const owner = actionOwner(user)
  if (!user.is_admin || (current && current.owner !== owner)) {
    clearPendingPushAction()
  } else if (!current) {
    const pending = restore(owner)
    if (!pending) removeSaved()
    current = { owner, pending }
  }
}

export function pushActionsFor(user: User) {
  const owner = actionOwner(user)
  if (current?.owner !== owner) current = { owner, pending: restore(owner) }
  const state = current
  return {
    subscribe,
    read: () => state === current ? state.pending : null,
    // 路由重建时只跟踪上一个页面尚未结束的请求，后续操作由新页面自行刷新。
    watchInFlight(onSettled: () => void) {
      const attempt = state.pending
      if (!attempt || attempt.error) return
      const unsubscribe = subscribe(() => {
        if (state.pending === attempt) return
        unsubscribe()
        if (state === current) onSettled()
      })
      return unsubscribe
    },
    // 离开路由后原请求仍能结算，退出登录或后续请求已经接管时丢弃旧回调。
    replace(expected: PendingPushAction | null, next: PendingPushAction | null) {
      if (state !== current || state.pending !== expected) return false
      if (next) {
        next.memoryOnly = !save(owner, next.command)
      } else {
        removeSaved()
      }
      state.pending = next
      listeners.forEach(listener => listener())
      return true
    },
  }
}
