// Auth & Setup
export interface SetupStatus {
  initialized: boolean
}

export interface SetupRequest {
  username: string
  password: string
}

export interface LoginRequest {
  username: string
  password: string
}

export interface ChangePasswordRequest {
  current_password: string
  new_password: string
}

export interface User {
  id: number
  username: string
  is_admin: boolean
}

// Settings
export interface CookieStatus {
  configured: boolean
  unreadable?: boolean
  preview: string | null
}

export interface CommandAliasEntry {
  enabled: boolean
  triggers: string[]
}

export type ProxyScheme = 'http' | 'https' | 'socks5'

/** 系统 → 网络代理中的一条代理；密码只写不读 */
export interface ProxyEntry {
  id: string
  name: string
  scheme: ProxyScheme
  host: string
  port: number
  username: string
  password_configured: boolean
  password_unreadable?: boolean
}

export interface ProxyInput {
  name: string
  scheme: ProxyScheme
  host: string
  port: number
  username: string
  /** undefined=保留；""=清除；修改主机时须重新填写 */
  password?: string
}

/** 单个代理保存或删除后的完整列表；id 为本次新增或修改的代理 */
export interface ProxiesResult {
  id: string | null
  proxies: ProxyEntry[]
  x_monitor_session_pending?: boolean
}

/** 测试连接使用未保存的表单值；password 省略时沿用已保存密码 */
export interface ProxyTestRequest {
  id?: string
  scheme: ProxyScheme
  host: string
  port: number
  username: string
  password?: string
}

export interface ProxyTestResult {
  success: boolean
  message: string
  targets: { name: string; url: string; reachable: boolean; message: string; status_code: number | null; latency_ms: number | null }[]
}

export interface OfficialQQSettings {
  app_id: string
  secret: CookieStatus
  /** @deprecated 官方 QQ 已统一 API，固定为 false */
  is_sandbox: boolean
  use_websocket: boolean
}

export type VisionApiType = 'openai' | 'anthropic'

export interface AiImageVisionProvider {
  id: string
  name: string
  api_type: VisionApiType
  /** 空字符串表示使用官方地址 */
  base_url: string
  model: string
  enabled: boolean
  /** 选用的代理 id，空字符串表示直接连接 */
  proxy_id: string
  api_key_configured: boolean
  api_key_unreadable?: boolean
}

export interface AiImageVisionProviderInput {
  name: string
  api_type: VisionApiType
  base_url: string
  model: string
  enabled: boolean
  /** 选用的代理 id，空字符串表示直接连接 */
  proxy_id: string
  /** undefined=保留；""=清除；修改类型或地址时须重新填写 */
  api_key?: string
}

/** 单个供应商保存或删除后的完整列表；id 为本次新增或修改的供应商 */
export interface VisionProvidersResult {
  id: string | null
  providers: AiImageVisionProvider[]
}

/** 获取模型 / 测试 / 余额使用的未保存表单值；api_key 省略时沿用已保存密钥 */
export interface VisionProbeRequest {
  id?: string
  api_type: VisionApiType
  base_url: string
  model: string
  /** 选用的代理 id，空字符串表示直接连接 */
  proxy_id: string
  api_key?: string
}

export interface VisionModelInfo {
  id: string
  name: string
  /** 接口声明了图片输入能力时为 true/false，否则为 null */
  vision: boolean | null
}

export interface VisionModelsResult {
  success: boolean
  message: string
  models: VisionModelInfo[]
}

export interface VisionTestResult {
  success: boolean
  message: string
  latency_ms: number | null
  verdict: 'ai' | 'not_ai' | 'uncertain' | null
  confidence: number | null
  reason: string
  input_tokens: number | null
  output_tokens: number | null
}

export interface VisionBalanceResult {
  success: boolean
  message: string
  provider: string
  /** 供应商是否表示当前仍可调用；null 表示未说明 */
  available: boolean | null
  balances: { currency: string; total: string; items: { label: string; amount: string }[] }[]
}

