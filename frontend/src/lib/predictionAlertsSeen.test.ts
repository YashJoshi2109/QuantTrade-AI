import { beforeEach, describe, expect, it } from 'vitest'
import type { PredictionAlert } from '@/lib/api'
import { alertKey, markAlertsSeen, readSeenAlerts, SEEN_ALERTS_KEY, unseenHighAlerts } from '@/lib/predictionAlertsSeen'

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
})
