import type {
  AboutInfo,
  BilibiliAccount,
  BilibiliConnectionStatus,
  BotConnectionsStatus,
  ChangePasswordRequest,
  BilibiliLogoutResult,
  BilibiliQrcodeLoginResult,
  BilibiliQrcodeStart,
  CookieTestResult,
  DynamicMonitorStatus,
  DynamicTarget,
  DynamicTargetCreate,
  DynamicTargetUpdate,
  Friend,
  Group,
  GroupMessagePolicy,
  DouyinCookieStatus,
  DouyinLogoutResult,
  DouyinQrcodeLoginResult,
  DouyinQrcodeStart,
  DouyinLinkParserGroupPolicyList,
  DouyinLinkParserGroupPolicyMutation,
  DouyinLinkParserUserPolicyList,
  DouyinLinkParserUserPolicyMutation,
  XLinkParserGroupPolicyList,
  XLinkParserGroupPolicyMutation,
  XLinkParserUserPolicyList,
  XLinkParserUserPolicyMutation,
  LinkParserGroupPolicyList,
  LinkParserGroupPolicyMutation,
  LinkParserUserPolicyInput,
  LinkParserUserPolicyList,
  LinkParserUserPolicyMutation,
  PrivateMessagePolicy,
  PrivateStatusPolicy,
  GroupStatusPolicy,
  GroupSpecialTitlePolicy,
  StatusCheckDisplayOptions,
  LiveMonitorStatus,
  LiveTarget,
  LiveTargetCreate,
  LiveTargetUpdate,
  LoginRequest,
  MonitorActionResult,
  MonitorStatus,
  RecentLogsResponse,
  RuntimeLogEntry,
  AiImageCacheEntry,
  AiImageCachePage,
  AiImageVisionProviderInput,
  ProxiesResult,
  ProxyInput,
  ProxyTestRequest,
  ProxyTestResult,
  PushBatch,
  PushBatchAbortResponse,
  PushBatchListResponse,
  PushCategory,
  PushIgnoreResponse,
  PushQueueDetailResponse,
  PushQueueItem,
  PushQueueListResponse,
  PushRecordListResponse,
  PushReleaseResponse,
  PushSettings,
  PushSettingsCancellation,
  PushSettingsCommand,
  PushSettingsUpdate,
  PushSummary,
  VisionBalanceResult,
  VisionModelsResult,
  VisionProbeRequest,
  VisionProvidersResult,
  VisionTestResult,
  XBearerStatus,
  XBearerTestResult,
  XMonitorStatus,
  XTarget,
  XTargetCreate,
  XTargetUpdate,
  RustRconBinding,
  RustRconBindingCreate,
  RustRconBindingUpdate,
  RustRconGroupPolicyList,
  RustRconGroupPolicyMutation,
  RustRconUserPolicyList,
  RustRconUserPolicyMutation,
  RustPlayerOverviewItem,
  RustCheckInConfig,
  RustPlayerPointsUpdate,
  RustShopItem,
  RustShopItemCreate,
  RustShopItemListResponse,
  RustShopItemUpdate,
  RustRconCustomCommand,
  RustRconCustomCommandCreate,
  RustRconCustomCommandListResponse,
  RustRconCustomCommandUpdate,
  Settings,
  SettingsUpdate,
  SetupRequest,
  SetupStatus,
  SystemMonitorStatus,
  ConnectionsStatus,
  User,
} from './types'

import { clearPendingPushAction } from '../utils/pendingPushAction'
import { readLogStream } from './logStream'

const TOKEN_KEY = 'cyxcbot_access_token'
export const AUTH_VERSION_KEY = 'cyxcbot_auth_version'
const API_BASE = '/api/v1'
let authVersion = 0

export class ApiClientError extends Error {
  status: number
  code?: string

  constructor(message: string, status: number, code?: string) {
    super(message)
    this.name = 'ApiClientError'
    this.status = status
    this.code = code
  }
}

export function clearLegacyToken(): void {
  try {
    localStorage.removeItem(TOKEN_KEY)
    sessionStorage.removeItem(TOKEN_KEY)
  } catch {
    // Storage can be disabled; cookie authentication does not depend on it.
  }
}

function getAuthVersion(): string {
  try {
    return `${authVersion}:${localStorage.getItem(AUTH_VERSION_KEY) ?? ''}`
  } catch {
    return String(authVersion)
  }
}

function markAuthChanged(): void {
  authVersion += 1
  try {
    // A non-secret change marker lets other tabs ignore stale unauthorized replies.
    localStorage.setItem(AUTH_VERSION_KEY, `${Date.now()}:${Math.random()}`)
  } catch {
    // The in-memory version still protects requests in this tab.
  }
}

// Never rebind a document to a different user. A detached editor can still
// invoke a mutation or start a follow-up read long after its route closed.
let pageOwner: string | undefined
let adminSession: { username: string; onChange: () => void } | undefined