/** AI 图片检测缓存中的一条记录；预览图另行读取 */
export interface AiImageCacheEntry {
  id: number
  sha256: string
  media_type: string
  size_bytes: number
  has_preview: boolean
  result: string
  edited: boolean
  /** 未修改且检测配置已变化：下次询问会重新检测 */
  stale: boolean
  hit_count: number
  created_at: string
  used_at: string
  edited_at: string | null
}

export interface AiImageCachePage {
  items: AiImageCacheEntry[]
  total: number
  unedited_total?: number
  page: number
  page_size: number
}

export type LogLevel = 'TRACE' | 'DEBUG' | 'INFO' | 'SUCCESS' | 'WARNING' | 'ERROR' | 'CRITICAL'

export interface Settings {
  log_level: LogLevel
  log_file_level: LogLevel
  dynamic_monitor_interval: number
  dynamic_monitor_use_stagger: boolean
  dynamic_image_mode?: 'screenshot' | 'card'
  dynamic_card_color_source?: 'image' | 'avatar'
  dynamic_enable_screenshot: boolean
  dynamic_template_push: string
  dynamic_template_pinned: string
  dynamic_template_query_latest: string
  dynamic_template_query_pinned: string
  dynamic_template_extract: string
  dynamic_template_extract_empty: string
  dynamic_template_extract_failed: string
  dynamic_template_extract_image_label: string
  live_monitor_interval: number
  live_monitor_include_info: boolean
  live_monitor_use_websocket: boolean
  live_template_start: string
  live_template_end: string
  link_template_video: string
  link_template_live: string
  link_template_douyin: string
  link_template_x: string
  x_monitor_interval: number
  x_monitor_use_stagger: boolean
  x_template_push: string
  bilibili_cookie: CookieStatus
  douyin_cookie: CookieStatus
  x_api_bearer: CookieStatus
  ai_image_openai_api_key?: CookieStatus
  ai_image_local_c2pa_enabled?: boolean
  ai_image_openai_c2pa_enabled?: boolean
  ai_image_openai_synthid_enabled?: boolean
  ai_image_cache_enabled?: boolean
  /** 检测缓存最多保留的未修改记录，1–10000 */
  ai_image_cache_max_entries?: number
  /** 视觉模型总开关；关闭时不调用任何模型，各模型的 enabled 保留 */
  ai_image_vision_enabled?: boolean
  ai_image_vision_providers?: AiImageVisionProvider[]
  /** 系统 → 网络代理；各功能按 id 选用，空字符串表示直接连接 */
  proxies: ProxyEntry[]
  x_proxy_id: string
  x_monitor_session_pending?: boolean
  ai_image_openai_proxy_id: string
  official_qq: OfficialQQSettings
  status_check_allowed_qq: string[]
  nonebot_superusers: string[]
  nonebot_superusers_revision: number
  status_check_allowed_qq_revision: number
  command_aliases: Record<string, CommandAliasEntry>
  /** 习惯性前缀（如 !、。），与 COMMAND_START 无关，可编辑，保存后立即生效 */
  command_extra_prefixes: string[]
  /** 只读：当前生效的完整前缀集合 = COMMAND_START ∪ command_extra_prefixes */
  command_prefixes: string[]
  /** B 站发视频共享目录；空则使用平台默认 */
  link_parser_shared_media_dir: string
  /** 只读：当前平台默认目录 */
  link_parser_shared_media_dir_default: string
  /** 只读：解析后的实际目录 */
  link_parser_shared_media_dir_resolved: string
}

export type SettingsUpdate = Partial<
  Omit<
    Settings,
    | 'bilibili_cookie'
    | 'douyin_cookie'
    | 'x_api_bearer'
    | 'x_monitor_session_pending'
    | 'ai_image_openai_api_key'
    | 'ai_image_vision_providers'
    | 'proxies'
    | 'official_qq'
    | 'command_aliases'
    | 'command_prefixes'
    | 'link_parser_shared_media_dir_default'
    | 'link_parser_shared_media_dir_resolved'
  >
