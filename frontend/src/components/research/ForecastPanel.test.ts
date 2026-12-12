import { describe, expect, it } from 'vitest'
import { buildForecastChart, tipLeft } from './ForecastChart'
import { recentCloses, type ForecastResponse } from './ForecastPanel'

const pt = (h: number, point: number, w: number) => ({
  h, date: `2026-12-${String(h).padStart(2, '0')}`, point, exp_return_pct: 0, prob_up: 0.5,
  bands: { '50': [point - w / 3, point + w / 3], '80': [point - w / 1.5, point + w / 1.5], '95': [point - w, point + w] },
}) as ForecastResponse['path'][number]

const data = {
  ticker: 'TEST', as_of: '2026-11-24', last_close: 100, horizons: [],
  path: Array.from({ length: 20 }, (_, i) => pt(i + 1, 100 + i * 0.1, 2 + i)),
} as unknown as ForecastResponse
const history = Array.from({ length: 30 }, (_, i) => ({ date: `2026-10-${String(i + 1).padStart(2, '0')}`, close: 90 + i / 3 }))

describe('buildForecastChart', () => {
  const W = 800, H = 300
  const g = buildForecastChart(data, history, W, H)
  it('puts history left of today and the forecast right of it', () => {
    expect(g.n).toBe(29)
    expect(g.x(-g.n)).toBeCloseTo(g.pad.l, 5)
    expect(g.x(g.P)).toBeCloseTo(W - g.pad.r, 5)
    expect(g.x(0)).toBeGreaterThan(g.x(-1))
  })
  it('keeps every point inside the plot', () => {
    for (const lvl of ['50', '80', '95'] as const) {
      for (const pair of g.band(lvl).split(' ')) {
        const [x, y] = pair.split(',').map(Number)
        expect(x).toBeGreaterThanOrEqual(g.pad.l - 0.1); expect(x).toBeLessThanOrEqual(W - g.pad.r + 0.1)
        expect(y).toBeGreaterThanOrEqual(g.pad.t - 0.1); expect(y).toBeLessThanOrEqual(H - g.pad.b + 0.1)
      }
    }
  })
  it('history ends at the forecast close; centre starts there', () => {
    expect(g.histLine.split(' ').at(-1)).toBe(g.centre.split(' ')[0])
  })
  it('maps pixels back to the nearest index, clamped', () => {
    expect(g.indexAt(g.x(5))).toBe(5)
    expect(g.indexAt(-50)).toBe(-g.n)
    expect(g.indexAt(W + 50)).toBe(g.P)
  })
  it('works without history', () => {
    const h0 = buildForecastChart(data, [], W, H)
    expect(h0.n).toBe(0)
    expect(h0.x(0)).toBeCloseTo(h0.pad.l, 5)
  })
})

describe('tipLeft', () => {
  it('sits right of the crosshair and flips left near the edge', () => {
    expect(tipLeft(100, 800)).toBe(114)
    expect(tipLeft(700, 800)).toBe(700 - 14 - 216)
    expect(tipLeft(150, 300)).toBe(8)
  })
})

describe('recentCloses', () => {
  it('keeps closes up to as-of, oldest first, de-duplicated, last n', () => {
    const bars = [
      { timestamp: '2026-11-25T00:00:00Z', close: 5 }, { timestamp: '2026-11-20T00:00:00Z', close: 3 },
      { timestamp: '2026-11-21T00:00:00Z', close: 4 }, { timestamp: '2026-11-21T00:00:00Z', close: 4.1 },
      { timestamp: '2026-11-19T00:00:00Z', close: 0 },
    ]
    expect(recentCloses(bars, '2026-11-24', 2)).toEqual([{ date: '2026-11-20', close: 3 }, { date: '2026-11-21', close: 4.1 }])
    expect(recentCloses(undefined, '2026-11-24')).toEqual([])
  })
})

describe('spaced', () => {
  it('drops labels that would collide, earlier entries win', async () => {
    const { spaced } = await import('./ForecastChart')
    const out = spaced([{ px: 100, l: 'Today' }, { px: 400, l: '3M' }, { px: 110, l: '1D' }, { px: 160, l: '1W' }], 50)
    expect(out.map((o) => o.l)).toEqual(['Today', '1W', '3M'])
  })
})
