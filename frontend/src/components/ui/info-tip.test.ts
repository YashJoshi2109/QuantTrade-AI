import { describe, expect, it } from 'vitest'
import { placeTip } from './info-tip'

const r = (top: number, left: number) => ({ top, bottom: top + 16, left, width: 16 })

describe('placeTip', () => {
  it('goes above the icon when there is room, centred on it', () => {
    const p = placeTip(r(400, 500), 288, 120, 1440, 900)
    expect(p.side).toBe('top')
    expect(p.top).toBe(400 - 8 - 120)
    expect(p.left).toBe(500 + 8 - 144)
  })
  it('flips below near the top of the viewport', () => {
    const p = placeTip(r(40, 500), 288, 120, 1440, 900)
    expect(p.side).toBe('bottom')
    expect(p.top).toBe(40 + 16 + 8)
  })
  it('stays 12px inside both edges on a phone', () => {
    expect(placeTip(r(400, 4), 288, 120, 390, 844).left).toBe(12)
    expect(placeTip(r(400, 370), 288, 120, 390, 844).left).toBe(390 - 12 - 288)
  })
})
