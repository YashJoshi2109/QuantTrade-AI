import { beforeEach, describe, expect, it } from 'vitest'
import type { PredictionAlert } from '@/lib/api'
import { alertKey, markAlertsSeen, readLegacyCutoff, readSeenAlerts, SEEN_ALERTS_KEY, unseenHighAlerts, usMarketDate } from '@/lib/predictionAlertsSeen'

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
})