> & {
  command_aliases?: Record<string, Partial<CommandAliasEntry>>
  x_api_bearer?: string
  ai_image_openai_api_key?: string
  official_qq_app_id?: string
  official_qq_app_secret?: string
  /** @deprecated 兼容旧客户端，仅接受 false */
  official_qq_is_sandbox?: boolean
  official_qq_use_websocket?: boolean
}

export interface CookieTestResult {
  success: boolean
  message: string
  status?: BilibiliConnectionStatusKind | ''
  username?: string | null
  uid?: string | null
}

export interface BilibiliQrcodeStart {
  url: string
  qrcode: Record<string, unknown>
}

export interface BilibiliQrcodeLoginResult {
  success: boolean
  username: string | null
  uid: string | null
  message: string
}

export interface BilibiliLogoutResult {
  success: boolean
  message: string
}

// Targets / Mappings
export interface DynamicTarget {
  id: number
  uid: string
  name: string | null
  enabled: boolean
  at_all: boolean
  group_ids: string[]
  user_ids: string[]
  created_at: string
  updated_at: string
}

export interface LiveTarget {
  id: number
  room_id: string
  name: string | null
  enabled: boolean
  at_all: boolean
  group_ids: string[]
  user_ids: string[]
  created_at: string
  updated_at: string
}

export interface XTarget {
  id: number
  username: string
  name: string | null
  /** X 平台数字 ID（DB 缓存，轮询优先使用） */
  x_user_id: string | null
  enabled: boolean
  at_all: boolean
  group_ids: string[]
  user_ids: string[]
  created_at: string
  updated_at: string
}

export interface DynamicTargetCreate {
  uid: string
  name?: string
  enabled?: boolean
  at_all?: boolean
  group_ids: string[]
  user_ids?: string[]
}

export interface LiveTargetCreate {
  room_id: string
  name?: string
  enabled?: boolean
  at_all?: boolean
  group_ids: string[]
  user_ids?: string[]
}

export interface XTargetCreate {
  username: string
  name?: string
  enabled?: boolean
  at_all?: boolean
  group_ids: string[]
  user_ids?: string[]
}

export type DynamicTargetUpdate = Partial<
  Omit<DynamicTarget, 'id' | 'created_at' | 'updated_at'>
>
export type LiveTargetUpdate = Partial<Omit<LiveTarget, 'id' | 'created_at' | 'updated_at'>>
export type XTargetUpdate = Partial<
  Omit<XTarget, 'id' | 'created_at' | 'updated_at' | 'x_user_id'>
>

// Groups
export type OneBotListStatus = 'ok' | 'offline' | 'incomplete'

export interface Group {
  group_id: string
  group_name: string | null
  member_count?: number | null
  source?: 'onebot' | 'official'
}

export interface GroupMessagePolicy {
  restrict: boolean
  enabled_group_ids: string[]
  groups: Group[]
  group_list_available: boolean
  onebot_list_status?: OneBotListStatus | null
}

export interface Friend {
  user_id: string
  nickname: string | null
  source?: 'onebot' | 'official'
}

export interface PrivateMessagePolicy {
  restrict: boolean
  enabled_user_ids: string[]
  users: Friend[]
  friend_list_available: boolean
  onebot_list_status?: OneBotListStatus | null
}

export interface StatusCheckDisplayOptions {
  show_detailed: boolean
  show_uptime: boolean
  show_memory: boolean
}

export interface GroupStatusPolicy {
  revision: number
  restrict: boolean
  enabled_group_ids: string[]
  groups: Group[]
  display: StatusCheckDisplayOptions
  group_list_available: boolean
  onebot_list_status?: OneBotListStatus | null
}

export interface GroupSpecialTitlePolicy {
  restrict: boolean
  enabled_group_ids: string[]
  groups: Group[]
  daily_limit: number
  group_list_available: boolean
}

export interface PrivateStatusPolicy {
  revision: number
  restrict: boolean
  enabled_user_ids: string[]
  users: Friend[]
  display: StatusCheckDisplayOptions
  friend_list_available: boolean
  onebot_list_status?: OneBotListStatus | null
}

