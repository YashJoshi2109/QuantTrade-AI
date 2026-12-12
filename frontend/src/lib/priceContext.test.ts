import { describe, expect, it } from 'vitest'
import { analystTargets, pctChange, rangePos, weekRange } from './priceContext'

describe('priceContext', () => {
  it('rangePos clamps and rejects bad input', () => {
    expect(rangePos(150, 100, 200)).toBe(0.5)
    expect(rangePos(250, 100, 200)).toBe(1)
    expect(rangePos(150, 200, 100)).toBeNull()
    expect(rangePos(null, 100, 200)).toBeNull()
  })
  it('weekRange reports distance from high and low', () => {
    const r = weekRange(358.54, 243.42, 360.83)!
    expect(r.pos).toBeCloseTo(0.9805, 3)
    expect(r.fromHigh).toBeCloseTo(-0.63, 2)
    expect(r.fromLow).toBeCloseTo(47.29, 2)
  })
  it('analystTargets: upside to the average, price outside the band flagged', () => {
    const t = analystTargets(358.54, 250, 425, 345.63)!
    expect(t.upside).toBeCloseTo(-3.6, 1)
    expect(t.avgPos).toBeCloseTo(0.5464, 3)
    expect(t.priceOutside).toBeNull()
    expect(analystTargets(500, 250, 425, 345.63)!.priceOutside).toBe('above')
    expect(analystTargets(300, 0, 425, 345)).toBeNull()
    expect(pctChange(110, 100)).toBeCloseTo(10)
  })
})
