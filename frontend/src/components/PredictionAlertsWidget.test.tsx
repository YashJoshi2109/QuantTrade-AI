import { cleanup, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PredictionAlert } from '@/lib/api'

const alerts: { current: PredictionAlert[] } = { current: [] }
const gate: { p: Promise<void> } = { p: Promise.resolve() }
vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  fetchPredictionAlerts: vi.fn(async () => {
    await gate.p
    return alerts.current
  }),
}))
vi.mock('@/components/TickerLogo', () => ({ default: () => null }))
vi.mock('next/link', () => ({ default: ({ children, href }: { children: React.ReactNode; href: string }) => <a href={href}>{children}</a> }))

import PredictionAlertsWidget from '@/components/PredictionAlertsWidget'
import PredictionAlertCenter from '@/components/PredictionAlertCenter'

const move = (symbol: string, change: number, severity: PredictionAlert['severity'] = 'high'): PredictionAlert => ({
  symbol, timeframe: '1d', direction: change >= 0 ? 'UP' : 'DOWN', kind: 'session_move',
  change_percent: change, expected_return: null, confidence: null, session_date: '2026-12-02', session_live: true,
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
  beforeEach(() => {
    window.localStorage.clear()
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-02T17:00:00Z'))
  })
  afterEach(() => {
    gate.p = Promise.resolve()
    cleanup()
    vi.useRealTimers()
  })

  it('widget reads as moves that happened, with no forecast wording', async () => {
    alerts.current = [move('NVDA', 3.1), move('AMD', -2.04, 'medium')]
    const { container } = render(wrap(<PredictionAlertsWidget />))
    await screen.findByText('NVDA up 3.1% today')
    expect(screen.getByText('Big moves today')).toBeInTheDocument()
    expect(screen.getByText('AMD down 2.0% today')).toBeInTheDocument()
    expect(container.textContent).not.toMatch(BANNED)
    expect(container.textContent).toMatch(/LIVE QUOTES/)
    expect(container.querySelector('svg.lucide-activity')).not.toBeNull()
    expect(container.querySelector('svg.lucide-target')).toBeNull()
    // size chips are neutral: no red/amber/yellow/green severity class on any chip
    const chips = Array.from(container.querySelectorAll('span')).filter((e) => /^(LARGE|NOTABLE|SMALL)$/.test(e.textContent ?? ''))
    expect(chips).toHaveLength(2)
    for (const c of chips) expect(c.className).not.toMatch(/red|amber|yellow|green|emerald/)
  })

  it('mixed list: generic title, forecast icon and LIVE chip, confidence only on the model row', async () => {
    alerts.current = [model, move('NVDA', 3.1)]
    const { container } = render(wrap(<PredictionAlertsWidget />))
    await screen.findByText('NVDA up 3.1% today')
    expect(screen.getByText('Alerts')).toBeInTheDocument()
    expect(container.querySelector('svg.lucide-target')).not.toBeNull()
    expect(screen.getByText('LIVE')).toBeInTheDocument()
    expect(container.textContent).not.toMatch(/LIVE QUOTES/)
    expect(container.textContent?.match(/conf/g)).toHaveLength(1)
  })

  it('header describes the rows shown: a model item filtered out by contextSymbols leaves a moves-only header', async () => {
    alerts.current = [model, move('NVDA', 3.1)]
    const { container } = render(wrap(<PredictionAlertsWidget contextSymbols={new Set(['NVDA'])} />))
    await screen.findByText('NVDA up 3.1% today')
    expect(container.querySelector('svg.lucide-target')).toBeNull()
    expect(container.querySelector('svg.lucide-activity')).not.toBeNull()
    expect(container.textContent).toMatch(/LIVE QUOTES/)
    expect(container.textContent).not.toMatch(/conf|signal/i)
    expect(screen.getByText('Alerts')).toBeInTheDocument() // generic, true for any subset
  })

  it('header follows rows cut by the 6-row limit', async () => {
    alerts.current = [
      ...Array.from({ length: 6 }, (_, i) => move(`M${i}`, 3 + i)),
      model,
    ]
    const { container } = render(wrap(<PredictionAlertsWidget />))
    await screen.findByText('M0 up 3.0% today')
    expect(container.querySelector('svg.lucide-target')).toBeNull()
    expect(container.textContent).not.toMatch(/conf/)
  })

  it('shows a neutral header with no chip while loading', () => {
    alerts.current = [move('NVDA', 3.1)]
    const { container } = render(wrap(<PredictionAlertsWidget />))
    expect(screen.getByText('Alerts')).toBeInTheDocument()
    expect(container.textContent).not.toMatch(/LIVE/)
    expect(container.querySelector('svg.lucide-target')).toBeNull()
  })

  it('widget and bell show the same heading on the same data', async () => {
    for (const data of [[move('NVDA', 3.1)], [model], [model, move('NVDA', 3.1)], []]) {
      alerts.current = data
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const { container, unmount } = render(
        <QueryClientProvider client={client}>
          <PredictionAlertsWidget />
          <PredictionAlertCenter />
        </QueryClientProvider>
      )
      await screen.findByRole('button', { name: /./ })
      await new Promise((r) => setTimeout(r, 20))
      const widgetHeading = container.querySelector('h3')!.textContent
      const bell = screen.getByRole('button', { name: /./ })
      expect(bell.getAttribute('aria-label')!.startsWith(widgetHeading!)).toBe(true)
      unmount()
    }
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
    const chip = Array.from(container.querySelectorAll('span')).find((e) => /^large$/i.test(e.textContent ?? ''))!
    expect(chip.className).not.toMatch(/red|amber|yellow|green|emerald/)
  })

  it('data arriving after the New York date changed reads "last session" on both surfaces', async () => {
    let release!: () => void
    gate.p = new Promise<void>((r) => (release = r))
    alerts.current = [move('NVDA', 3.1)] // session_date 2026-12-02
    const { container } = render(
      wrap(
        <>
          <PredictionAlertsWidget />
          <PredictionAlertCenter />
        </>
      )
    )
    vi.setSystemTime(new Date('2026-12-03T15:00:00Z')) // midnight ET passed while the tab was open
    release()
    await screen.findByText('NVDA up 3.1% on Wed, Dec 2')
    expect(container.querySelector('h3')!.textContent).toBe('Big moves, last session')
    const bell = screen.getByRole('button', { name: /Big moves, last session/ })
    bell.click()
    await screen.findAllByText('NVDA up 3.1% on Wed, Dec 2')
    expect(container.textContent).not.toMatch(/today/i)
  })

  describe('after the close / on a later day', () => {
    const closed = (symbol: string, change: number): PredictionAlert => ({
      ...move(symbol, change), session_date: '2026-12-04', session_live: false,
      message: `${symbol} up on Fri, Dec 4 (at the close)`,
    })

    beforeEach(() => vi.setSystemTime(new Date('2026-12-05T17:00:00Z'))) // Saturday

    it('widget names the session, drops "today" and the LIVE chip', async () => {
      alerts.current = [closed('NVDA', 3.1)]
      const { container } = render(wrap(<PredictionAlertsWidget />))
      await screen.findByText('NVDA up 3.1% on Fri, Dec 4')
      expect(screen.getByText('Big moves, last session')).toBeInTheDocument()
      expect(container.textContent).not.toMatch(/today|LIVE/i)
      expect(container.textContent).not.toMatch(BANNED)
    })

    it('bell shows the same heading and wording', async () => {
      alerts.current = [closed('NVDA', 3.1)]
      const { container } = render(wrap(<PredictionAlertCenter />))
      const btn = await screen.findByRole('button', { name: /Big moves, last session/ })
      btn.click()
      await screen.findByText('NVDA up 3.1% on Fri, Dec 4')
      expect(container.textContent).not.toMatch(/today/i)
    })

    it('widget and bell agree on both states', async () => {
      for (const [data, heading] of [[[closed('NVDA', 3.1)], 'Big moves, last session'], [[move('NVDA', 3.1)], 'Big moves, last session']] as const) {
        alerts.current = [...data]
        const { container, unmount } = render(
          <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
            <PredictionAlertsWidget />
            <PredictionAlertCenter />
          </QueryClientProvider>
        )
        await new Promise((r) => setTimeout(r, 20))
        expect(container.querySelector('h3')!.textContent).toBe(heading)
        expect(screen.getByRole('button', { name: /./ }).getAttribute('aria-label')!.startsWith(heading)).toBe(true)
        unmount()
      }
    })
  })
})