export interface LinkParserGroupPolicyItem {
  group_id: string
  group_name: string | null
  member_count: number | null
  source?: 'onebot' | 'official'
  editable?: boolean
  customized: boolean
  video_enabled: boolean
  live_enabled: boolean
  dynamic_enabled: boolean
  send_video_enabled: boolean
}

export interface LinkParserGroupPolicyList {
  groups: LinkParserGroupPolicyItem[]
  group_list_available: boolean
  onebot_list_status?: OneBotListStatus
}

export interface LinkParserGroupPolicyMutation {
  item: LinkParserGroupPolicyItem
}

export interface LinkParserUserPolicyItem {
  user_id: string
  nickname: string | null
  name: string | null
  source?: 'onebot' | 'official'
  editable?: boolean
  customized: boolean
  video_enabled: boolean
  live_enabled: boolean
  dynamic_enabled: boolean
  send_video_enabled: boolean
}

export interface LinkParserUserPolicyList {
  users: LinkParserUserPolicyItem[]
  friend_list_available: boolean
  onebot_list_status?: OneBotListStatus
}

export interface LinkParserUserPolicyMutation {
  item: LinkParserUserPolicyItem
}

export interface DouyinLinkParserGroupPolicyItem {
  group_id: string
  group_name?: string | null
  member_count?: number | null
  customized: boolean
  enabled: boolean
  source?: 'onebot' | 'official'
  editable?: boolean
}

export interface DouyinLinkParserGroupPolicyList {
  groups: DouyinLinkParserGroupPolicyItem[]
  group_list_available: boolean
  onebot_list_status?: OneBotListStatus | null
}

export interface DouyinLinkParserGroupPolicyMutation {
  item: DouyinLinkParserGroupPolicyItem
}

export interface DouyinLinkParserUserPolicyItem {
  user_id: string
  nickname?: string | null
  name?: string | null
  customized: boolean
  enabled: boolean
  source?: 'onebot' | 'official'
  editable?: boolean
}

export interface DouyinLinkParserUserPolicyList {
  users: DouyinLinkParserUserPolicyItem[]
  friend_list_available: boolean
  onebot_list_status?: OneBotListStatus | null
}

export interface DouyinLinkParserUserPolicyMutation {
  item: DouyinLinkParserUserPolicyItem
}

export interface XLinkParserGroupPolicyItem {
  group_id: string
  group_name?: string | null
  member_count?: number | null
  customized: boolean
  enabled: boolean
  source?: 'onebot' | 'official'
  editable?: boolean
}

export interface XLinkParserGroupPolicyList {
  groups: XLinkParserGroupPolicyItem[]
  group_list_available: boolean
  onebot_list_status?: OneBotListStatus | null
}

export interface XLinkParserGroupPolicyMutation {
  item: XLinkParserGroupPolicyItem
}

export interface XLinkParserUserPolicyItem {
  user_id: string
  nickname?: string | null
  name?: string | null
  customized: boolean
  enabled: boolean
  source?: 'onebot' | 'official'
  editable?: boolean
}

export interface XLinkParserUserPolicyList {
  users: XLinkParserUserPolicyItem[]
  friend_list_available: boolean
  onebot_list_status?: OneBotListStatus | null
}

export interface XLinkParserUserPolicyMutation {
  item: XLinkParserUserPolicyItem
}

export interface DouyinCookieStatus {
  configured: boolean
  unreadable?: boolean
  preview?: string | null
  message?: string
}

export interface DouyinQrcodeStart {
  session_id: string
  image_base64: string
}

export interface DouyinQrcodeLoginResult {
  success: boolean
  message: string
  configured: boolean
  preview?: string | null
}

export interface DouyinLogoutResult {
  success: boolean
  message: string
}

export interface XBearerStatus {
  configured: boolean
  unreadable?: boolean
  preview?: string | null
  message?: string
}

export interface XBearerTestResult {
  success: boolean
  message: string
  username?: string | null
  name?: string | null
  user_id?: string | null
}

