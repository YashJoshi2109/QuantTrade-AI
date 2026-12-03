/**
 * Copy for the home "alerts" surfaces (widget + header bell). With no promoted
 * model every item is a `session_move`: a move that already happened today.
 * It must never read as a forecast, so it carries no confidence, no
 * "expected" and no "may rise/fall" wording.
 */
import type { PredictionAlert } from '@/lib/api'

type AlertLike = Pick<PredictionAlert, 'kind' | 'confidence'>

export function isSessionMove(a: AlertLike): boolean {
  return a.kind === 'session_move' || (a.kind == null && a.confidence == null)
}

function realisedPct(a: Pick<PredictionAlert, 'change_percent'>): number | null {
  const v = a.change_percent
  return typeof v === 'number' && Number.isFinite(v) ? v : null
}

/** Signed one-decimal figure for a realised move, e.g. "+3.1%". */
export function moveText(a: Pick<PredictionAlert, 'change_percent'>): string {
  const v = realisedPct(a)
  if (v == null) return 'N/A'
  return `${v >= 0 ? '+' : '-'}${Math.abs(v).toFixed(1)}%`
}

/** "Fri, Dec 4" from a YYYY-MM-DD string, built from its parts so no timezone can shift the day. */
export function formatSessionDate(isoDate: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(isoDate)
  if (!m) return isoDate
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])]
  return new Date(Date.UTC(y, mo - 1, d)).toLocaleDateString('en-US', {
    weekday: 'short',
    month: 'short',
    day: 'numeric',
    timeZone: 'UTC',
  })
}

/** Is this move from the current US-market date? (No date: the API gave none, taken as current.) */
function isCurrentDay(a: Pick<PredictionAlert, 'session_date'>, today?: string): boolean {
  return !a.session_date || !today || a.session_date === today
}

/** Live quotes: the backend says the session is in progress and it is the current date. */
export function isLiveMove(a: PredictionAlert, today?: string): boolean {
  return isSessionMove(a) && a.session_live === true && isCurrentDay(a, today)
}

/**
 * One line for an alert: "up 3.1% today" or "up 3.1% on Fri, Dec 4" for a move,
 * the model message for a forecast. `today` is the US-market date (usMarketDate()).
 */
export function alertSummary(a: PredictionAlert, today?: string): string {
  if (!isSessionMove(a)) return a.message
  const v = realisedPct(a)
  if (v == null) return a.message
  const when = isCurrentDay(a, today) ? 'today' : `on ${formatSessionDate(a.session_date as string)}`
  return `${v >= 0 ? 'up' : 'down'} ${Math.abs(v).toFixed(1)}% ${when}`
}

/**
 * Section title that is true for what the list holds. Compute it from the full
 * fetched list on every surface so the widget and the bell cannot disagree.
 */
export function alertsHeading(alerts: PredictionAlert[], today?: string): string {
  if (alerts.length === 0) return 'Alerts'
  const moves = alerts.filter(isSessionMove)
  if (moves.length === 0) return 'Signal alerts'
  if (moves.length < alerts.length) return 'Alerts'
  const current = moves.filter((a) => isCurrentDay(a, today)).length
  return current === moves.length ? 'Big moves today' : current === 0 ? 'Big moves, last session' : 'Big moves'
}

/** Neutral: an empty list says nothing about why (no moves, or no model signal). */
export function alertsEmptyText(): string {
  return 'Nothing to show right now.'
}

/**
 * Chip colour. A move's size is neutral emphasis (a +4% rally must not get a
 * red chip beside a green arrow); forecast severity keeps its red/amber scale.
 */
export function alertChipClass(a: PredictionAlert): string {
  if (isSessionMove(a)) {
    return a.severity === 'high'
      ? 'bg-surface-raised text-fg-primary border-line-default'
      : a.severity === 'medium'
        ? 'bg-surface-raised text-fg-secondary border-line-subtle'
        : 'bg-surface-raised text-fg-muted border-line-subtle'
  }
  return a.severity === 'high'
    ? 'bg-red-500/15 text-red-700 dark:text-red-300 border-red-500/20'
    : a.severity === 'medium'
      ? 'bg-amber-500/15 text-amber-800 dark:text-amber-300 border-amber-500/20'
      : 'bg-surface-raised text-fg-secondary border-line-subtle'
}

/** Chip text: a move's size bucket, or a forecast's severity. */
export function alertBadgeLabel(a: PredictionAlert): string {
  if (!isSessionMove(a)) return a.severity
  return a.severity === 'high' ? 'large' : a.severity === 'medium' ? 'notable' : 'small'
}
