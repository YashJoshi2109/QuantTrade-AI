import { describe, expect, it } from 'vitest'
import { changesBp, curveShape, fmtBp } from './yieldCurve'

const pts = (ys: number[]) => ys.map((y, i) => ({ tenor: ['3M', '2Y', '5Y', '10Y', '30Y'][i], years: i, yield_pct: y }))

describe('yieldCurve', () => {
  it('reads the shape from the spreads', () => {
    expect(curveShape(pts([4.3, 4.7, 4.7, 4.9, 5.3]), 25, 59)).toBe('normal')
    expect(curveShape(pts([5.3, 4.9, 4.4, 4.2, 4.4]), -70, -110)).toBe('inverted')
    expect(curveShape(pts([4.5, 4.55, 4.6, 4.55, 4.6]), 0, 5)).toBe('flat')
    expect(curveShape(pts([4.3, 4.8, 4.9, 4.4, 4.35]), -15, 10)).toBe('inverted')
    expect(curveShape(pts([4.3, 4.6, 4.9, 4.4, 4.3]), 5, 10)).toBe('humped')
    expect(curveShape(pts([4, 4]), undefined, undefined)).toBeNull()
  })
  it('computes bp changes on shared tenors and formats them', () => {
    expect(changesBp(pts([4.3, 4.7]), pts([4.4, 4.5]))).toEqual({ '3M': -10, '2Y': 20 })
    expect(changesBp(pts([4.3]))).toEqual({})
    expect(fmtBp(20)).toBe('+20bp'); expect(fmtBp(-7)).toBe('−7bp'); expect(fmtBp(0)).toBe('0bp')
  })
})