export interface LinkParserUserPolicyInput {
  user_id: string
  name?: string
  video_enabled: boolean
  live_enabled: boolean
  dynamic_enabled: boolean
  send_video_enabled: boolean
}

// Monitors
export interface MonitorStatus {
  running: boolean
  uptime_seconds: number
  last_check_at: string | null
}

export interface MonitorPollSchedule {
  strategy: string
  target_count: number
  configured_interval_seconds: number
  min_tick_interval_seconds?: number | null
  poll_interval_seconds?: number | null
  batch_concurrency?: number | null
  use_websocket?: boolean | null
  tick_interval_seconds: number
  per_target_cycle_seconds: number
  requests_per_second_avg: number
  requests_per_second_peak: number
  meets_configured_interval: boolean
  warning?: string | null
}

export interface DynamicMonitorStatus {
  enabled: boolean
  interval_seconds: number
  target_count: number
  poll_schedule: MonitorPollSchedule
  last_check_at: string | null
  last_fetch_at: string | null
  last_error: string | null
  checks_total: number
  new_dynamics_total: number
}

export interface LiveMonitorStatus {
  enabled: boolean
  interval_seconds: number
  use_websocket: boolean
  target_count: number
  poll_schedule: MonitorPollSchedule
  last_check_at: string | null
  last_error: string | null
  live_rooms: number
  checks_total: number
}

export interface XMonitorStatus {
  enabled: boolean
  interval_seconds: number
  target_count: number
  poll_schedule: MonitorPollSchedule
  last_check_at: string | null
  last_error: string | null
  checks_total: number
  new_tweets_total: number
}

export interface SystemMonitorStatus {
  process_cpu_percent: number
  process_memory_mb: number
  db_size_mb: number
  log_size_mb: number
  cpu_percent: number
  cpu_count: number
  memory_percent: number
  memory_used_mb: number
  memory_total_mb: number
  memory_limit_mb: number | null
  disk_percent: number
}

export type BilibiliConnectionStatusKind =
  | 'logged_in'
  | 'not_configured'
  | 'unreadable'
  | 'session_expired'
  | 'verify_failed'

export interface BilibiliConnectionStatus {
  status: BilibiliConnectionStatusKind
  configured: boolean
  logged_in: boolean
  username: string | null
  uid: string | null
}

export interface BilibiliAccount {
  uid: string
  username: string | null
}

export interface QqBotInfo {
  qq: string
  nickname: string | null
}

export interface QqConnectionStatus {
  connected: boolean
  bot_count: number
  bots: QqBotInfo[]
  message: string
}

export interface OfficialQqConnectionStatus {
  configured: boolean
  secret_unreadable?: boolean
  connected: boolean
  app_id: string
  /** @deprecated 官方 QQ 已统一 API，固定为 false */
  is_sandbox: boolean
  use_websocket: boolean
  message: string
}

export interface BotConnectionsStatus {
  qq: QqConnectionStatus
  official_qq: OfficialQqConnectionStatus
}

export interface ConnectionsStatus extends BotConnectionsStatus {
  bilibili: BilibiliConnectionStatus
}

export interface AboutInfo {
  app_name: string
  web_frontend: string
  backend_framework: string
  build_version: string
  git_branch: string | null
  git_tag: string | null
  git_commit: string | null
  build_time: string | null
  build_number: string | null
  python_version: string
  fastapi_version: string | null
  react_version: string | null
  tailwindcss_version: string | null
  update_available: boolean | null
  update_url: string | null
}

export interface MonitorActionResult {
  success: boolean
  message: string
  result?: {
    deferred_uids?: string[]
    deferred_usernames?: string[]
  } | null
}

export interface RuntimeLogEntry {
  session_id: string
  entry_id: number
  ts: string
  level: string
  logger: string
  message: string
}

export interface RecentLogsResponse {
  items: RuntimeLogEntry[]
  total_buffered: number
  log_session_id: string
}

export interface ApiError {
  detail: string
}

// Rust RCON
export interface RustRconPasswordStatus {
  configured: boolean
  unreadable?: boolean
  preview: string | null
}

