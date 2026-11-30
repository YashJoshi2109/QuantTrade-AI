import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReactNode } from 'react'

const plaid = vi.hoisted(() => ({ config: null as null | Record<string, any>, open: vi.fn() }))
vi.mock('react-plaid-link', () => ({
  usePlaidLink: (config: Record<string, any>) => {
    plaid.config = config
    return { open: plaid.open, ready: true, error: null }
  },
}))

const st = vi.hoisted(() => ({ props: null as null | Record<string, any>, renders: 0 }))
vi.mock('snaptrade-react', () => ({
  SnapTradeReact: (props: Record<string, any>) => {
    st.props = props
    st.renders += 1
    return props.isOpen ? <div data-testid="snaptrade-portal" data-link={props.loginLink} /> : null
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
  st.props = null
  st.renders = 0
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
  await screen.findByRole('button', { name: /Continue to Plaid/ })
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
    expect(row).toHaveAttribute('aria-disabled', 'true')
    fireEvent.click(row)
    expect(consent).not.toHaveBeenCalled()
    expect(screen.queryByRole('checkbox')).toBeNull()
  })

  it('says an unknown-provider broker is not available yet, before asking for consent', async () => {
    vi.spyOn(linkedApi, 'brokers').mockResolvedValue([{ slug: 'ibkr', name: 'Interactive Brokers', provider: 'other' as never, status: 'available' }])
    const consent = vi.spyOn(linkedApi, 'consent')
    wrap(<ConnectFlow open onClose={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: /Interactive Brokers/ }))
    expect(await screen.findByText('This broker is not available yet.')).toBeInTheDocument()
    expect(consent).not.toHaveBeenCalled()
  })
})

const PORTAL = 'https://app.snaptrade.com/snapTrade/redeemToken?token=SESSION-SECRET'
const stBrokers: Broker[] = [{ slug: 'robinhood', name: 'Robinhood', provider: 'snaptrade', status: 'available' }]

async function toPortalStep() {
  vi.spyOn(linkedApi, 'brokers').mockResolvedValue(stBrokers)
  const consent = vi.spyOn(linkedApi, 'consent').mockResolvedValue(undefined)
  const link = vi.spyOn(linkedApi, 'link').mockResolvedValue({ provider: 'snaptrade', link_token: null, portal_url: PORTAL })
  wrap(<ConnectFlow open onClose={() => {}} />)
  fireEvent.click(await screen.findByRole('button', { name: /Robinhood/ }))
  const agree = await screen.findByRole('button', { name: 'Agree and Continue' })
  fireEvent.click(screen.getByRole('checkbox'))
  fireEvent.click(agree)
  await screen.findByTestId('snaptrade-portal')
  return { consent, link }
}

describe('ConnectFlow with SnapTrade', () => {
  it('names SnapTrade in the consent copy and records a snaptrade consent', async () => {
    vi.spyOn(linkedApi, 'brokers').mockResolvedValue(stBrokers)
    wrap(<ConnectFlow open onClose={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: /Robinhood/ }))
    expect(await screen.findByText(/uses SnapTrade, a third-party service/)).toBeInTheDocument()
    const { consent } = await toPortalStepFrom()
    expect(consent).toHaveBeenCalledWith('snaptrade', '2026-11-30')
  })

  it('opens the portal with the server URL and keeps it out of storage', async () => {
    const { link } = await toPortalStep()
    expect(link).toHaveBeenCalledWith('robinhood', undefined)
    expect(st.props?.loginLink).toBe(PORTAL)
    expect(st.props?.isOpen).toBe(true)
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain('SESSION-SECRET')
    expect(JSON.stringify({ ...window.localStorage })).not.toContain('SESSION-SECRET')
  })

  it('completes with only the authorization id and broker on SUCCESS, then shows done', async () => {
    await toPortalStep()
    const complete = vi.spyOn(linkedApi, 'snaptradeComplete').mockResolvedValue({ connection_id: 'c9' })
    await act(async () => { await st.props!.onSuccess('auth-123') })
    expect(complete).toHaveBeenCalledWith({ authorization_id: 'auth-123', broker_slug: 'robinhood' })
    expect(await screen.findByText(/Connected/)).toBeInTheDocument()
  })

  it('ignores the exit event that follows a success', async () => {
    await toPortalStep()
    vi.spyOn(linkedApi, 'snaptradeComplete').mockResolvedValue({ connection_id: 'c9' })
    await act(async () => { await st.props!.onSuccess('auth-123') })
    act(() => st.props!.onExit())
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('does not complete when the portal reports no authorization id', async () => {
    await toPortalStep()
    const complete = vi.spyOn(linkedApi, 'snaptradeComplete')
    await act(async () => { await st.props!.onSuccess('SUCCESS') })
    expect(complete).not.toHaveBeenCalled()
    expect(await screen.findByRole('alert')).toHaveTextContent(/could not connect/i)
  })

  it('maps a complete error code to a plain sentence', async () => {
    await toPortalStep()
    vi.spyOn(linkedApi, 'snaptradeComplete').mockRejectedValue(Object.assign(new ApiError('x', 409), { code: 'already_linked' }))
    await act(async () => { await st.props!.onSuccess('auth-123') })
    expect(await screen.findByRole('alert')).toHaveTextContent('This broker is already linked.')
  })

  it('shows a retry message on ERROR and fetches a fresh portal URL on Try again', async () => {
    const { link } = await toPortalStep()
    act(() => st.props!.onError({ statusCode: '500', detail: 'x' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(/could not connect/i)
    link.mockResolvedValue({ provider: 'snaptrade', link_token: null, portal_url: PORTAL + '2' })
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(link).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(st.props?.loginLink).toBe(PORTAL + '2'))
    expect(screen.getByTestId('snaptrade-portal')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('shows a retry message when the portal is closed or abandoned', async () => {
    await toPortalStep()
    act(() => st.props!.onExit())
    expect(await screen.findByRole('alert')).toHaveTextContent(/closed before the connection finished/i)
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument()
  })
})

async function toPortalStepFrom() {
  const consent = vi.spyOn(linkedApi, 'consent').mockResolvedValue(undefined)
  vi.spyOn(linkedApi, 'link').mockResolvedValue({ provider: 'snaptrade', link_token: null, portal_url: PORTAL })
  fireEvent.click(screen.getByRole('checkbox'))
  fireEvent.click(screen.getByRole('button', { name: 'Agree and Continue' }))
  await screen.findByTestId('snaptrade-portal')
  return { consent }
}
