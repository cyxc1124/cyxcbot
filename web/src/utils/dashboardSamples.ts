export interface DashboardSample {
  ts: number
  dynamicChecks: number | null
  liveChecks: number | null
  xChecks: number | null
  processCpuPercent: number | null
  processMemoryMb: number | null
  diskPercent: number | null
}

export type CheckSlotStatus = 'ok' | 'reset' | 'gap' | 'missing'

export interface CheckDeltaSlot {
  ts: number
  delta: number | null
  status: CheckSlotStatus
}

export interface SparklinePoint {
  slotIndex: number
  value: number
  ts: number
}

export interface SparklineSeries {
  /** 仅包含点数 >= 2 的连续线段，跨缺测或超长间隔时断开，绝不画连续折线 */
  segments: SparklinePoint[][]
  /** 孤立有效点（相邻均缺测或超长间隔） */
  isolatedPoints: SparklinePoint[]
  validCount: number
  totalSlots: number
  hasBreaks: boolean
  min: number | null
  max: number | null
}

interface StoredSampleEnvelope {
  scopeKey: string
  updatedAt: number
  samples: DashboardSample[]
}

const STORAGE_KEY = 'cyxcbot.dashboardSamples.v2'
const LEGACY_STORAGE_KEY = 'cyxcbot.dashboardSamples.v1'
const MAX_SAMPLES = 36
/** 采样保留窗口（30 分钟），超时自动失效，避免无期限留存 */
export const SAMPLE_TTL_MS = 30 * 60 * 1000
/** 仪表盘每 30 秒轮询一次，超过 90 秒视为断层间隔，不计作连续增量也不连线 */
export const MAX_CONTIGUOUS_GAP_MS = 90 * 1000
const MIN_SAMPLE_INTERVAL_MS = 5000
const MAX_FUTURE_SKEW_MS = 5000

let memoryEnvelope: StoredSampleEnvelope | null = null
/** 单调递增会话纪元：登出/重新登录/初始化清理时递增，阻止在途异步响应写回旧会话 */
let sampleSessionEpoch = 0

export function getDashboardSampleEpoch(): number {
  return sampleSessionEpoch
}

export function buildDashboardSampleScope(
  user: { id: number; username: string } | null | undefined,
): string {
  if (!user) return ''
  return `user:${user.id}:${user.username}`
}

function isValidNumberOrNull(value: unknown): value is number | null {
  return value === null || (typeof value === 'number' && Number.isFinite(value))
}

function isValidSample(item: unknown): item is DashboardSample {
  if (!item || typeof item !== 'object') return false
  const record = item as Record<string, unknown>
  return (
    typeof record.ts === 'number' &&
    Number.isFinite(record.ts) &&
    isValidNumberOrNull(record.dynamicChecks) &&
    isValidNumberOrNull(record.liveChecks) &&
    isValidNumberOrNull(record.xChecks) &&
    isValidNumberOrNull(record.processCpuPercent) &&
    isValidNumberOrNull(record.processMemoryMb) &&
    isValidNumberOrNull(record.diskPercent)
  )
}

function pruneExpiredSamples(samples: DashboardSample[], now: number): DashboardSample[] {
  return samples
    .filter((item) => {
      if (!isValidSample(item)) return false
      if (now - item.ts > SAMPLE_TTL_MS) return false
      if (item.ts > now + MAX_FUTURE_SKEW_MS) return false
      return true
    })
    .slice(-MAX_SAMPLES)
}

function parseStoredEnvelope(raw: string | null): StoredSampleEnvelope | null {
  if (!raw) return null
  try {
    const parsed = JSON.parse(raw) as Partial<StoredSampleEnvelope> | null
    if (
      !parsed ||
      typeof parsed !== 'object' ||
      typeof parsed.scopeKey !== 'string' ||
      typeof parsed.updatedAt !== 'number' ||
      !Number.isFinite(parsed.updatedAt) ||
      !Array.isArray(parsed.samples)
    ) {
      return null
    }
    return {
      scopeKey: parsed.scopeKey,
      updatedAt: parsed.updatedAt,
      samples: parsed.samples as DashboardSample[],
    }
  } catch {
    return null
  }
}

function removeStorageKeys() {
  try {
    sessionStorage.removeItem(STORAGE_KEY)
    sessionStorage.removeItem(LEGACY_STORAGE_KEY)
  } catch {
    // ignore storage errors in restricted environments
  }
}