export function bindAdminSession(username: string, onChange: () => void) {
  pageOwner ??= username
  if (pageOwner !== username) {
    adminSession = undefined
    window.location.replace('/')
    return
  }
  const session = { username, onChange }
  adminSession = session
  return () => {
    if (adminSession !== session) return
    adminSession = undefined
    authVersion++
  }
}

export const ADMIN_CHANGED = '管理员身份已变更，请重新登录后核实原操作'

// This is not an ordinary write conflict. The original operator still needs
// to reconcile the command, even if this particular request was refused.
class AdminChangedError extends Error {
  readonly status = 409
  constructor() { super(ADMIN_CHANGED) }
}

function buildQuery(params: Record<string, string | number | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== '') {
      search.set(key, String(value))
    }
  }
  const qs = search.toString()
  return qs ? `?${qs}` : ''
}

/** 合并开发模式下 StrictMode 触发的并发相同 GET 请求 */
const inflightGetRequests = new Map<string, Promise<unknown>>()
// 同一资源下的写操作会改变列表，刷新时不能复用写入前的 GET。
const readGenerations = new Map([
  ['push', 0],
  ['groups', 0],
  ['private', 0],
  ['dynamic-targets', 0],
  ['live-targets', 0],
  ['x-targets', 0],
  ['rust-shop', 0],
  ['rust-rcon', 0],
])

async function requestResponse(
  path: string,
  options: RequestInit = {},
  auth = true,
  session?: typeof adminSession,
): Promise<Response> {
  const headers = new Headers(options.headers)
  if (session) headers.set('X-Cyxcbot-Expected-Admin', encodeURIComponent(session.username))
  headers.set('X-Cyxcbot-Session', 'cookie')
  if (!headers.has('Content-Type') && options.body) {
    headers.set('Content-Type', 'application/json')
  }

  const version = getAuthVersion()

  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...options,
      headers,
      credentials: 'same-origin',
    })
  } catch {
    throw new ApiClientError('后端服务暂不可用，数据暂时无法加载', 0)
  }

  if (session && session !== adminSession) throw new AdminChangedError()
  if (session && response.status === 409 && response.headers.get('X-Cyxcbot-Admin-Changed') === '1') {
    session.onChange()
    throw new AdminChangedError()
  }

  if (response.status === 401 && auth) {
    if (version !== getAuthVersion()) {
      throw new ApiClientError('登录状态已更新，请重试', 401)
    }
    if (!window.location.pathname.startsWith('/login') && !window.location.pathname.startsWith('/setup')) {
      window.location.href = '/login'
    }
    throw new ApiClientError('未授权，请重新登录', 401)
  }

  if (!response.ok) {
    let code = response.headers.get('X-Cyxcbot-Error-Code') ?? undefined
    let message = `请求失败 (${response.status})`
    if (response.status === 502 || response.status === 503 || response.status === 504) {
      message = '后端服务暂不可用，数据暂时无法加载'
    } else {
      try {
        const data = await response.json()
        if (typeof data?.code === 'string') code = data.code
        if (typeof data.detail === 'string') {
          message = data.detail
        } else if (Array.isArray(data.detail)) {
          message = data.detail.map((d: { msg?: string }) => d.msg ?? '').join('; ')
        }
      } catch {
        // ignore parse errors
      }
    }
    if (session && session !== adminSession) throw new AdminChangedError()
    throw new ApiClientError(message, response.status, code)
  }
  return response
}

async function request<T>(
  path: string,
  options: RequestInit = {},
  auth = true,
): Promise<T> {
  const guarded = path.startsWith('/push/') || path === '/settings' || path === reapplyXMonitorPath
  const session = guarded ? adminSession : undefined
  if (guarded && !session) throw new AdminChangedError()
  const method = (options.method ?? 'GET').toUpperCase()
  const resource = path.split(/[/?]/, 2)[1]
  const generation = readGenerations.get(resource)
  // 独立取消的请求不能共享 Promise，避免取消旧请求时影响新挂载的页面。
  const inflightKey = method === 'GET' && !options.signal
    ? `${path}:${generation ?? ''}:${auth ? getAuthVersion() : ''}`
    : null

  if (inflightKey) {
    const existing = inflightGetRequests.get(inflightKey)
    if (existing) {
      return existing as Promise<T>
    }
  }

  const execute = async (): Promise<T> => {
    const response = await requestResponse(path, options, auth, session)
    const data = response.status === 204 ? undefined : await response.json()
    if (session && session !== adminSession) throw new AdminChangedError()
    return data as T
  }

  if (!inflightKey) {
    if (method !== 'GET' && generation !== undefined) {
      try {
        return await execute()
      } finally {
        readGenerations.set(resource, readGenerations.get(resource)! + 1)
      }
    }
    return execute()
  }

  const promise = execute()
  inflightGetRequests.set(inflightKey, promise)
  try {
    return await promise
  } finally {
    inflightGetRequests.delete(inflightKey)
  }
}

// Auth & Setup
let pendingSessionChange = Promise.resolve()

