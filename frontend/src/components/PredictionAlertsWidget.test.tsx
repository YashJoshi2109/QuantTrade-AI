import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { PredictionAlert } from '@/lib/api'

const alerts: { current: PredictionAlert[] } = { current: [] }
vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  fetchPredictionAlerts: vi.fn(async () => alerts.current),
}))
vi.mock('@/components/TickerLogo', () => ({ default: () => null }))
vi.mock('next/link', () => ({ default: ({ children, href }: { children: React.ReactNode; href: string }) => <a href={href}>{children}</a> }))

import PredictionAlertsWidget from '@/components/PredictionAlertsWidget'
import PredictionAlertCenter from '@/components/PredictionAlertCenter'

const move = (symbol: string, change: number, severity: PredictionAlert['severity'] = 'high'): PredictionAlert => ({
  symbol, timeframe: '1d', direction: change >= 0 ? 'UP' : 'DOWN', kind: 'session_move',
  change_percent: change, expected_return: null, confidence: null, session_date: '2026-12-02',
  severity, message: `${symbol} up ${Math.abs(change).toFixed(2)}% today (live quote)`,
})
const model: PredictionAlert = {
  symbol: 'MSFT', timeframe: '7d', direction: 'UP', kind: 'model', expected_return: 4.5, confidence: 0.85,
  severity: 'high', message: 'MSFT may rise (+4.50%) on 7d horizon (model)',
}
const wrap = (ui: React.ReactElement) => (
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{ui}</QueryClientProvider>
)
const BANNED = /conf|N\/A|expected|\bmay\b|predict|signal|forecast/i

describe('alerts surfaces with session moves', () => {
  beforeEach(() => window.localStorage.clear())

  it('widget reads as moves that happened, with no forecast wording', async () => {
    alerts.current = [move('NVDA', 3.1), move('AMD', -2.04, 'medium')]
    const { container } = render(wrap(<PredictionAlertsWidget />))
    await screen.findByText('NVDA up 3.1% today')
    expect(screen.getByText('Big moves today')).toBeInTheDocument()
    expect(screen.getByText('AMD down 2.0% today')).toBeInTheDocument()
    expect(container.textContent).not.toMatch(BANNED)
    // chip colour must not be red/green severity against direction
    expect(container.innerHTML).not.toMatch(/text-red-400 bg-red-500/)
  })

  it('widget keeps forecast presentation for model items', async () => {
    alerts.current = [model]
    const { container } = render(wrap(<PredictionAlertsWidget />))
    await screen.findByText(model.message)
    expect(screen.getByText('Signal alerts')).toBeInTheDocument()
    expect(container.textContent).toMatch(/85%/)
  })

  it('widget empty state is neutral', async () => {
    alerts.current = []
    render(wrap(<PredictionAlertsWidget />))
    await screen.findByText('Nothing to show right now.')
    expect(screen.getByText('Alerts')).toBeInTheDocument()
  })

  it('bell lists moves with no forecast wording and the same heading', async () => {
    alerts.current = [move('NVDA', 3.1)]
    const { container } = render(wrap(<PredictionAlertCenter />))
    const btn = await screen.findByRole('button', { name: /Big moves today/ })
    btn.click()
    await screen.findByText('NVDA up 3.1% today')
    expect(container.textContent).not.toMatch(BANNED)
    expect(container.innerHTML).not.toMatch(/bg-red-500\/15/)
  })
})
