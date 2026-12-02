import { describe, expect, it } from 'vitest'
import type { PredictionAlert } from '@/lib/api'
import { alertBadgeLabel, alertChipClass, alertSummary, alertsHeading, alertsEmptyText, isSessionMove, moveText } from '@/lib/predictionAlertCopy'

const move = (symbol: string, change: number): PredictionAlert => ({
  symbol,
  timeframe: '1d',
  direction: change >= 0 ? 'UP' : 'DOWN',
  kind: 'session_move',
  change_percent: change,
  expected_return: null,
  confidence: null,
  severity: 'high',
  message: `${symbol} up today`,
})
const model: PredictionAlert = {
  symbol: 'NVDA',
  timeframe: '7d',
  direction: 'UP',
  kind: 'model',
  expected_return: 4.5,
  confidence: 0.85,
  severity: 'high',
  message: 'NVDA may rise (+4.50%) on 7d horizon (model)',
}

describe('prediction alert copy', () => {
  it('describes a session move as something that happened, with no forecast wording', () => {
    expect(alertSummary(move('NVDA', 3.1))).toBe('up 3.1% today')
    expect(alertSummary(move('AMD', -2.04))).toBe('down 2.0% today')
    const text = [alertSummary(move('NVDA', 3.1)), alertsHeading([move('NVDA', 3.1)]), alertsEmptyText(), alertBadgeLabel(move('NVDA', 3.1))].join(' ').toLowerCase()
    for (const banned of ['confidence', 'conf', 'expected', 'may ', 'predict', 'signal', 'forecast']) {
      expect(text).not.toContain(banned)
    }
  })

  it('titles the section truthfully', () => {
    expect(alertsHeading([move('NVDA', 3)])).toBe('Big moves today')
    expect(alertsHeading([])).toBe('Alerts')
    expect(alertsEmptyText()).toBe('Nothing to show right now.')
    expect(alertsHeading([model])).toBe('Signal alerts')
    expect(alertsHeading([model, move('AMD', 3)])).toBe('Alerts')
  })

  it('does not colour a move good or bad against its direction', () => {
    for (const sev of ['high', 'medium', 'low'] as const) {
      const cls = alertChipClass({ ...move('NVDA', 4), severity: sev })
      expect(cls).not.toMatch(/red|emerald|green|amber|yellow/)
    }
    expect(alertChipClass(model)).toMatch(/red/)
  })

  it('keeps model alerts as forecasts', () => {
    expect(isSessionMove(model)).toBe(false)
    expect(alertSummary(model)).toBe(model.message)
  })

  it('treats a legacy payload without kind and without confidence as a model alert only if it has confidence', () => {
    expect(isSessionMove({ ...model, kind: undefined, confidence: 0.7 })).toBe(false)
    expect(isSessionMove({ kind: undefined, confidence: undefined })).toBe(true)
  })

  it('formats the move figure with a sign', () => {
    expect(moveText(move('NVDA', 3.14))).toBe('+3.1%')
    expect(moveText(move('AMD', -2))).toBe('-2.0%')
  })
})
