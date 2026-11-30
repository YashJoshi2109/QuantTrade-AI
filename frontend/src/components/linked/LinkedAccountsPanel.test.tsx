import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('react-plaid-link', () => ({ usePlaidLink: () => ({ open: vi.fn(), ready: true, error: null }) }))
vi.mock('snaptrade-react', () => ({ SnapTradeReact: () => null }))

import LinkedAccountsPanel from './LinkedAccountsPanel'
import LinkedFeatureGate from './LinkedFeatureGate'
import { ApiError } from '@/lib/portfolio'
import { linkedApi, type LinkedConnection } from '@/lib/linked'

const empty = { accounts: [], holdings: [], totals: { market_value: 0, cash_value: 0, by_type: {} } }
const conn = (over: Partial<LinkedConnection>): LinkedConnection => ({
  id: 'c1', provider: 'plaid', broker_slug: 'other', institution_name: 'Tartan Bank', status: 'login_required',
  last_synced_at: null, history_ready: false, ...over,
})
const wrap = (ui: React.ReactNode) =>
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{ui}</QueryClientProvider>)

beforeEach(() => {
  window.matchMedia = ((q: string) => ({
    matches: true, media: q, addEventListener: () => {}, removeEventListener: () => {},
    addListener: () => {}, removeListener: () => {}, onchange: null, dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
  vi.spyOn(linkedApi, 'holdings').mockResolvedValue(empty)
})
afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('LinkedAccountsPanel', () => {
  it.each(['table', 'stacked'] as const)('with a connection but no holdings shows its status and a Settings link (%s)', async (layout) => {
    vi.spyOn(linkedApi, 'connections').mockResolvedValue([conn({})])
    wrap(<LinkedAccountsPanel layout={layout} />)
    expect(await screen.findByText('Tartan Bank')).toBeInTheDocument()
    expect(screen.getByText('Sign-in needed')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /Settings/ })).toHaveAttribute('href', '/settings#brokerage')
    expect(screen.queryByText(/No linked accounts yet/)).toBeNull()
  })

  it('with no connection offers to connect', async () => {
    vi.spyOn(linkedApi, 'connections').mockResolvedValue([])
    wrap(<LinkedAccountsPanel />)
    expect(await screen.findByText(/No linked accounts yet/)).toBeInTheDocument()
  })
})

describe('LinkedFeatureGate', () => {
  it('hides its children when the feature is off (404 without a code)', async () => {
    vi.spyOn(linkedApi, 'connections').mockRejectedValue(new ApiError('Not found', 404))
    wrap(<LinkedFeatureGate><p>Brokerage card</p></LinkedFeatureGate>)
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByText('Brokerage card')).toBeNull()
  })

  it('shows its children when the feature is on', async () => {
    vi.spyOn(linkedApi, 'connections').mockResolvedValue([])
    wrap(<LinkedFeatureGate><p>Brokerage card</p></LinkedFeatureGate>)
    expect(await screen.findByText('Brokerage card')).toBeInTheDocument()
  })
})
