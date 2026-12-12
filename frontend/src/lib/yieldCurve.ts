/**
 * Yield-curve reading for the Markets "Treasury yield curve" card. Pure, tested.
 */
import type { CurvePoint } from './publicData'

export type CurveShape = 'normal' | 'flat' | 'inverted' | 'humped'

/** Shape from the 10Y–2Y and 10Y–3M spreads (bp) and the curve's peak. */
export function curveShape(points: CurvePoint[], s10_2?: number, s10_3m?: number): CurveShape | null {
  if (s10_2 == null && s10_3m == null) return null
  const main = s10_3m ?? s10_2!
  if ((s10_2 ?? main) < -5 || main < -10) return 'inverted'
  if (Math.abs(main) <= 20 && Math.abs(s10_2 ?? main) <= 20) {
    const ys = points.map((p) => p.yield_pct)
    const peak = Math.max(...ys)
    const ends = Math.max(ys[0], ys[ys.length - 1])
    return peak - ends > 0.15 ? 'humped' : 'flat'
  }
  return 'normal'
}

export const SHAPE_TEXT: Record<CurveShape, { label: string; read: string; tone: 'positive' | 'caution' | 'negative' }> = {
  normal: { label: 'Normal', tone: 'positive',
    read: 'Long-term rates are above short-term rates: lenders want more for tying money up longer. This is the usual shape in a growing economy.' },
  flat: { label: 'Flat', tone: 'caution',
    read: 'Short and long rates are close. Markets often flatten when they expect growth or rate cuts to slow.' },
  humped: { label: 'Humped', tone: 'caution',
    read: 'Middle maturities pay the most. This often shows up as markets switch between expecting hikes and cuts.' },
  inverted: { label: 'Inverted', tone: 'negative',
    read: 'Short-term rates are above long-term rates. An inverted curve has come before most US recessions, though timing varies widely.' },
}

/** Basis-point change per tenor from `before` to `now` (only tenors in both). */
export function changesBp(now: CurvePoint[], before?: CurvePoint[]): Record<string, number> {
  if (!before?.length) return {}
  const b = Object.fromEntries(before.map((p) => [p.tenor, p.yield_pct]))
  const out: Record<string, number> = {}
  for (const p of now) if (b[p.tenor] != null) out[p.tenor] = Math.round((p.yield_pct - b[p.tenor]) * 100)
  return out
}

export const fmtBp = (bp: number) => `${bp > 0 ? '+' : bp < 0 ? '−' : ''}${Math.abs(bp)}bp`
