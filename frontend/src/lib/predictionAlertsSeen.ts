/**
 * "Seen" bookkeeping for home alerts (big moves today / model signals). Alerts are shown as a
 * badge on a bell, never as an unsolicited toast; opening the list marks the
 * current high-severity alerts as seen so the badge clears.
 */
import type { PredictionAlert } from '@/lib/api'

export const SEEN_ALERTS_KEY = 'qt.predictionAlerts.seen'
const MAX_SEEN = 100

export function alertKey(a: Pick<PredictionAlert, 'symbol' | 'timeframe' | 'direction'>): string {
  return `${a.symbol}|${a.timeframe}|${String(a.direction ?? '').toLowerCase()}`
}

/** High-severity alerts the user has not opened yet. */
export function unseenHighAlerts(alerts: PredictionAlert[], seen: ReadonlySet<string>): PredictionAlert[] {
  return alerts.filter((a) => a.severity === 'high' && !seen.has(alertKey(a)))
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
export function markAlertsSeen(seen: ReadonlySet<string>, alerts: PredictionAlert[]): Set<string> {
  const next = Array.from(seen)
  for (const a of alerts) {
    const k = alertKey(a)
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
