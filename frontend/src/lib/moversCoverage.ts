/**
 * Note for the movers lists, shared by the desktop and mobile views. The backend marks
 * /market/movers `partial` when fewer than 90% of the universe has a usable quote, and
 * `previous_session` while today's session is not yet covered well enough (for example just
 * after the open): the lists then describe the previous trading session. One helper so every
 * view says the same thing.
 */
export interface MoversCoverage {
  partial?: boolean
  usable_quotes?: number
  universe_size?: number
  previous_session?: boolean
  session_date?: string | null
}

export function moversCoverageNote(m: MoversCoverage | null | undefined): string | null {
  if (!m) return null
  const parts: string[] = []
  if (m.previous_session === true) parts.push('Previous session')
  if (m.partial === true) {
    const usable = m.usable_quotes
    const total = m.universe_size
    parts.push(
      typeof usable === 'number' && typeof total === 'number' && total > 0
        ? `Updating, ${usable.toLocaleString('en-US')} of ${total.toLocaleString('en-US')} stocks`
        : 'Updating',
    )
  }
  return parts.length ? parts.join(' · ') : null
}