export interface RustRconBinding {
  id: number
  alias: string
  host: string
  port: number
  password: RustRconPasswordStatus
  enabled: boolean
  name: string | null
  allowed_qq_ids: string[]
  created_at: string
  updated_at: string
}

export interface RustRconBindingCreate {
  alias: string
  host: string
  port: number
  password: string
  enabled?: boolean
  name?: string | null
  allowed_qq_ids: string[]
}

export interface RustRconBindingUpdate {
  alias?: string
  host?: string
  port?: number
  password?: string
  enabled?: boolean
  name?: string | null
  allowed_qq_ids?: string[]
}

export interface RustRconGroupPolicyItem {
  group_id: string
  group_name: string | null
  member_count: number | null
  customized: boolean
  enabled: boolean
}

export interface RustRconGroupPolicyList {
  groups: RustRconGroupPolicyItem[]
  group_list_available: boolean
}

export interface RustRconGroupPolicyMutation {
  item: RustRconGroupPolicyItem
}

export interface RustRconUserPolicyItem {
  user_id: string
  nickname: string | null
  name: string | null
  customized: boolean
  enabled: boolean
}

export interface RustRconUserPolicyList {
  users: RustRconUserPolicyItem[]
  friend_list_available: boolean
}

export interface RustRconUserPolicyMutation {
  item: RustRconUserPolicyItem
}

// Rust player points / Steam bindings
export interface RustPlayerOverviewItem {
  group_id: string | null
  user_id: string
  points: number
  steam_id: string | null
}

export interface RustPlayerOverviewResponse {
  items: RustPlayerOverviewItem[]
}

export interface RustPlayerPointsUpdate {
  group_id: string
  user_id: string
  points: number
}

export interface RustCheckInConfig {
  min_points: number
  max_points: number
  online_bonus_points: number
  steam_bind_bonus_points: number
  rcon_binding_id: number
}

export interface RustShopItem {
  id: number
  name: string
  item_id: string
  points_cost: number
  enabled: boolean
  sort_order: number
  created_at: string
  updated_at: string
}

export interface RustShopItemListResponse {
  items: RustShopItem[]
}

export interface RustShopItemCreate {
  name: string
  item_id: string
  points_cost: number
  enabled?: boolean
  sort_order?: number
}

export interface RustShopItemUpdate {
  name?: string
  item_id?: string
  points_cost?: number
  enabled?: boolean
  sort_order?: number
}

export interface RustRconCustomCommand {
  id: number
  name: string
  template: string
  binding_id: number
  enabled: boolean
  allowed_qq_ids: string[]
  created_at: string
  updated_at: string
}

export interface RustRconCustomCommandListResponse {
  items: RustRconCustomCommand[]
}

export interface RustRconCustomCommandCreate {
  name: string
  template: string
  binding_id: number
  allowed_qq_ids: string[]
  enabled?: boolean
}

export interface RustRconCustomCommandUpdate {
  name?: string
  template?: string
  binding_id?: number
  allowed_qq_ids?: string[]
  enabled?: boolean
}

// Unified Push Management
export interface PushChannelStatus {
  channel: string
  available: boolean
  unavailable_since: string | null
  recovered_at: string | null
  last_seen_available_at: string | null
}

export interface PushSummary {
  pending_count: number
  active_batches: number
  by_platform: Record<string, number>
  by_event_type: Record<string, number>
  channels: Record<string, PushChannelStatus>
}

export interface PushQueueTarget {
  channel_available?: boolean
  owner_batch_id?: number | null
  id: number
  channel: string
  target_type: string
  target_id: string
  status: string
  part_progress: number
  total_parts: number | null
  last_error: string | null
  sent_at: string | null
}

export interface PushTargetCounts {
  skipped?: number
  sending?: number
  uncertain?: number
  total: number
  pending: number
  sent: number
  failed: number
  rejected: number
  unsubscribed: number
}

