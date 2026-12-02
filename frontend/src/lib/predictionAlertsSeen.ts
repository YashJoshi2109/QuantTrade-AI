/**
 * "Seen" bookkeeping for home alerts (big moves today / model signals). Alerts are shown as a
 * badge on a bell, never as an unsolicited toast; opening the list marks the
 * current high-severity alerts as seen so the badge clears.
 */
import type { PredictionAlert } from '@/lib/api'
import { isSessionMove } from '@/lib/predictionAlertCopy'

export const SEEN_ALERTS_KEY = 'qt.predictionAlerts.seen'
const MAX_SEEN = 100

export const LEGACY_CUTOFF_KEY = 'qt.predictionAlerts.legacyCutoff'

/** Current US-market (New York) calendar date, YYYY-MM-DD. */
export function usMarketDate(now: Date = new Date()): string {
  return new Intl.DateTimeFormat('en-CA', { timeZone: 'America/New_York' }).format(now)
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
    if (stored && /^\d{4}-\d{2}-\d{2}$/.test(stored)) return stored
    window.localStorage.setItem(LEGACY_CUTOFF_KEY, today)
  } catch {
    /* storage unavailable: fall through to today */
  }
  return today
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

/** Add `alerts` to the seen set (newest kept, capped) and persist it. */
export function markAlertsSeen(seen: ReadonlySet<string>, alerts: PredictionAlert[], today?: string): Set<string> {
  const next = Array.from(seen)
  for (const a of alerts) {
    const k = alertKey(a, today)
    if (!next.includes(k)) next.push(k)
  }
  const capped = next.slice(-MAX_SEEN)
  try {
    window.localStorage.setItem(SEEN_ALERTS_KEY, JSON.stringify(capped))
  } catch {
    /* storage unavailable: the badge just clears for this session */
  }
  return new Set(capped)
}