function changeSession(path: string, options: RequestInit, auth = true): Promise<void> {
  // Keep logout after pending cookie issuance, so a late response cannot undo it.
  const change = pendingSessionChange.then(async () => {
    await request(path, options, auth)
    if (path === '/auth/logout' || path === '/setup') clearPendingPushAction()
    markAuthChanged()
  })
  pendingSessionChange = change.catch(() => {})
  return change
}

export const getSetupStatus = () =>
  request<SetupStatus>('/setup/status', {}, false)

export const postSetup = (data: SetupRequest) =>
  changeSession('/setup', { method: 'POST', body: JSON.stringify(data) }, false)

export const postLogin = (data: LoginRequest) =>
  changeSession('/auth/login', { method: 'POST', body: JSON.stringify(data) }, false)

export const postLogout = () => changeSession('/auth/logout', { method: 'POST' }, false)

export const getMe = () => request<User>('/auth/me')

// The original tab stays paused while another tab logs out or switches users.
export const checkSession = (signal: AbortSignal) => request<User>('/auth/me', { signal }, false)

export const putPassword = (data: ChangePasswordRequest) =>
  changeSession('/auth/password', { method: 'PUT', body: JSON.stringify(data) })

// Settings
export const getSettings = (signal?: AbortSignal) => request<Settings>('/settings', { signal })

export const patchSettings = (data: SettingsUpdate) =>
  request<Settings>('/settings', { method: 'PATCH', body: JSON.stringify(data) })

const reapplyXMonitorPath = '/settings/x-monitor/reapply'
export const reapplyXMonitor = () => request<Settings>(reapplyXMonitorPath, { method: 'POST' })

export const testCookie = () =>
  request<CookieTestResult>('/settings/test-cookie', { method: 'POST' })

// Bilibili login
export const getBilibiliQrcode = () =>
  request<BilibiliQrcodeStart>('/bilibili/login/qrcode')

