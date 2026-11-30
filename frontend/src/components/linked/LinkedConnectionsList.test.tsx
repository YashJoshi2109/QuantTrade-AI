import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('react-plaid-link', () => ({
  usePlaidLink: () => ({ open: vi.fn(), ready: true, error: null }),
}))

import LinkedConnectionsList from './LinkedConnectionsList'
import { DISCONNECT_CONFIRM, linkedApi, type LinkedConnection } from '@/lib/linked'

const conn = (over: Partial<LinkedConnection>): LinkedConnection => ({
  id: 'c1', provider: 'plaid', broker_slug: 'fidelity', institution_name: 'Fidelity', status: 'active',
  last_synced_at: null, history_ready: true, ...over,
})

function setup(rows: LinkedConnection[]) {
  vi.spyOn(linkedApi, 'connections').mockResolvedValue(rows)
  vi.spyOn(linkedApi, 'brokers').mockResolvedValue([])
  vi.spyOn(linkedApi, 'holdings').mockResolvedValue({ accounts: [], holdings: [], totals: { market_value: 0, cash_value: 0, by_type: {} } })
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><LinkedConnectionsList /></QueryClientProvider>)
}

beforeEach(() => {
  window.matchMedia = ((q: string) => ({
    matches: true, media: q, addEventListener: () => {}, removeEventListener: () => {},
    addListener: () => {}, removeListener: () => {}, onchange: null, dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
})
afterEach(() => { cleanup(); vi.restoreAllMocks(); window.sessionStorage.clear() })

describe('LinkedConnectionsList', () => {
  it('Fix connection calls link(slug, connectionId) and never exchange', async () => {
    const link = vi.spyOn(linkedApi, 'link').mockResolvedValue({ provider: 'plaid', link_token: 'tok', portal_url: null })
    const exchange = vi.spyOn(linkedApi, 'exchange')
    setup([conn({ status: 'login_required' })])
    fireEvent.click(await screen.findByRole('button', { name: /Fix connection for Fidelity/ }))
    await waitFor(() => expect(link).toHaveBeenCalledWith('fidelity', 'c1'))
    await screen.findByRole('button', { name: /Open Plaid/ })
    expect(exchange).not.toHaveBeenCalled()
  })

  it('shows Fix connection only for login_required or pending_disconnect', async () => {
    setup([conn({ id: 'a' }), conn({ id: 'b', status: 'pending_disconnect', institution_name: 'Schwab' })])
    await screen.findByText('Schwab')
    expect(screen.getAllByRole('button', { name: /Fix connection/ })).toHaveLength(1)
  })

  it('disconnect asks first with the exact copy, focuses the prompt, and removes only after confirming', async () => {
    const remove = vi.spyOn(linkedApi, 'remove').mockResolvedValue(undefined)
    setup([conn({})])
    const trigger = await screen.findByRole('button', { name: 'Disconnect Fidelity' })
    fireEvent.click(trigger)
    const dlg = await screen.findByRole('alertdialog')
    expect(dlg).toHaveTextContent(DISCONNECT_CONFIRM)
    await waitFor(() => expect(dlg).toHaveFocus())
    expect(remove).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(remove).not.toHaveBeenCalled()
    await waitFor(() => expect(trigger).toHaveFocus())
    fireEvent.click(trigger)
    fireEvent.click(await screen.findByRole('button', { name: 'Delete data and disconnect' }))
    await waitFor(() => expect(remove).toHaveBeenCalledWith('c1'))
  })
})
