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

/** One line for an alert: "up 3.1% today" for a move, the model message for a forecast. */
export function alertSummary(a: PredictionAlert): string {
  if (!isSessionMove(a)) return a.message
  const v = realisedPct(a)
  if (v == null) return a.message
  return `${v >= 0 ? 'up' : 'down'} ${Math.abs(v).toFixed(1)}% today`
}

/**
 * Section title that is true for what the list holds. Compute it from the full
 * fetched list on every surface so the widget and the bell cannot disagree.
 */
export function alertsHeading(alerts: PredictionAlert[]): string {
  if (alerts.length === 0) return 'Alerts'
  const moves = alerts.filter(isSessionMove).length
  if (moves === alerts.length) return 'Big moves today'
  return moves === 0 ? 'Signal alerts' : 'Alerts'
}

/** True whether the list is empty because nothing moved or because no model fired. */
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