export async function pollBilibiliQrcodeLogin(
  qrcode: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<BilibiliQrcodeLoginResult> {
  return request<BilibiliQrcodeLoginResult>('/bilibili/login/qrcode/poll', {
    method: 'POST',
    body: JSON.stringify({ qrcode }),
    signal,
  })
}

export const logoutBilibili = () =>
  request<BilibiliLogoutResult>('/bilibili/logout', { method: 'POST' })

export const getBilibiliAccounts = () =>
  request<BilibiliAccount[]>('/bilibili/accounts')

export const testBilibiliAccount = (uid: string) =>
  request<BilibiliConnectionStatus>(`/bilibili/accounts/${encodeURIComponent(uid)}/test`, { method: 'POST' })

export const removeBilibiliAccount = (uid: string) =>
  request<BilibiliLogoutResult>(`/bilibili/accounts/${encodeURIComponent(uid)}`, { method: 'DELETE' })

type TargetRevision = Pick<DynamicTarget, 'id' | 'created_at' | 'updated_at'>

function targetPath(type: 'dynamic' | 'live' | 'x', { id, created_at, updated_at }: TargetRevision, suffix = '') {
  // 时间戳按读取时的精度原样传回，转换成 JS Date 会丢失微秒。
  return `/${type}-targets/${id}${suffix}${buildQuery({ created_at, updated_at })}`
}

// Dynamic Targets
export const getDynamicTargets = () =>
  request<DynamicTarget[]>('/dynamic-targets')

export const createDynamicTarget = (data: DynamicTargetCreate) =>
  request<DynamicTarget>('/dynamic-targets', { method: 'POST', body: JSON.stringify(data) })

export const updateDynamicTarget = (target: TargetRevision, data: DynamicTargetUpdate) =>
  request<DynamicTarget>(targetPath('dynamic', target), { method: 'PATCH', body: JSON.stringify(data) })

export const deleteDynamicTarget = (target: TargetRevision) =>
  request<void>(targetPath('dynamic', target), { method: 'DELETE' })

// Live Targets
export const getLiveTargets = () => request<LiveTarget[]>('/live-targets')

export const createLiveTarget = (data: LiveTargetCreate) =>
  request<LiveTarget>('/live-targets', { method: 'POST', body: JSON.stringify(data) })

export const updateLiveTarget = (target: TargetRevision, data: LiveTargetUpdate) =>
  request<LiveTarget>(targetPath('live', target), { method: 'PATCH', body: JSON.stringify(data) })

export const deleteLiveTarget = (target: TargetRevision) =>
  request<void>(targetPath('live', target), { method: 'DELETE' })

// X Targets
export const getXTargets = () => request<XTarget[]>('/x-targets')

export const createXTarget = (data: XTargetCreate) =>
  request<XTarget>('/x-targets', { method: 'POST', body: JSON.stringify(data) })

export const updateXTarget = (target: TargetRevision, data: XTargetUpdate) =>
  request<XTarget>(targetPath('x', target), { method: 'PATCH', body: JSON.stringify(data) })

export const deleteXTarget = (target: TargetRevision) =>
  request<void>(targetPath('x', target), { method: 'DELETE' })

export const refreshXTargetProfile = (target: TargetRevision) =>
  request<XTarget>(targetPath('x', target, '/refresh-profile'), { method: 'POST' })

// 返回页面时等同一列表的写入结束，再读取服务端状态。各行写操作互不等待。
function rconCollection<Row, Create, Patch, List = Row[]>(path: string) {
  const writes = new Set<Promise<unknown>>()
  async function write<T>(url: string, options: RequestInit) {
    const pending = request<T>(url, options)
    writes.add(pending)
    try {
      return await pending
    } finally {
      writes.delete(pending)
    }
  }
  return {
    async list() {
      while (writes.size) await Promise.allSettled(writes)
      return request<List>(path)
    },
    create: (data: Create) => write<Row>(path, { method: 'POST', body: JSON.stringify(data) }),
    update: (id: number, data: Patch) =>
      write<Row>(`${path}/${id}`, { method: 'PATCH', body: JSON.stringify(data) }),
    remove: (id: number) => write<void>(`${path}/${id}`, { method: 'DELETE' }),
  }
}

const bindings = rconCollection<RustRconBinding, RustRconBindingCreate, RustRconBindingUpdate>('/rust-rcon/bindings')
export const getRustRconBindings = bindings.list
export const createRustRconBinding = bindings.create
export const updateRustRconBinding = bindings.update
export const deleteRustRconBinding = bindings.remove

export const getRustRconGroupPolicies = () =>
  request<RustRconGroupPolicyList>('/rust-rcon/policies/groups')

export const updateRustRconGroupPolicy = (groupId: string, enabled: boolean) =>
  request<RustRconGroupPolicyMutation>(
    `/rust-rcon/policies/groups/${encodeURIComponent(groupId)}`,
    { method: 'PUT', body: JSON.stringify({ enabled }) },
  )

export const resetRustRconGroupPolicy = (groupId: string) =>
  request<RustRconGroupPolicyMutation>(
    `/rust-rcon/policies/groups/${encodeURIComponent(groupId)}`,
    { method: 'DELETE' },
  )

export const getRustRconUserPolicies = () =>
  request<RustRconUserPolicyList>('/rust-rcon/policies/users')

export const updateRustRconUserPolicy = (
  userId: string,
  payload: { enabled: boolean; name?: string | null },
) =>
  request<RustRconUserPolicyMutation>(
    `/rust-rcon/policies/users/${encodeURIComponent(userId)}`,
    { method: 'PUT', body: JSON.stringify(payload) },
  )

export const resetRustRconUserPolicy = (userId: string) =>
  request<RustRconUserPolicyMutation>(
    `/rust-rcon/policies/users/${encodeURIComponent(userId)}`,
    { method: 'DELETE' },
  )

// Rust player points / Steam bindings
export const getRustPlayerOverview = () =>
  request<{ items: RustPlayerOverviewItem[] }>('/rust-players/overview')

export const updateRustPlayerPoints = (data: RustPlayerPointsUpdate) =>
  request<RustPlayerPointsUpdate>('/rust-players/points', {
    method: 'PATCH',
    body: JSON.stringify(data),
  })

export const deleteRustSteamBinding = (userId: string) =>
  request<void>(`/rust-players/steam-bindings/${encodeURIComponent(userId)}`, {
    method: 'DELETE',
  })

export const getRustCheckInConfig = () =>
  request<RustCheckInConfig>('/rust-players/checkin-config')

export const updateRustCheckInConfig = (data: RustCheckInConfig) =>
  request<RustCheckInConfig>('/rust-players/checkin-config', {
    method: 'PATCH',
    body: JSON.stringify(data),
  })

// Rust shop items
export const getRustShopItems = () =>
  request<RustShopItemListResponse>('/rust-shop/items')

export const createRustShopItem = (data: RustShopItemCreate) =>
  request<RustShopItem>('/rust-shop/items', {
    method: 'POST',
    body: JSON.stringify(data),
  })

export const updateRustShopItem = (id: number, data: RustShopItemUpdate) =>
  request<RustShopItem>(`/rust-shop/items/${id}`, {
    method: 'PATCH',
    body: JSON.stringify(data),
  })

export const deleteRustShopItem = (id: number) =>
  request<void>(`/rust-shop/items/${id}`, { method: 'DELETE' })

const customCommands = rconCollection<
  RustRconCustomCommand, RustRconCustomCommandCreate, RustRconCustomCommandUpdate, RustRconCustomCommandListResponse
>('/rust-rcon/custom-commands')
export const getRustRconCustomCommands = customCommands.list
export const createRustRconCustomCommand = customCommands.create
export const updateRustRconCustomCommand = customCommands.update
export const deleteRustRconCustomCommand = customCommands.remove

// Groups
export const getGroups = async (): Promise<Group[]> => {
  const data = await request<{ groups: Group[] }>('/groups')
  return data.groups ?? []
}

// 切页不会取消已经提交的写入。再进入时先等同一份名单写完，失败也要重新读取。
function messagePolicy<T, Patch>(path: string) {
  const writes = new Set<Promise<T>>()
  return {
    async read() {
      while (writes.size) await Promise.allSettled(writes)
      return request<T>(path)
    },
    async write(payload: Patch) {
      const pending = request<T>(path, { method: 'PUT', body: JSON.stringify(payload) })
      writes.add(pending)
      try {
        return await pending
      } finally {
        writes.delete(pending)
      }
    },
  }
}

const groupMessages = messagePolicy<
  GroupMessagePolicy,
  Pick<GroupMessagePolicy, 'restrict' | 'enabled_group_ids'>
>('/groups/message-policy')
export const getMessagePolicy = groupMessages.read
export const updateMessagePolicy = groupMessages.write

export const getGroupStatusPolicy = () => request<GroupStatusPolicy>('/groups/status-policy')

export const updateGroupStatusPolicy = (payload:
  | Pick<GroupStatusPolicy, 'restrict' | 'enabled_group_ids' | 'revision'>
  | { display: Partial<StatusCheckDisplayOptions> },
) =>
  request<GroupStatusPolicy>('/groups/status-policy', {
    method: 'display' in payload ? 'PATCH' : 'PUT',
    body: JSON.stringify('display' in payload ? payload.display : payload),
  })

export const getGroupSpecialTitlePolicy = () =>
  request<GroupSpecialTitlePolicy>('/groups/special-title-policy')

export const updateGroupSpecialTitlePolicy = (payload:
  | Pick<GroupSpecialTitlePolicy, 'restrict' | 'enabled_group_ids'>
  | Pick<GroupSpecialTitlePolicy, 'daily_limit'>,
) =>
  request<GroupSpecialTitlePolicy>('/groups/special-title-policy', {
    method: 'daily_limit' in payload ? 'PATCH' : 'PUT',
    body: JSON.stringify(payload),
  })

const privateMessages = messagePolicy<
  PrivateMessagePolicy,
  Pick<PrivateMessagePolicy, 'restrict' | 'enabled_user_ids'>
>('/private/message-policy')
export const getPrivateMessagePolicy = privateMessages.read
export const updatePrivateMessagePolicy = privateMessages.write

export const getFriends = () =>
  request<{ friends: Friend[] }>('/private/friends').then((data) => data.friends ?? [])

export const getPrivateStatusPolicy = () => request<PrivateStatusPolicy>('/private/status-policy')

export const updatePrivateStatusPolicy = (payload:
  | Pick<PrivateStatusPolicy, 'restrict' | 'enabled_user_ids' | 'revision'>
  | { display: Partial<StatusCheckDisplayOptions> },
) =>
  request<PrivateStatusPolicy>('/private/status-policy', {
    method: 'display' in payload ? 'PATCH' : 'PUT',
    body: JSON.stringify('display' in payload ? payload.display : payload),
  })

export const getLinkParserGroupPolicies = () =>
  request<LinkParserGroupPolicyList>('/link-parser/policies/groups')

export const updateLinkParserGroupPolicy = (
  groupId: string,
  payload: {
    video_enabled: boolean
    live_enabled: boolean
    dynamic_enabled: boolean
    send_video_enabled: boolean
  },
) =>
  request<LinkParserGroupPolicyMutation>(`/link-parser/policies/groups/${encodeURIComponent(groupId)}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  })

export const resetLinkParserGroupPolicy = (groupId: string) =>
  request<LinkParserGroupPolicyMutation>(
    `/link-parser/policies/groups/${encodeURIComponent(groupId)}`,
    { method: 'DELETE' },
  )

export const getLinkParserUserPolicies = () =>
  request<LinkParserUserPolicyList>('/link-parser/policies/users')

export const createLinkParserUserPolicy = (payload: LinkParserUserPolicyInput) =>
  request<LinkParserUserPolicyMutation>('/link-parser/policies/users', {
    method: 'POST',
    body: JSON.stringify(payload),
  })

export const updateLinkParserUserPolicy = (
  userId: string,
  payload: Omit<LinkParserUserPolicyInput, 'user_id'>,
) =>
  request<LinkParserUserPolicyMutation>(
    `/link-parser/policies/users/${encodeURIComponent(userId)}`,
    {
      method: 'PUT',
      body: JSON.stringify(payload),
    },
  )

export const resetLinkParserUserPolicy = (userId: string) =>
  request<LinkParserUserPolicyMutation>(
    `/link-parser/policies/users/${encodeURIComponent(userId)}`,
    { method: 'DELETE' },
  )

export const getDouyinLinkParserGroupPolicies = () =>
  request<DouyinLinkParserGroupPolicyList>('/douyin-link-parser/policies/groups')

export const updateDouyinLinkParserGroupPolicy = (
  groupId: string,
  payload: { enabled: boolean },
) =>
  request<DouyinLinkParserGroupPolicyMutation>(
    `/douyin-link-parser/policies/groups/${encodeURIComponent(groupId)}`,
    {
      method: 'PUT',
      body: JSON.stringify(payload),
    },
  )

export const resetDouyinLinkParserGroupPolicy = (groupId: string) =>
  request<DouyinLinkParserGroupPolicyMutation>(
    `/douyin-link-parser/policies/groups/${encodeURIComponent(groupId)}`,
    { method: 'DELETE' },
  )

export const getDouyinLinkParserUserPolicies = () =>
  request<DouyinLinkParserUserPolicyList>('/douyin-link-parser/policies/users')

export const updateDouyinLinkParserUserPolicy = (
  userId: string,
  payload: { enabled: boolean; name?: string | null },
) =>
  request<DouyinLinkParserUserPolicyMutation>(
    `/douyin-link-parser/policies/users/${encodeURIComponent(userId)}`,
    {
      method: 'PUT',
      body: JSON.stringify(payload),
    },
  )

export const resetDouyinLinkParserUserPolicy = (userId: string) =>
  request<DouyinLinkParserUserPolicyMutation>(
    `/douyin-link-parser/policies/users/${encodeURIComponent(userId)}`,
    { method: 'DELETE' },
  )

export const getXLinkParserGroupPolicies = () =>
  request<XLinkParserGroupPolicyList>('/x-link-parser/policies/groups')

export const updateXLinkParserGroupPolicy = (
  groupId: string,
  payload: { enabled: boolean },
) =>
  request<XLinkParserGroupPolicyMutation>(
    `/x-link-parser/policies/groups/${encodeURIComponent(groupId)}`,
    {
      method: 'PUT',
      body: JSON.stringify(payload),
    },
  )

export const resetXLinkParserGroupPolicy = (groupId: string) =>
  request<XLinkParserGroupPolicyMutation>(
    `/x-link-parser/policies/groups/${encodeURIComponent(groupId)}`,
    { method: 'DELETE' },
  )

export const getXLinkParserUserPolicies = () =>
  request<XLinkParserUserPolicyList>('/x-link-parser/policies/users')

export const updateXLinkParserUserPolicy = (
  userId: string,
  payload: { enabled: boolean; name?: string | null },
) =>
  request<XLinkParserUserPolicyMutation>(
    `/x-link-parser/policies/users/${encodeURIComponent(userId)}`,
    {
      method: 'PUT',
      body: JSON.stringify(payload),
    },
  )

export const resetXLinkParserUserPolicy = (userId: string) =>
  request<XLinkParserUserPolicyMutation>(
    `/x-link-parser/policies/users/${encodeURIComponent(userId)}`,
    { method: 'DELETE' },
  )

export const saveDouyinCookie = (cookie: string) =>
  request<DouyinCookieStatus>('/douyin-link-parser/cookie', {
    method: 'PUT',
    body: JSON.stringify({ cookie }),
  })

export const clearDouyinCookie = () =>
  request<{ success: boolean; message: string }>('/douyin-link-parser/cookie', {
    method: 'DELETE',
  })

// 获取二维码会创建独立的浏览器会话，不能合并请求或复用 HTTP 缓存。
export const getDouyinQrcode = (signal: AbortSignal) =>
  request<DouyinQrcodeStart>('/douyin/login/qrcode', { signal, cache: 'no-store' })

export const refreshDouyinQrcode = (sessionId: string) =>
  request<DouyinQrcodeStart>('/douyin/login/qrcode/refresh', {
    method: 'POST',
    body: JSON.stringify({ session_id: sessionId }),
  })

export async function pollDouyinQrcodeLogin(
  sessionId: string,
  signal?: AbortSignal,
): Promise<DouyinQrcodeLoginResult> {
  return request<DouyinQrcodeLoginResult>('/douyin/login/qrcode/poll', {
    method: 'POST',
    body: JSON.stringify({ session_id: sessionId }),
    signal,
  })
}

export const cancelDouyinQrcodeLogin = (sessionId: string) =>
  request<{ success: boolean; message: string }>('/douyin/login/qrcode/cancel', {
    method: 'POST',
    body: JSON.stringify({ session_id: sessionId }),
  })

export const logoutDouyin = () =>
  request<DouyinLogoutResult>('/douyin/logout', { method: 'POST' })

// X account
export const getXBearerStatus = () => request<XBearerStatus>('/x/bearer')

export const saveXBearer = (bearer: string) =>
  request<XBearerStatus>('/x/bearer', {
    method: 'PUT',
    body: JSON.stringify({ bearer }),
  })

export const clearXBearer = () =>
  request<XBearerStatus>('/x/bearer', { method: 'DELETE' })

export const testXBearer = (username = 'X') =>
  request<XBearerTestResult>('/x/bearer/test', {
    method: 'POST',
    body: JSON.stringify({ username }),
  })

// 系统 → 网络代理（每个代理单独保存）
export const createProxy = (data: ProxyInput) =>
  request<ProxiesResult>('/proxies', { method: 'POST', body: JSON.stringify(data) })

export const updateProxy = (id: string, data: Partial<ProxyInput>) =>
  request<ProxiesResult>(`/proxies/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify(data),
  })

