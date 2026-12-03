/**
 * "Seen" bookkeeping for home alerts (big moves today / model signals). Alerts are shown as a
 * badge on a bell, never as an unsolicited toast; opening the list marks the
 * current high-severity alerts as seen so the badge clears.
 */
import type { PredictionAlert } from '@/lib/api'
import { isSessionMove } from '@/lib/predictionAlertCopy'

export const SEEN_ALERTS_KEY = 'qt.predictionAlerts.seen'

export const LEGACY_CUTOFF_KEY = 'qt.predictionAlerts.legacyCutoff'

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/
const isIsoDate = (v: unknown): v is string => typeof v === 'string' && ISO_DATE.test(v)

/** Current US-market (New York) calendar date, YYYY-MM-DD (validated; UTC date if Intl fails). */
export function usMarketDate(now: Date = new Date()): string {
  try {
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: 'America/New_York',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).formatToParts(now)
    const get = (t: string) => parts.find((p) => p.type === t)?.value
    const out = `${get('year')}-${get('month')}-${get('day')}`
    if (isIsoDate(out)) return out
  } catch {
    /* fall through */
  }
  const t = Number.isNaN(now.getTime()) ? new Date() : now
  return t.toISOString().slice(0, 10)
}

function shiftDays(date: string, days: number): string {
  const [y, m, d] = date.split('-').map(Number)
  return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10)
}

const baseKey = (a: Pick<PredictionAlert, 'symbol' | 'timeframe' | 'direction'>): string =>
  `${a.symbol}|${a.timeframe}|${String(a.direction ?? '').toLowerCase()}`

type KeyedAlert = Pick<PredictionAlert, 'symbol' | 'timeframe' | 'direction' | 'kind' | 'confidence' | 'session_date'>

const dateOf = (a: KeyedAlert, today?: string): string | undefined =>
  isSessionMove(a) ? (a.session_date ?? today) || undefined : undefined

/**
 * Seen key. A session move belongs to one trading day, so yesterday's "NVDA up"
 * does not silence today's; model alerts keep the original undated key.
 */
export function alertKey(a: KeyedAlert, today?: string): string {
  const d = dateOf(a, today)
  return d ? `${baseKey(a)}|${d}` : baseKey(a)
}

interface SeenOpts {
  /** Client US-market date, used when a session move carries no session_date. */
  today?: string
  /**
   * Date the dated key format was first seen in this browser. An undated
   * (legacy) key was written before that, so it still counts as seen for
   * moves dated on or before it and never for later days.
   */
  legacyCutoff?: string | null
}

export function isAlertSeen(a: KeyedAlert, seen: ReadonlySet<string>, opts: SeenOpts = {}): boolean {
  if (seen.has(alertKey(a, opts.today))) return true
  const d = dateOf(a, opts.today)
  return !!d && !!opts.legacyCutoff && d <= opts.legacyCutoff && seen.has(baseKey(a))
}

/** First-run date for the dated key format; stored once and never moved. */
export function readLegacyCutoff(today: string): string {
  try {
    const stored = window.localStorage.getItem(LEGACY_CUTOFF_KEY)
    if (isIsoDate(stored)) return stored
    const valid = isIsoDate(today) ? today : usMarketDate()
    window.localStorage.setItem(LEGACY_CUTOFF_KEY, valid)
    return valid
  } catch {
    /* storage unavailable: fall through to today */
  }
  return isIsoDate(today) ? today : usMarketDate()
}

/** High-severity alerts the user has not opened yet. */
export function unseenHighAlerts(alerts: PredictionAlert[], seen: ReadonlySet<string>, opts: SeenOpts = {}): PredictionAlert[] {
  return alerts.filter((a) => a.severity === 'high' && !isAlertSeen(a, seen, opts))
}

export function readSeenAlerts(): Set<string> {
  try {
    const raw = window.localStorage.getItem(SEEN_ALERTS_KEY)
    const list = raw ? (JSON.parse(raw) as unknown) : []
    return new Set(Array.isArray(list) ? list.filter((x): x is string => typeof x === 'string') : [])
  } catch {
    return new Set()
  }
}

const MAX_MODEL_KEYS = 100
const MAX_MOVE_KEYS = 100
const MOVE_KEY_DAYS = 7
const DATED = /\|(\d{4}-\d{2}-\d{2})$/

/**
 * Add `alerts` to the seen set and persist it. Marking an existing key again
 * refreshes its recency. Dated move keys older than 7 days are dropped, and
 * moves and model keys are capped separately, so a burst of moves can never
 * evict a model alert's key.
 */
export function markAlertsSeen(seen: ReadonlySet<string>, alerts: PredictionAlert[], today?: string): Set<string> {
  const next = Array.from(seen)
  for (const a of alerts) {
    const k = alertKey(a, today)
    const i = next.indexOf(k)
    if (i >= 0) next.splice(i, 1)
    next.push(k)
  }
  const oldest = shiftDays(isIsoDate(today) ? today : usMarketDate(), -MOVE_KEY_DAYS)
  const models: string[] = []
  const moves: Array<{ k: string; d: string }> = []
  for (const k of next) {
    const m = DATED.exec(k)
    if (!m) models.push(k)
    else if (m[1] >= oldest) moves.push({ k, d: m[1] })
  }
  // oldest-dated first (stable), so the cap drops the oldest days before newer ones
  moves.sort((x, y) => (x.d < y.d ? -1 : x.d > y.d ? 1 : 0))
  const capped = [...models.slice(-MAX_MODEL_KEYS), ...moves.slice(-MAX_MOVE_KEYS).map((x) => x.k)]
  try {
    window.localStorage.setItem(SEEN_ALERTS_KEY, JSON.stringify(capped))
  } catch {
    /* storage unavailable: the badge just clears for this session */
  }
  return new Set(capped)
}