export interface PushQueueItem {
  release_blocked_reason?: string | null
  handler_available?: boolean
  id: number
  platform: string
  source_plugin: string
  event_type: string
  source_key: string
  source_name: string
  event_id: string
  event_time: string | null
  event_time_reliable: boolean
  observed_at: string
  enqueue_reason: string
  status: string
  status_reason: string | null
  last_outcome: string | null
  last_attempt_at: string | null
  summary: string
  tweet_text?: string | null
  source_url: string
  media_status: string
  media_note: string | null
  at_all_configured: boolean
  current_batch_id: number | null
  version: number
  progress_version?: number
  created_at: string
  updated_at: string
  target_counts: PushTargetCounts
  targets: PushQueueTarget[]
}

export interface PushQueueListResponse {
  items: PushQueueItem[]
  total: number
  pending_total: number
  page: number
  page_size: number
}

export interface PushAttempt {
  batch_id: number
  channel: string
  target_type: string
  target_id: string
  part_key: string
  status: string
  updated_at: string
}

export interface PushQueueDetailResponse extends PushQueueItem {
  delivery_attempts?: PushAttempt[]
  records: PushDeliveryRecord[]
}

export interface PushItemActionResult {
  item_id: number
  status: 'accepted' | 'ignored' | 'conflict' | 'not_found' | 'expired'
  message: string
  current_status: string | null
}

export type PushExecutionPhase = 'queued' | 'running' | 'recovering' | 'stopping' | 'finished'

export interface PushBatch {
  execution_phase?: PushExecutionPhase
  id: number
  status: string
  created_by: string
  total_items: number
  completed_items: number
  failed_items: number
  aborted_items: number
  interval_seconds: number
  at_all: boolean
  abort_requested: boolean
  error: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  updated_at: string
}

export interface PushBatchListResponse {
  items: PushBatch[]
  next_before_id: number | null
}

export interface PushReleaseResponse {
  batch: PushBatch | null
  accepted_ids: number[]
  results: PushItemActionResult[]
  interval_seconds: number
  at_all: boolean
}

export interface PushIgnoreResponse {
  ignored_ids: number[]
  results: PushItemActionResult[]
}

export interface PushBatchAbortResponse {
  batch: PushBatch
  pending_count: number
}

export interface PushRecordTarget {
  channel: string
  target_type: string
  target_id: string
  status: string
  part_progress: number
  total_parts: number | null
  error: string | null
}

export interface PushDeliveryRecord {
  targets_incomplete?: boolean
  id: number
  queue_item_id: number | null
  batch_id: number | null
  trigger_mode: string
  action: string
  outcome: string
  platform: string
  source_plugin: string
  event_type: string
  source_key: string
  source_name: string
  event_id: string
  event_time: string | null
  summary: string
  source_url: string
  actor: string
  target_total: number
  target_succeeded: number
  target_failed: number
  target_rejected: number
  target_skipped: number
  targets: PushRecordTarget[]
  reason: string | null
  created_at: string
  queue_item_status: string | null
  queue_item_version?: number | null
  can_re_release: boolean
  re_release_blocked_reason?: string | null
}

export interface PushRecordListResponse {
  items: PushDeliveryRecord[]
  total: number
  page: number
  page_size: number
}

export interface PushSettingsValues {
  push_target_interval_seconds: number
  push_auto_rate_limit_enabled: boolean
  dynamic_online_push_timeout_minutes: number
}

export interface PushSettings extends PushSettingsValues {
  release_interval_seconds?: number
  auto_interval_seconds?: number
  online_timeout_minutes?: number
  push_version: number
  push_effective_version: number | null
  push_effective: PushSettingsValues
  push_synced: boolean
  push_applied?: boolean | null
  command_id?: string | null
  command_version?: number | null
  replayed?: boolean
}

export type PushSettingsUpdate = Partial<PushSettingsValues> & {
  command_id?: string
  expected_version?: number
  expected?: Partial<PushSettingsValues>
}

export type PushSettingsCommand = PushSettingsUpdate & { command_id: string }

export interface PushSettingsCancellation extends PushSettings {
  cancelled: boolean
}

export type PushCategory = 'all' | 'bilibili_dynamic' | 'bilibili_live' | 'x_tweet'