export const deleteProxy = (id: string) =>
  request<ProxiesResult>(`/proxies/${encodeURIComponent(id)}`, { method: 'DELETE' })

export const testProxy = (data: ProxyTestRequest) =>
  request<ProxyTestResult>('/proxies/test', { method: 'POST', body: JSON.stringify(data) })

// AI image detection vision providers（每个供应商单独保存）
export const createVisionProvider = (data: AiImageVisionProviderInput) =>
  request<VisionProvidersResult>('/ai-image/vision/providers', {
    method: 'POST',
    body: JSON.stringify(data),
  })

export const updateVisionProvider = (id: string, data: Partial<AiImageVisionProviderInput>) =>
  request<VisionProvidersResult>(`/ai-image/vision/providers/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: JSON.stringify(data),
  })

export const deleteVisionProvider = (id: string) =>
  request<VisionProvidersResult>(`/ai-image/vision/providers/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  })

export const listVisionModels = (data: VisionProbeRequest) =>
  request<VisionModelsResult>('/ai-image/vision/models', {
    method: 'POST',
    body: JSON.stringify(data),
  })

export const testVisionProvider = (data: VisionProbeRequest) =>
  request<VisionTestResult>('/ai-image/vision/test', {
    method: 'POST',
    body: JSON.stringify(data),
  })

