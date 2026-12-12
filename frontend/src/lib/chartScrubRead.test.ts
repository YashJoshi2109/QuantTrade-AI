import { describe, expect, it } from 'vitest'
import { scrubRead } from './chartScrub'

const bars = [
  { timestamp: '2025-12-01T05:00:00Z', close: 180 },
  { timestamp: '2025-12-02T05:00:00Z', close: 182 },
  { timestamp: '2026-09-02T05:00:00Z', close: 224.16 },
  { timestamp: '2026-09-03T05:00:00Z', close: 221.92 },
]

describe('scrubRead', () => {
  it('labels the period change and adds the bar’s own day change', () => {
    const r = scrubRead({ price: 224.16, index: 2 }, bars, false)
    expect(r.since?.label).toBe('since Dec 1')
    expect(r.since?.pct).toBeCloseTo(24.53, 2)
    expect(r.day?.pct).toBeCloseTo((224.16 / 182 - 1) * 100, 6)
  })
  it('finds the bar by close when the index is missing or stale', () => {
    expect(scrubRead({ price: 221.92 }, bars, false).day?.pct).toBeCloseTo((221.92 / 224.16 - 1) * 100, 6)
    expect(scrubRead({ price: 221.92, index: 0 }, bars, false).day?.pct).toBeCloseTo((221.92 / 224.16 - 1) * 100, 6)
  })
  it('first bar has neither; intraday has no day change and says "since open"', () => {
    expect(scrubRead({ price: 180, index: 0 }, bars, false)).toEqual({ since: null, day: null })
    const r = scrubRead({ price: 182, index: 1 }, bars, true)
    expect(r.day).toBeNull()
    expect(r.since?.label).toBe('since open')
  })
})
