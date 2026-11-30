import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReactNode } from 'react'

const plaid = vi.hoisted(() => ({ config: null as null | Record<string, any>, open: vi.fn() }))
vi.mock('react-plaid-link', () => ({
  usePlaidLink: (config: Record<string, any>) => {
    plaid.config = config
    return { open: plaid.open, ready: true, error: null }
  },
}))

import ConnectFlow from './ConnectFlow'
import { ApiError } from '@/lib/portfolio'
import { linkedApi, type Broker } from '@/lib/linked'

const brokers: Broker[] = [
  { slug: 'fidelity', name: 'Fidelity', provider: 'plaid', status: 'available' },
  { slug: 'zions', name: 'Zions', provider: null, status: 'waitlist' },
]

function wrap(ui: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>)
}

beforeEach(() => {
  plaid.config = null
  plaid.open.mockReset()
  window.matchMedia = ((q: string) => ({
    matches: true, media: q, addEventListener: () => {}, removeEventListener: () => {},
    addListener: () => {}, removeListener: () => {}, onchange: null, dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
  vi.spyOn(linkedApi, 'brokers').mockResolvedValue(brokers)
  vi.spyOn(linkedApi, 'holdings').mockResolvedValue({ accounts: [], holdings: [], totals: { market_value: 0, cash_value: 0, by_type: {} } })
  vi.spyOn(linkedApi, 'connections').mockResolvedValue([])
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  window.sessionStorage.clear()
})

async function toPlaidStep() {
  const consent = vi.spyOn(linkedApi, 'consent').mockResolvedValue(undefined)
  const link = vi.spyOn(linkedApi, 'link').mockResolvedValue({ provider: 'plaid', link_token: 'link-sandbox-1', portal_url: null })
  wrap(<ConnectFlow open onClose={() => {}} />)
  fireEvent.click(await screen.findByRole('button', { name: /Fidelity/ }))
  const agree = await screen.findByRole('button', { name: 'Agree and Continue' })
  fireEvent.click(screen.getByRole('checkbox'))
  fireEvent.click(agree)
  await screen.findByRole('button', { name: /Open Plaid/ })
  return { consent, link }
}

describe('ConnectFlow', () => {
  it('gates consent: checkbox starts unchecked and the button is disabled until checked', async () => {
    wrap(<ConnectFlow open onClose={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: /Fidelity/ }))
    const box = await screen.findByRole('checkbox')
    const agree = screen.getByRole('button', { name: 'Agree and Continue' })
    expect(box).not.toBeChecked()
    expect(agree).toBeDisabled()
    fireEvent.click(box)
    expect(agree).toBeEnabled()
    expect(screen.getByText(/cannot place trades or move money/)).toBeInTheDocument()
  })

  it('records consent, fetches a link token and keeps it for the OAuth return', async () => {
    const { consent, link } = await toPlaidStep()
    expect(consent).toHaveBeenCalledWith('plaid', '2026-11-30')
    expect(link).toHaveBeenCalledWith('fidelity', undefined)
    expect(window.sessionStorage.getItem('qt.linked.linkToken')).toBe('link-sandbox-1')
    expect(plaid.config?.token).toBe('link-sandbox-1')
  })

  it('posts exchange with the institution from Plaid metadata, no secrets', async () => {
    await toPlaidStep()
    const exchange = vi.spyOn(linkedApi, 'exchange').mockResolvedValue({ connection_id: 'c1' })
    await plaid.config!.onSuccess('public-sandbox-xyz', { institution: { institution_id: 'ins_9', name: 'Fidelity' } })
    await waitFor(() => expect(exchange).toHaveBeenCalledTimes(1))
    expect(exchange).toHaveBeenCalledWith({
      public_token: 'public-sandbox-xyz', institution_id: 'ins_9', institution_name: 'Fidelity', broker_slug: 'fidelity',
    })
    expect(await screen.findByText(/Connected/)).toBeInTheDocument()
  })

  it('shows an error and does not call exchange when public_token is null', async () => {
    await toPlaidStep()
    const exchange = vi.spyOn(linkedApi, 'exchange')
    plaid.config!.onSuccess(null, { institution: { institution_id: 'ins_9', name: 'Fidelity' } })
    expect(await screen.findByRole('alert')).toHaveTextContent(/did not return/i)
    expect(exchange).not.toHaveBeenCalled()
  })

  it('maps an exchange error code to a plain sentence', async () => {
    await toPlaidStep()
    vi.spyOn(linkedApi, 'exchange').mockRejectedValue(Object.assign(new ApiError('x', 409), { code: 'already_linked' }))
    plaid.config!.onSuccess('pt', { institution: { institution_id: 'ins_9', name: 'Fidelity' } })
    expect(await screen.findByRole('alert')).toHaveTextContent('This broker is already linked. Use Fix connection if it stopped syncing.')
  })

  it('refetches the link token on INVALID_LINK_TOKEN', async () => {
    const { link } = await toPlaidStep()
    link.mockResolvedValue({ provider: 'plaid', link_token: 'link-sandbox-2', portal_url: null })
    plaid.config!.onExit({ error_code: 'INVALID_LINK_TOKEN' }, {})
    await waitFor(() => expect(link).toHaveBeenCalledTimes(2))
  })

  it('cannot pick a waitlist broker', async () => {
    const consent = vi.spyOn(linkedApi, 'consent')
    wrap(<ConnectFlow open onClose={() => {}} />)
    const row = await screen.findByRole('button', { name: /Zions/ })
    expect(row).toBeDisabled()
    fireEvent.click(row)
    expect(consent).not.toHaveBeenCalled()
    expect(screen.queryByRole('checkbox')).toBeNull()
  })

  it('says a non-Plaid broker is not available yet, before asking for consent', async () => {
    vi.spyOn(linkedApi, 'brokers').mockResolvedValue([{ slug: 'ibkr', name: 'Interactive Brokers', provider: 'snaptrade', status: 'available' }])
    const consent = vi.spyOn(linkedApi, 'consent')
    wrap(<ConnectFlow open onClose={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: /Interactive Brokers/ }))
    expect(await screen.findByText('This broker is not available yet.')).toBeInTheDocument()
    expect(consent).not.toHaveBeenCalled()
  })
})