export const getVisionBalance = (data: VisionProbeRequest) =>
  request<VisionBalanceResult>('/ai-image/vision/balance', {
    method: 'POST',
    body: JSON.stringify(data),
  })

// AI 图片检测缓存
export const getAiImageCache = (page: number, pageSize: number) =>
  request<AiImageCachePage>(`/ai-image/cache${buildQuery({ page, page_size: pageSize })}`)

/** 预览图需要会话头，不能直接用作 <img src>，取回 Blob 后再显示。 */
export const getAiImageCachePreview = async (id: number, signal?: AbortSignal) =>
  (await requestResponse(`/ai-image/cache/${id}/preview`, { signal })).blob()

export const updateAiImageCacheEntry = (id: number, result: string) =>
  request<AiImageCacheEntry>(`/ai-image/cache/${id}`, {
    method: 'PATCH',
    body: JSON.stringify({ result }),
  })

export const deleteAiImageCacheEntry = (id: number) =>
  request<void>(`/ai-image/cache/${id}`, { method: 'DELETE' })

export const clearAiImageCache = () =>
  request<{ deleted: number }>('/ai-image/cache', { method: 'DELETE' })

// Monitors
export const getMonitorStatus = () => request<MonitorStatus>('/monitors/status')

export const getDynamicMonitorStatus = (signal?: AbortSignal) =>
  request<DynamicMonitorStatus>('/monitors/dynamic', { signal })