export function clearDashboardSamples(): void {
  sampleSessionEpoch += 1
  memoryEnvelope = null
  removeStorageKeys()
}

function persistEnvelope(envelope: StoredSampleEnvelope): DashboardSample[] {
  if (envelope.samples.length === 0) {
    memoryEnvelope = null
    removeStorageKeys()
    return []
  }
  memoryEnvelope = envelope
  try {
    sessionStorage.removeItem(LEGACY_STORAGE_KEY)
    sessionStorage.setItem(STORAGE_KEY, JSON.stringify(envelope))
  } catch {
    // 隐私模式或配额不足时仅保留内存采样
  }
  return envelope.samples
}

function readMemoryOnly(scopeKey: string, now: number): DashboardSample[] {
  if (!memoryEnvelope || memoryEnvelope.scopeKey !== scopeKey) return []
  if (now - memoryEnvelope.updatedAt > SAMPLE_TTL_MS) return []
  return pruneExpiredSamples(memoryEnvelope.samples, now)
}

/**
 * 纯只读查询：绝不在渲染期修改 sessionStorage 或内存状态。
 * 跨账号、格式损坏或超过 TTL 的数据一律返回空数组。
 */
export function readDashboardSamples(scopeKey: string, now = Date.now()): DashboardSample[] {
  if (!scopeKey) return []
  try {
    const raw = sessionStorage.getItem(STORAGE_KEY)
    if (!raw) {
      return readMemoryOnly(scopeKey, now)
    }
    const parsed = parseStoredEnvelope(raw)
    if (!parsed || parsed.scopeKey !== scopeKey || now - parsed.updatedAt > SAMPLE_TTL_MS) {
      return []
    }
    return pruneExpiredSamples(parsed.samples, now)
  } catch {
    return readMemoryOnly(scopeKey, now)
  }
}

/**
 * 显式存储维护（仅在 effect 或写入前调用，严禁在渲染期调用）：
 * 清理旧版键、异账号键及过期样本，返回清理后的有效列表。
 */
export function pruneDashboardSamplesStorage(scopeKey: string, now = Date.now()): DashboardSample[] {
  if (!scopeKey) return []
  try {
    sessionStorage.removeItem(LEGACY_STORAGE_KEY)
    const raw = sessionStorage.getItem(STORAGE_KEY)
    if (!raw) {
      if (
        !memoryEnvelope ||
        memoryEnvelope.scopeKey !== scopeKey ||
        now - memoryEnvelope.updatedAt > SAMPLE_TTL_MS
      ) {
        memoryEnvelope = null
        return []
      }
      const validMem = pruneExpiredSamples(memoryEnvelope.samples, now)
      memoryEnvelope = validMem.length > 0 ? { ...memoryEnvelope, samples: validMem } : null
      return validMem
    }
    const parsed = parseStoredEnvelope(raw)
    if (!parsed || parsed.scopeKey !== scopeKey || now - parsed.updatedAt > SAMPLE_TTL_MS) {
      memoryEnvelope = null
      removeStorageKeys()
      return []
    }
    const valid = pruneExpiredSamples(parsed.samples, now)
    if (valid.length === 0) {
      memoryEnvelope = null
      removeStorageKeys()
      return []
    }
    const nextEnvelope: StoredSampleEnvelope = {
      scopeKey,
      updatedAt: parsed.updatedAt,
      samples: valid,
    }
    memoryEnvelope = nextEnvelope
    if (valid.length !== parsed.samples.length) {
      persistEnvelope(nextEnvelope)
    }
    return valid
  } catch {
    const validMem = readMemoryOnly(scopeKey, now)
    memoryEnvelope =
      validMem.length > 0 && memoryEnvelope
        ? { ...memoryEnvelope, samples: validMem }
        : null
    return validMem
  }
}

export function appendDashboardSample(
  scopeKey: string,
  sample: DashboardSample,
  now = sample.ts,
  expectedEpoch?: number,
): DashboardSample[] {
  if (!scopeKey || !isValidSample(sample)) return []
  // 若发起请求后发生过登出/切换账号，拒绝将过期响应写回存储
  if (expectedEpoch !== undefined && expectedEpoch !== sampleSessionEpoch) {
    return readDashboardSamples(scopeKey, now)
  }
  const current = pruneDashboardSamplesStorage(scopeKey, now)
  const last = current[current.length - 1]
  // 忽略 5 秒内的重复采样（例如 StrictMode 双触发或连续点击）
  if (last && sample.ts >= last.ts && sample.ts - last.ts < MIN_SAMPLE_INTERVAL_MS) {
    const updated = [...current.slice(0, -1), sample]
    return persistEnvelope({ scopeKey, updatedAt: now, samples: updated })
  }
  const next = [...current, sample].slice(-MAX_SAMPLES)
  return persistEnvelope({ scopeKey, updatedAt: now, samples: next })
}

