/**
 * Price-context math for the research "52-week range" and "Analyst targets"
 * blocks (desktop + mobile use the same CompanyFolioPanel). Pure, tested.
 */
const ok = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v) && v > 0

/** Position of `v` between lo and hi, 0..1 (clamped); null if unusable. */
export function rangePos(v: number | null | undefined, lo: number | null | undefined, hi: number | null | undefined): number | null {
  if (!ok(v) || !ok(lo) || !ok(hi) || hi <= lo) return null
  return Math.min(1, Math.max(0, (v - lo) / (hi - lo)))
}

/** % change from `base` to `v` (e.g. upside to target); null if unusable. */
export function pctChange(v: number | null | undefined, base: number | null | undefined): number | null {
  if (!ok(v) || !ok(base)) return null
  return ((v - base) / base) * 100
}

export interface RangeSummary { pos: number; fromHigh: number; fromLow: number }

/** Where the price sits in its 52-week range. */
export function weekRange(price?: number | null, lo?: number | null, hi?: number | null): RangeSummary | null {
  const pos = rangePos(price, lo, hi)
  if (pos == null) return null
  return { pos, fromHigh: pctChange(price, hi)!, fromLow: pctChange(price, lo)! }
}

export interface TargetSummary {
  lo: number; hi: number; avg: number | null
  /** positions of avg and price on the lo..hi axis (price may sit outside: clamped, flagged) */
  avgPos: number | null; pricePos: number | null; priceOutside: 'below' | 'above' | null
  upside: number | null
}

export function analystTargets(price?: number | null, lo?: number | null, hi?: number | null, avg?: number | null): TargetSummary | null {
  if (!ok(lo) || !ok(hi) || hi < lo) return null
  const span = hi === lo ? null : [lo, hi] as const
  return {
    lo, hi, avg: ok(avg) ? avg : null,
    avgPos: span ? rangePos(avg, lo, hi) : null,
    pricePos: span ? rangePos(price, lo, hi) : null,
    priceOutside: ok(price) ? (price < lo ? 'below' : price > hi ? 'above' : null) : null,
    upside: pctChange(avg, price),
  }
}