export const getLiveMonitorStatus = (signal?: AbortSignal) => request<LiveMonitorStatus>('/monitors/live', { signal })

export const getXMonitorStatus = (signal?: AbortSignal) => request<XMonitorStatus>('/monitors/x', { signal })

export const getSystemMonitorStatus = () =>
  request<SystemMonitorStatus>('/monitors/system')

export const getConnectionsStatus = () =>
  request<ConnectionsStatus>('/connections/status')

export const getBotConnectionsStatus = (signal: AbortSignal) =>
  request<BotConnectionsStatus>('/connections/bots', { signal })

export const getAbout = () => request<AboutInfo>('/about')

export const triggerDynamicCheck = () =>
  request<MonitorActionResult>('/monitors/dynamic/check', { method: 'POST' })

export const triggerLiveCheck = () =>
  request<MonitorActionResult>('/monitors/live/check', { method: 'POST' })

export const triggerXCheck = () =>
  request<MonitorActionResult>('/monitors/x/check', { method: 'POST' })

// Unified Push Management
export const getPushSummary = (signal?: AbortSignal) =>
  pushRequest<PushSummary>('/push/summary', { signal }, '读取积压数量超时，请稍后重试')

export const getPushQueue = (params: {
  status?: string
  category?: PushCategory
  platform?: string
  event_type?: string
  source_key?: string
  q?: string
  start_time?: string
  end_time?: string
  page?: number
  page_size?: number
} = {}, signal?: AbortSignal) =>
  pushRequest<PushQueueListResponse>(
    `/push/queue${buildQuery(params as Record<string, string | number | undefined>)}`,
    { signal }, '读取待发送列表超时，请稍后重试',
  )

export const getPushQueueItem = (itemId: number, signal?: AbortSignal) =>
  pushRequest<PushQueueDetailResponse>(`/push/queue/${itemId}`, { signal }, '读取待发送消息超时，请重试')

type PushSelection = Pick<PushQueueItem, 'id' | 'version'>

