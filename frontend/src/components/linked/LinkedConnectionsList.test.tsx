import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const plaid = vi.hoisted(() => ({ config: null as null | Record<string, any> }))
vi.mock('react-plaid-link', () => ({
  usePlaidLink: (config: Record<string, any>) => {
    plaid.config = config
    return { open: vi.fn(), ready: true, error: null }
  },
}))

import LinkedConnectionsList from './LinkedConnectionsList'
import { DISCONNECT_CONFIRM, LinkedApiError, linkedApi, type LinkedConnection } from '@/lib/linked'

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
    fireEvent.click(await screen.findByRole('button', { name: /Fix connection Fidelity/ }))
    await waitFor(() => expect(link).toHaveBeenCalledWith('fidelity', 'c1'))
    await screen.findByRole('button', { name: /Continue to Plaid/ })
    expect(exchange).not.toHaveBeenCalled()
  })

  it.each([['other'], [null]])('Fix connection works for a connection stored with slug %s', async (slug) => {
    const link = vi.spyOn(linkedApi, 'link').mockResolvedValue({ provider: 'plaid', link_token: 'tok', portal_url: null })
    setup([conn({ status: 'login_required', broker_slug: slug, institution_name: 'Tartan Bank' })])
    fireEvent.click(await screen.findByRole('button', { name: /Fix connection Tartan Bank/ }))
    await waitFor(() => expect(link).toHaveBeenCalledWith(slug, 'c1'))
    await screen.findByRole('button', { name: /Continue to Plaid/ })
  })

  it('Fix connection without a slug can still pass consent and get a token', async () => {
    const link = vi.spyOn(linkedApi, 'link')
      .mockRejectedValueOnce(new LinkedApiError('x', 428, 'consent_required'))
      .mockResolvedValue({ provider: 'plaid', link_token: 'tok', portal_url: null })
    vi.spyOn(linkedApi, 'consent').mockResolvedValue(undefined)
    setup([conn({ status: 'login_required', broker_slug: null, institution_name: 'Tartan Bank' })])
    fireEvent.click(await screen.findByRole('button', { name: /Fix connection Tartan Bank/ }))
    fireEvent.click(await screen.findByRole('checkbox'))
    fireEvent.click(screen.getByRole('button', { name: 'Agree and Continue' }))
    await screen.findByRole('button', { name: /Continue to Plaid/ })
    expect(link).toHaveBeenLastCalledWith(null, 'c1')
  })

  it('a repair whose sync fails says so instead of "restored"', async () => {
    vi.spyOn(linkedApi, 'link').mockResolvedValue({ provider: 'plaid', link_token: 'tok', portal_url: null })
    const sync = vi.spyOn(linkedApi, 'sync').mockResolvedValue({ holdings: 0, transactions: 0, status: 'login_required' })
    setup([conn({ status: 'login_required' })])
    fireEvent.click(await screen.findByRole('button', { name: /Fix connection Fidelity/ }))
    await screen.findByRole('button', { name: /Continue to Plaid/ })
    await act(async () => { await plaid.config!.onSuccess('public-x', {}) })
    await waitFor(() => expect(sync).toHaveBeenCalledWith('c1'))
    expect(await screen.findByText(/still needs you to sign in/)).toBeInTheDocument()
    expect(screen.queryByText('Connection restored.')).toBeNull()
  })

  it('shows Fix connection only for login_required or pending_disconnect', async () => {
    setup([conn({ id: 'a' }), conn({ id: 'b', status: 'pending_disconnect', institution_name: 'Schwab' })])
    await screen.findAllByText('Schwab')
    expect(screen.getAllByRole('button', { name: /Fix connection/ })).toHaveLength(1)
  })

  it('disconnect asks first with the exact copy, focuses the prompt, and removes only after confirming', async () => {
    const remove = vi.spyOn(linkedApi, 'remove').mockResolvedValue(undefined)
    setup([conn({})])
    const trigger = await screen.findByRole('button', { name: 'Disconnect Fidelity' })
    fireEvent.click(trigger)
    const dlg = await screen.findByRole('alertdialog')
    expect(dlg).toHaveTextContent(DISCONNECT_CONFIRM)
    await waitFor(() => expect(screen.getByRole('button', { name: 'Cancel' })).toHaveFocus())
    expect(remove).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(remove).not.toHaveBeenCalled()
    await waitFor(() => expect(trigger).toHaveFocus())
    fireEvent.click(trigger)
    fireEvent.click(await screen.findByRole('button', { name: 'Delete data and disconnect' }))
    await waitFor(() => expect(remove).toHaveBeenCalledWith('c1'))
  })

  it('button names contain their visible text and add the institution (WCAG 2.5.3)', async () => {
    setup([conn({ status: 'login_required' })])
    expect(await screen.findByRole('button', { name: 'Sync now Fidelity' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Fix connection Fidelity' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Disconnect Fidelity' })).toBeInTheDocument()
    for (const b of screen.getAllByRole('button')) expect(b).not.toHaveAttribute('aria-label')
  })

  it('keeps the Syncing state in the name, shows a per-row result and announces it', async () => {
    let release: (v: any) => void = () => {}
    vi.spyOn(linkedApi, 'sync').mockReturnValue(new Promise((r) => { release = r }))
    setup([conn({})])
    fireEvent.click(await screen.findByRole('button', { name: 'Sync now Fidelity' }))
    expect(await screen.findByRole('button', { name: 'Syncing… Fidelity' })).toBeDisabled()
    await act(async () => { release({ holdings: 1, transactions: 0, status: 'active' }) })
    expect((await screen.findAllByText('Synced Fidelity.')).length).toBe(2)
    expect(screen.getAllByRole('status').some((n) => n.textContent === 'Synced Fidelity.')).toBe(true)
  })

  it('shows a sync error next to its own row', async () => {
    vi.spyOn(linkedApi, 'sync').mockRejectedValue(new LinkedApiError('x', 429, 'rate_limited'))
    setup([conn({}), conn({ id: 'c2', institution_name: 'Schwab' })])
    fireEvent.click((await screen.findAllByRole('button', { name: 'Sync now Schwab' }))[0])
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('synced recently')
    expect(alert.closest('li')).toHaveTextContent('Schwab')
    expect(alert.closest('li')).not.toHaveTextContent('Fidelity')
  })

  it('shows the last sync with its time', async () => {
    setup([conn({ last_synced_at: '2026-11-30T14:15:00' })])
    expect(await screen.findByText(/Last synced Nov 30, 2026,? 2:15\s?PM/)).toBeInTheDocument()
  })

  it('an unknown status reads "Needs attention", never the raw enum', async () => {
    setup([conn({ status: 'weird_state' })])
    expect(await screen.findByText('Needs attention')).toBeInTheDocument()
    expect(document.body.textContent).not.toContain('weird_state')
  })

  it('the disconnect prompt is described by its consequence copy, Escape closes it, and success is announced', async () => {
    vi.spyOn(linkedApi, 'remove').mockResolvedValue(undefined)
    setup([conn({})])
    const trigger = await screen.findByRole('button', { name: 'Disconnect Fidelity' })
    fireEvent.click(trigger)
    const dlg = await screen.findByRole('alertdialog')
    expect(dlg).toHaveAccessibleDescription(DISCONNECT_CONFIRM)
    fireEvent.keyDown(screen.getByRole('button', { name: 'Cancel' }), { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    await waitFor(() => expect(trigger).toHaveFocus())
    fireEvent.click(trigger)
    fireEvent.click(await screen.findByRole('button', { name: 'Delete data and disconnect' }))
    await waitFor(() => expect(screen.getAllByRole('status').some((n) => n.textContent === 'Disconnected Fidelity.')).toBe(true))
  })

  it('announces loading through an always-mounted status region', () => {
    vi.spyOn(linkedApi, 'connections').mockReturnValue(new Promise(() => {}))
    render(<QueryClientProvider client={new QueryClient()}><LinkedConnectionsList /></QueryClientProvider>)
    expect(screen.getByRole('status')).toHaveTextContent('Loading connections')
  })
})