/**
 * 计算相邻两次真实采样之间的检查增量槽位。
 * 计数回落（进程重启）、异常缺测或超长间隔均标记为对应异常态（delta 为 null），绝不伪装成 0。
 */
export function computeCheckSlots(
  samples: DashboardSample[],
  key: 'dynamicChecks' | 'liveChecks' | 'xChecks',
): CheckDeltaSlot[] {
  const slots: CheckDeltaSlot[] = []
  for (let index = 1; index < samples.length; index += 1) {
    const prev = samples[index - 1]
    const curr = samples[index]
    const dt = curr.ts - prev.ts
    if (dt <= 0 || dt > MAX_CONTIGUOUS_GAP_MS) {
      slots.push({ ts: curr.ts, delta: null, status: 'gap' })
      continue
    }
    const prevVal = prev[key]
    const currVal = curr[key]
    if (
      typeof prevVal !== 'number' ||
      typeof currVal !== 'number' ||
      !Number.isFinite(prevVal) ||
      !Number.isFinite(currVal) ||
      prevVal < 0 ||
      currVal < 0
    ) {
      slots.push({ ts: curr.ts, delta: null, status: 'missing' })
      continue
    }
    if (currVal < prevVal) {
      slots.push({ ts: curr.ts, delta: null, status: 'reset' })
      continue
    }
    slots.push({ ts: curr.ts, delta: currVal - prevVal, status: 'ok' })
  }
  return slots
}

/**
 * 提取资源指标的连续折线分段；缺测或超长间隔处显式断开，仅点数 >= 2 的连续段可画折线。
 */
export function extractSparklineSegments(
  samples: DashboardSample[],
  key: 'processCpuPercent' | 'processMemoryMb' | 'diskPercent',
  maxPoints = 18,
): SparklineSeries {
  const windowSamples = samples.slice(-maxPoints)
  if (windowSamples.length === 0) {
    return {
      segments: [],
      isolatedPoints: [],
      validCount: 0,
      totalSlots: 0,
      hasBreaks: false,
      min: null,
      max: null,
    }
  }

  const segments: SparklinePoint[][] = []
  const isolatedPoints: SparklinePoint[] = []
  let currentRun: SparklinePoint[] = []
  let validCount = 0
  let hasBreaks = false
  let min: number | null = null
  let max: number | null = null
  let visualSlot = 0

  const flushRun = () => {
    if (currentRun.length >= 2) {
      segments.push(currentRun)
    } else if (currentRun.length === 1) {
      isolatedPoints.push(currentRun[0])
    }
    currentRun = []
  }

  for (let index = 0; index < windowSamples.length; index += 1) {
    const sample = windowSamples[index]
    const value = sample[key]
    const isValid = typeof value === 'number' && Number.isFinite(value) && value >= 0

    if (!isValid) {
      hasBreaks = true
      flushRun()
      visualSlot += 1
      continue
    }

    if (currentRun.length > 0) {
      const prev = currentRun[currentRun.length - 1]
      const dt = sample.ts - prev.ts
      if (dt <= 0 || dt > MAX_CONTIGUOUS_GAP_MS) {
        hasBreaks = true
        flushRun()
        // 在两个有效段之间保留一个视觉断层槽位，确保折线断开清晰可见
        visualSlot += 1
      }
    }

    currentRun.push({ slotIndex: visualSlot, value, ts: sample.ts })
    validCount += 1
    min = min === null ? value : Math.min(min, value)
    max = max === null ? value : Math.max(max, value)
    visualSlot += 1
  }

  flushRun()

  return {
    segments,
    isolatedPoints,
    validCount,
    totalSlots: visualSlot,
    hasBreaks,
    min,
    max,
  }
}

/** 拆分形如 "286.4 MB" 的数值与单位，便于同基线排版。 */
export function splitValueUnit(formatted: string): { value: string; unit: string } {
  const match = formatted.trim().match(/^([\d.,]+)\s*(.*)$/)
  if (!match) return { value: formatted, unit: '' }
  return { value: match[1], unit: match[2] }
}