export const releasePushItems = (
  selection: PushSelection[],
  commandId: string,
  allowUncertain: boolean,
  expectedIntervalSeconds: number,
) =>
  pushRequest<PushReleaseResponse>('/push/queue/release', {
    method: 'POST',
    body: JSON.stringify({
      items: selection.map(({ id, version }) => ({ id, version })),
      command_id: commandId,
      expected_interval_seconds: expectedIntervalSeconds,
      at_all: false,
      allow_uncertain: allowUncertain,
    }),
  }, '放行请求超时，结果未确认')

export const ignorePushItems = (selection: PushSelection[], reason = '', commandId?: string) =>
  pushRequest<PushIgnoreResponse>('/push/queue/ignore', {
    method: 'POST',
    body: JSON.stringify({ items: selection.map(({ id, version }) => ({ id, version })), reason, command_id: commandId }),
  }, '忽略请求超时，结果未确认')

// 限制每次请求（含响应体）的等待时间，翻页时重新计时。
async function pushRequest<T>(
  path: string,
  { signal: parent, ...options }: RequestInit = {},
  timeoutMessage = '读取批次超时，请稍后重试',
  timeoutMs = 8000,
): Promise<T> {
  const controller = new AbortController()
  const signal = parent ? AbortSignal.any([parent, controller.signal]) : controller.signal
  let timer: ReturnType<typeof setTimeout> | undefined
  const deadline = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      reject(new Error(timeoutMessage))
      controller.abort()
    }, timeoutMs)
  })
  try {
    return await Promise.race([request<T>(path, { ...options, signal }), deadline])
  } finally {
    clearTimeout(timer)
  }
}

export const getPushBatches = (params: { status?: string; limit?: number; before_id?: number } = {}, signal?: AbortSignal) =>
  pushRequest<PushBatchListResponse>(
    `/push/batches${buildQuery(params as Record<string, string | number | undefined>)}`,
    { signal },
  )

export async function getRunningPushBatchPage(beforeId?: number, signal?: AbortSignal) {
  const page = await getPushBatches({ status: 'running', limit: 100, before_id: beforeId }, signal)
  const next = page.next_before_id
  if (next != null && (!Number.isSafeInteger(next) || next < 1 || (beforeId != null && next >= beforeId))) {
    throw new Error('批次分页位置无效，请刷新后重试')
  }
  return page
}

export const getPushBatch = (batchId: number, signal?: AbortSignal) =>
  pushRequest<PushBatch>(`/push/batches/${batchId}`, { signal })

export const abortPushBatch = (batchId: number) =>
  pushRequest<PushBatchAbortResponse>(`/push/batches/${batchId}/abort`, { method: 'POST' }, '中止请求超时，结果未确认，请核实后重试')

export const getPushRecords = (params: {
  trigger_mode?: string
  outcome?: string
  category?: PushCategory
  platform?: string
  event_type?: string
  source_key?: string
  q?: string
  start_time?: string
  end_time?: string
  page?: number
  page_size?: number
} = {}, signal?: AbortSignal) =>
  pushRequest<PushRecordListResponse>(
    `/push/records${buildQuery(params as Record<string, string | number | undefined>)}`,
    { signal }, '读取发送记录超时，请稍后重试',
  )

export const getPushSettings = (signal?: AbortSignal) =>
  pushRequest<PushSettings>('/push/settings', { signal }, '读取推送设置超时，请稍后重试')

export const updatePushSettings = (data: PushSettingsUpdate) =>
  pushRequest<PushSettings>('/push/settings', {
    method: 'PATCH',
    body: JSON.stringify(data),
  }, '保存推送设置超时，结果未确认，请核实后重试', 15000)

export const cancelPushSettingsCommand = (command: PushSettingsCommand) =>
  pushRequest<PushSettingsCancellation>('/push/settings/commands/cancel', {
    method: 'POST',
    body: JSON.stringify(command),
  }, '撤销请求超时，结果未确认，请重试撤销', 15000)

export const getRecentLogs = (
  params: { limit?: number; min_level?: string } = {},
  signal?: AbortSignal,
) =>
  request<RecentLogsResponse>(
    `/logs/recent${buildQuery(params as Record<string, string | number | undefined>)}`,
    { signal },
  )

export async function streamLogs(
  minLevel: string,
  options: {
    signal: AbortSignal
    onOpen: () => void
    onLog: (entry: RuntimeLogEntry) => void
  },
): Promise<void> {
  const params = new URLSearchParams({ min_level: minLevel })
  const response = await requestResponse(`/logs/stream?${params}`, {
    headers: { Accept: 'text/event-stream' },
    signal: options.signal,
  })
  if (options.signal.aborted) {
    await response.body?.cancel()
    return
  }
  if (!response.body || response.headers.get('Content-Type')?.split(';')[0].trim() !== 'text/event-stream') {
    await response.body?.cancel()
    throw new ApiClientError('日志服务返回了无效的事件流', response.status)
  }
  options.onOpen()
  await readLogStream(response.body, options.onLog)
}
