import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

const data = {
  universe: 727, latest_session: '2026-12-01',
  buckets: { latest_session: 115, previous_session: 95, '3_to_10_days': 152, '10_plus_days': 363, none: 2 },
  by_source: { 'public.com': { latest_session: 110, previous_session: 95, '3_to_10_days': 152, '10_plus_days': 361, none: 0 },
    yahoo_direct: { latest_session: 5, previous_session: 0, '3_to_10_days': 0, '10_plus_days': 2, none: 0 } },
  worst: [{ symbol: 'BKH', bucket: '10_plus_days', source: 'yahoo_direct', print_time: '2026-11-13T21:00:00+00:00', session_source: 'fetch_time', contradicted: true,
    extended_print_time: '2026-11-23T06:51:00+00:00', extended_age_days: 9.9,
    age_days: 18.3, row_fetched_at: new Date().toISOString(), attempts: 4, last_attempt_at: null }],
  attribution: { provider_print: 20, verified_reference: 300, fetch_time: 300, unknown: 107 }, contradicted: 4,
  worst_total: 612, dead: ['BKH'], dead_total: 1,
}

vi.mock('@/components/admin/AdminUI', async (orig) => ({
  ...(await orig<typeof import('@/components/admin/AdminUI')>()),
  useAdminQuery: () => ({ data, error: null }),
}))

import { QuoteFreshnessCard } from '@/components/admin/JobsPanel'

afterEach(cleanup)

describe('QuoteFreshnessCard', () => {
  it('shows the print-time buckets, sources, the worst symbols and the dead ones by name', () => {
    render(<QuoteFreshnessCard />)
    expect(screen.getByText('Stock quote freshness')).toBeTruthy()
    expect(screen.getByText('115')).toBeTruthy()          // latest session
    expect(screen.getByText('363')).toBeTruthy()          // 10+ days
    expect(screen.getByText('public.com')).toBeTruthy()
    expect(screen.getAllByText('BKH').length).toBeGreaterThan(0)
    expect(screen.getByText(/verified against a held close 300/)).toBeTruthy()
    expect(screen.getByText(/2026-11-23 06:51 \(9.9 d old\)/)).toBeTruthy()
    expect(screen.getByText(/Showing 1 of 612 tickers without a latest-session price/)).toBeTruthy()
    expect(screen.getByText(/Excluded from market coverage as dead \(1;/)).toBeTruthy()
  })
})
