import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  ago, fearGreedBand, fmtDay, marketOutcomes, fetchCommodities, groupCommodities, isStale, parsePct, policyLabel,
  radarTone, regimeHeadline, yesProbability, type CommodityQuote,
} from './marketIntel'

describe('marketIntel helpers', () => {
  const now = 1_800_000_000_000
  it('ago', () => {
    expect(ago(now - 2_000, now)).toBe('just now')
    expect(ago(now - 42_000, now)).toBe('42s ago')
    expect(ago(now - 3 * 60_000, now)).toBe('3m ago')
    expect(ago(now - 2 * 3_600_000, now)).toBe('2h ago')
    expect(ago(null, now)).toBe('')
  })
  it('isStale after three missed polls', () => {
    expect(isStale(now - 89_000, 30_000, now)).toBe(false)
    expect(isStale(now - 91_000, 30_000, now)).toBe(true)
  })
  it('regimeHeadline leads with the answer', () => {
    expect(regimeHeadline({ overall_signal: 'CASH', bullish_count: 1, total_signals: 8 })).toEqual({ title: 'Risk-off: 1 of 8 signals bullish', tone: 'negative' })
    expect(regimeHeadline({ overall_signal: 'INVEST', bullish_count: 6, total_signals: 8 }).tone).toBe('positive')
    expect(regimeHeadline({ overall_signal: 'CAUTIOUS', bullish_count: 4, total_signals: 8 }).title).toMatch(/^Mixed/)
  })
  it('fearGreedBand', () => {
    expect(fearGreedBand(11)).toEqual({ label: 'Extreme fear', tone: 'negative' })
    expect(fearGreedBand(50).label).toBe('Neutral')
    expect(fearGreedBand(80).label).toBe('Extreme greed')
  })
  it('radarTone / parsePct / policyLabel', () => {
    expect(radarTone('orange')).toBe('caution')
    expect(radarTone('green')).toBe('positive')
    expect(parsePct('+3.75%')).toBe(3.75)
    expect(parsePct('-0.72%')).toBe(-0.72)
    expect(parsePct('--')).toBeNull()
    expect(policyLabel('tariff')).toBe('Tariff')
    expect(policyLabel('trade_news')).toBe('Trade news')
  })
  it('groupCommodities orders groups and leaves airlines out', () => {
    const q = (group: string, name: string): CommodityQuote => ({ group, name, symbol: name, price: '1', change: '0', change_pct: '0%', direction: 'flat' })
    const g = groupCommodities([q('crypto', 'BTC'), q('airlines', 'DAL'), q('macro', 'VIX'), q('forex', 'DXY')])
    expect(g.map((x) => x.label)).toEqual(['Volatility', 'Crypto', 'Currencies'])
  })
  it('yesProbability', () => {
    expect(yesProbability({ yes_price: 0.025 })).toBe(2.5)
    expect(yesProbability({ outcomes: [{ name: 'No', price: 0.4 }, { name: 'Yes', price: 0.6 }] })).toBe(60)
    expect(yesProbability({})).toBeNull()
  })
})

describe('fetchCommodities', () => {
  afterEach(() => vi.unstubAllGlobals())
  it('drops placeholder rows and throws when nothing is priced (no fake "--" board)', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      commodities: [{ name: 'VIX', symbol: 'VIX', price: '--', change: '--', change_pct: '', direction: 'flat' }], updated_at: 'x',
    }), { status: 200 })))
    await expect(fetchCommodities()).rejects.toThrow()
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
      commodities: [
        { name: 'VIX', symbol: 'VIX', price: '23.81', change: '-2.99', change_pct: '-11.16%', direction: 'down' },
        { name: 'Gold', symbol: 'XAU', price: '--', change: '--', change_pct: '', direction: 'flat' },
      ], updated_at: 'x',
    }), { status: 200 })))
    expect((await fetchCommodities()).commodities.map((c) => c.symbol)).toEqual(['VIX'])
  })
  it('throws on HTTP errors', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('bad', { status: 502 })))
    await expect(fetchCommodities()).rejects.toThrow(/502/)
  })
})

describe('prediction outcomes and dates', () => {
  it('binary markets show the yes probability', () => {
    expect(marketOutcomes({ yes_price: 0.025, outcomes: [{ name: 'No', price: 0.975 }, { name: 'Yes', price: 0.025 }] }))
      .toEqual({ binary: true, rows: [{ name: 'Yes', pct: 2.5 }] })
  })
  it('multi-outcome markets show the top outcomes, never a bare dash', () => {
    const r = marketOutcomes({ yes_price: null, outcomes: [
      { name: 'No change', price: 0.0385 }, { name: '25 bps increase', price: 0.945 }, { name: '50+ bps increase', price: 0.0175 },
    ] })
    expect(r.binary).toBe(false)
    expect(r.rows).toEqual([{ name: '25 bps increase', pct: 94.5 }, { name: 'No change', pct: 3.9 }])
  })
  it('fmtDay', () => {
    expect(fmtDay('2026-10-01')).toBe('Oct 1, 2026')
    expect(fmtDay('')).toBe('')
  })
})
