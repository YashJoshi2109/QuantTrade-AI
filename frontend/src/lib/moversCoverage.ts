/**
 * Coverage note for the movers lists. The backend marks /market/movers `partial`
 * when fewer than 90% of the universe has a usable quote this session; the lists
 * are then a ranking of what we have so far, not of the whole market. One helper
 * so the desktop dashboard and the mobile views say the same thing.
 */
export interface MoversCoverage {
  partial?: boolean
  usable_quotes?: number
  universe_size?: number
}

export function moversCoverageNote(m: MoversCoverage | null | undefined): string | null {
  if (!m || m.partial !== true) return null
  const usable = m.usable_quotes
  const total = m.universe_size
  if (typeof usable === 'number' && typeof total === 'number' && total > 0) {
    return `Updating, ${usable.toLocaleString('en-US')} of ${total.toLocaleString('en-US')} stocks`
  }
  return 'Updating'
}
