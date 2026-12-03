import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PredictionAlert } from '@/lib/api'
import { alertKey, markAlertsSeen, readLegacyCutoff, readSeenAlerts, SEEN_ALERTS_KEY, unseenHighAlerts, usMarketDate, LEGACY_CUTOFF_KEY } from '@/lib/predictionAlertsSeen'

const alert = (symbol: string, severity: PredictionAlert['severity'] = 'high'): PredictionAlert => ({
  symbol,
  timeframe: '1w',
  direction: 'UP',
  expected_return: 3,
  confidence: 0.8,
  severity,
  message: `${symbol} up`,
})

describe('prediction alert badge', () => {
  beforeEach(() => window.localStorage.clear())

  it('counts only unseen high-severity alerts', () => {
    const list = [alert('NVDA'), alert('AAPL', 'medium'), alert('MSFT')]
    expect(unseenHighAlerts(list, new Set()).map((a) => a.symbol)).toEqual(['NVDA', 'MSFT'])
    expect(unseenHighAlerts(list, new Set([alertKey(alert('NVDA'))])).map((a) => a.symbol)).toEqual(['MSFT'])
  })

  it('persists seen alerts and survives bad storage contents', () => {
    const seen = markAlertsSeen(new Set(), [alert('NVDA')])
    expect(seen.has(alertKey(alert('NVDA')))).toBe(true)
    expect(readSeenAlerts().has(alertKey(alert('NVDA')))).toBe(true)
    window.localStorage.setItem(SEEN_ALERTS_KEY, '{not json')
    expect(readSeenAlerts().size).toBe(0)
  })

  describe('session moves are keyed per trading day', () => {
    const move = (symbol: string, session_date?: string): PredictionAlert => ({
      symbol, timeframe: '1d', direction: 'UP', kind: 'session_move', change_percent: 4,
      confidence: null, expected_return: null, session_date, severity: 'high', message: '',
    })

    it('a legacy (undated) key counts as seen for the same day, not for a later day', () => {
      const legacy = new Set(['NVDA|1d|up'])
      const opts = { today: '2026-12-02', legacyCutoff: '2026-12-02' }
      expect(unseenHighAlerts([move('NVDA', '2026-12-02')], legacy, opts)).toHaveLength(0)
      expect(unseenHighAlerts([move('NVDA', '2026-12-03')], legacy, { ...opts, today: '2026-12-03' })).toHaveLength(1)
    })

    it('an item without session_date uses the client market date', () => {
      const opts = { today: '2026-12-02', legacyCutoff: '2026-12-02' }
      expect(unseenHighAlerts([move('NVDA')], new Set(['NVDA|1d|up']), opts)).toHaveLength(0)
      expect(alertKey(move('NVDA'), '2026-12-02')).toBe('NVDA|1d|up|2026-12-02')
    })

    it('marking seen writes the dated key, so the same day stays seen and the next day is new', () => {
      const a = move('NVDA', '2026-12-02')
      const seen = markAlertsSeen(new Set(), [a], '2026-12-02')
      expect(seen.has('NVDA|1d|up|2026-12-02')).toBe(true)
      expect(unseenHighAlerts([a], seen, { today: '2026-12-02', legacyCutoff: null })).toHaveLength(0)
      expect(unseenHighAlerts([move('NVDA', '2026-12-03')], seen, { today: '2026-12-03', legacyCutoff: null })).toHaveLength(1)
    })

    it('the legacy cutoff is stored once, on first run, and never moves', () => {
      expect(readLegacyCutoff('2026-12-02')).toBe('2026-12-02')
      expect(readLegacyCutoff('2026-12-09')).toBe('2026-12-02')
    })

    it('formats the US market date', () => {
      expect(usMarketDate(new Date('2026-12-03T02:00:00Z'))).toBe('2026-12-02')
    })
  })

  describe('seen list housekeeping', () => {
    const mv = (symbol: string, d: string): PredictionAlert => ({
      symbol, timeframe: '1d', direction: 'UP', kind: 'session_move', change_percent: 4,
      confidence: null, expected_return: null, session_date: d, severity: 'high', message: '',
    })
    const day = (n: number) => new Date(Date.UTC(2026, 0, 1 + n)).toISOString().slice(0, 10)
    const stored = () => JSON.parse(window.localStorage.getItem(SEEN_ALERTS_KEY) ?? '[]') as string[]
    afterEach(() => vi.restoreAllMocks())

    it('prunes move keys older than 7 days', () => {
      const old = new Set(['A|1d|up|2026-01-01', 'B|1d|up|2026-01-12'])
      const next = markAlertsSeen(old, [mv('C', '2026-01-15')], '2026-01-15')
      expect(Array.from(next)).toEqual(['B|1d|up|2026-01-12', 'C|1d|up|2026-01-15'])
    })

    it('keeps a move key exactly 7 days old and drops one 8 days old', () => {
      // "within 7 days" is inclusive: a move from 2026-01-08 is still shown on 2026-01-15 (the
      // backend only emits the current/last session, so this is slack, not a visible window).
      const seen = new Set(['A|1d|up|2026-01-08', 'B|1d|up|2026-01-07'])
      const next = markAlertsSeen(seen, [mv('C', '2026-01-15')], '2026-01-15')
      expect(next.has('A|1d|up|2026-01-08')).toBe(true)
      expect(next.has('B|1d|up|2026-01-07')).toBe(false)
    })

    it('move keys never evict model keys', () => {
      const models = Array.from({ length: 100 }, (_, i) => `M${i}|7d|up`)
      let seen: Set<string> = new Set(models)
      for (let i = 0; i < 150; i++) seen = markAlertsSeen(seen, [mv(`S${i}`, day(i % 7))], day(6))
      expect(models.every((k) => seen.has(k))).toBe(true)
      expect(Array.from(seen).filter((k) => /\|\d{4}-\d{2}-\d{2}$/.test(k)).length).toBeLessThanOrEqual(100)
    })

    it('over the move cap the oldest-dated moves go first', () => {
      let seen: Set<string> = new Set()
      for (let i = 0; i < 110; i++) seen = markAlertsSeen(seen, [mv(`S${i}`, i < 10 ? '2026-01-10' : '2026-01-14')], '2026-01-14')
      expect(seen.size).toBe(100)
      expect(seen.has('S0|1d|up|2026-01-10')).toBe(false)
      expect(seen.has('S109|1d|up|2026-01-14')).toBe(true)
    })

    it('marking a key again refreshes its recency', () => {
      let seen: Set<string> = new Set(Array.from({ length: 100 }, (_, i) => `M${i}|7d|up`))
      seen = markAlertsSeen(seen, [{ ...alert('M0'), symbol: 'M0', timeframe: '7d' }], '2026-01-14')
      seen = markAlertsSeen(seen, [{ ...alert('NEW'), timeframe: '7d' }], '2026-01-14')
      expect(seen.has('M0|7d|up')).toBe(true)
      expect(seen.has('M1|7d|up')).toBe(false)
    })
  })

  describe('date and storage robustness', () => {
    afterEach(() => vi.restoreAllMocks())

    it('usMarketDate is the actual New York date', () => {
      expect(usMarketDate(new Date('2026-12-03T02:00:00Z'))).toBe('2026-12-02') // 21:00 EST, UTC already Dec 3
      expect(usMarketDate(new Date('2026-12-03T05:30:00Z'))).toBe('2026-12-03') // 00:30 EST
      expect(usMarketDate(new Date('2026-07-01T03:30:00Z'))).toBe('2026-06-30') // 23:30 EDT
      expect(usMarketDate(new Date('2026-07-01T04:00:00Z'))).toBe('2026-07-01') // 00:00 EDT
    })

    it('usMarketDate is always YYYY-MM-DD', () => {
      expect(usMarketDate(new Date('2026-12-02T15:00:00Z'))).toMatch(/^\d{4}-\d{2}-\d{2}$/)
      expect(usMarketDate(new Date(NaN))).toMatch(/^\d{4}-\d{2}-\d{2}$/)
    })

    it('readLegacyCutoff survives storage throwing on read and on write', () => {
      vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('denied') })
      expect(readLegacyCutoff('2026-12-02')).toBe('2026-12-02')
      vi.restoreAllMocks()
      vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('quota') })
      expect(readLegacyCutoff('2026-12-02')).toBe('2026-12-02')
    })

    it('ignores a corrupt stored cutoff and never writes an invalid one', () => {
      window.localStorage.setItem(LEGACY_CUTOFF_KEY, 'garbage')
      expect(readLegacyCutoff('2026-12-02')).toBe('2026-12-02')
      expect(window.localStorage.getItem(LEGACY_CUTOFF_KEY)).toBe('2026-12-02')
      window.localStorage.clear()
      expect(readLegacyCutoff('bad-date')).toMatch(/^\d{4}-\d{2}-\d{2}$/)
      expect(window.localStorage.getItem(LEGACY_CUTOFF_KEY)).toMatch(/^\d{4}-\d{2}-\d{2}$/)
    })

    it('markAlertsSeen still returns the set when the write fails', () => {
      vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('quota') })
      expect(markAlertsSeen(new Set(), [alert('NVDA')]).size).toBe(1)
    })
  })
})
