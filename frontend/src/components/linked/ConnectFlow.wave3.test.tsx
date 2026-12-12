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
vi.mock('snaptrade-react', () => ({ SnapTradeReact: () => null }))

import ConnectFlow, { LOCK_RELEASE_MS } from './ConnectFlow'
import { LinkedApiError, linkedApi, type Broker } from '@/lib/linked'

const brokers: Broker[] = [{ slug: 'fidelity', name: 'Fidelity', provider: 'plaid', status: 'available' }]
const empty = { accounts: [], holdings: [], totals: { market_value: 0, cash_value: 0, by_type: {} } }

function wrap(ui: ReactNode) {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{ui}</QueryClientProvider>)
}
beforeEach(() => {
  window.matchMedia = ((q: string) => ({
    matches: true, media: q, addEventListener: () => {}, removeEventListener: () => {},
    addListener: () => {}, removeListener: () => {}, onchange: null, dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
  vi.spyOn(HTMLElement.prototype, 'offsetParent', 'get').mockImplementation(function (this: HTMLElement) { return this.parentElement })
  vi.spyOn(linkedApi, 'brokers').mockResolvedValue(brokers)
  vi.spyOn(linkedApi, 'holdings').mockResolvedValue(empty)
  vi.spyOn(linkedApi, 'connections').mockResolvedValue([])
  plaid.config = null
})
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.useRealTimers(); vi.unstubAllGlobals(); window.sessionStorage.clear() })

async function toConsentChecked(onClose = vi.fn()) {
  wrap(<ConnectFlow open onClose={onClose} />)
  fireEvent.click(await screen.findByRole('button', { name: /Fidelity/ }))
  fireEvent.click(await screen.findByRole('checkbox'))
  return onClose
}
async function toPlaid() {
  vi.spyOn(linkedApi, 'consent').mockResolvedValue(undefined)
  const link = vi.spyOn(linkedApi, 'link').mockResolvedValue({ provider: 'plaid', link_token: 'tok-1', portal_url: null })
  await toConsentChecked()
  fireEvent.click(screen.getByRole('button', { name: 'Agree and Continue' }))
  await screen.findByRole('button', { name: 'Continue to Plaid' })
  return link
}

describe('a hung request cannot trap the person', () => {
  it('a never-settling consent times out, unlocks the flow and shows the message', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    vi.unstubAllGlobals()
    vi.stubGlobal('fetch', vi.fn((_u: string, init: RequestInit) => new Promise((_r, rej) => {
      init.signal?.addEventListener('abort', () => rej(Object.assign(new Error('aborted'), { name: 'AbortError' })))
    })))
    await toConsentChecked()
    fireEvent.click(screen.getByRole('button', { name: 'Agree and Continue' }))
    expect(await screen.findByRole('button', { name: 'Connecting…' })).toBeDisabled()
    await act(async () => { await vi.advanceTimersByTimeAsync(30_500) })
    expect(await screen.findByRole('alert')).toHaveTextContent('This is taking longer than expected.')
    expect(screen.getByRole('button', { name: 'Agree and Continue' })).toBeEnabled()
  })

  it('Close is inert while locked at 2 s and works at 11 s; Escape too', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    vi.spyOn(linkedApi, 'consent').mockReturnValue(new Promise(() => {}))
    const onClose = await toConsentChecked()
    fireEvent.click(screen.getByRole('button', { name: 'Agree and Continue' }))
    await screen.findByRole('button', { name: 'Connecting…' })
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000) })
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(onClose).not.toHaveBeenCalled()
    await act(async () => { await vi.advanceTimersByTimeAsync(LOCK_RELEASE_MS + 1_000) })
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))
    expect(onClose).toHaveBeenCalledTimes(2)
  })
})

describe('closing Plaid is a note, not an error', () => {
  it('is a polite status in neutral text, never an alert', async () => {
    await toPlaid()
    act(() => plaid.config!.onExit(null, {}))
    const note = await screen.findByText('Plaid closed before you finished. Open it again when you are ready.')
    expect(note).toHaveAttribute('role', 'status')
    expect(note.className).not.toMatch(/red/)
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('a real Plaid error is still an alert', async () => {
    await toPlaid()
    act(() => plaid.config!.onExit({ error_code: 'X', display_message: 'Bank is down.' }, {}))
    expect(await screen.findByRole('alert')).toHaveTextContent('Bank is down.')
  })
})

describe('a spent link token is never reused', () => {
  it('after a plain exchange failure fetches a fresh token and keeps the message', async () => {
    const link = await toPlaid()
    expect(link).toHaveBeenCalledTimes(1)
    link.mockResolvedValue({ provider: 'plaid', link_token: 'tok-2', portal_url: null })
    vi.spyOn(linkedApi, 'exchange').mockRejectedValue(new LinkedApiError('x', 502, 'provider_error'))
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    await waitFor(() => expect(link).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(plaid.config?.token).toBe('tok-2'))
    expect(window.sessionStorage.getItem('qt.linked.linkToken')).toBe('tok-2')
    expect(screen.getByRole('alert')).toHaveTextContent('could not finish that')
    expect(await screen.findByRole('button', { name: 'Continue to Plaid' })).toBeEnabled()
  })

  it('shows no Plaid button with the old token while the new one is fetched', async () => {
    const link = await toPlaid()
    link.mockReturnValue(new Promise(() => {}))
    vi.spyOn(linkedApi, 'exchange').mockRejectedValue(new LinkedApiError('x', 502, 'provider_error'))
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    expect(await screen.findByText('Preparing secure connection…')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Continue to Plaid' })).toBeNull()
  })

  it.each(['persist_failed', 'user_limit', 'beta_only', 'slots_full'])('%s drops the token and offers only Start again', async (code) => {
    const link = await toPlaid()
    vi.spyOn(linkedApi, 'exchange').mockRejectedValue(new LinkedApiError('x', 409, code))
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    expect(await screen.findByRole('button', { name: 'Start again' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Continue to Plaid' })).toBeNull()
    expect(link).toHaveBeenCalledTimes(1)
  })

  it('a 401 keeps the sign-in link and drops the token', async () => {
    await toPlaid()
    vi.spyOn(linkedApi, 'exchange').mockRejectedValue(new LinkedApiError('x', 401))
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    expect(await screen.findByRole('link', { name: 'Sign in' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Continue to Plaid' })).toBeNull()
  })
})

describe('a closed flow ignores late results', () => {
  async function pendingExchange() {
    vi.spyOn(linkedApi, 'consent').mockResolvedValue(undefined)
    const link = vi.spyOn(linkedApi, 'link').mockResolvedValue({ provider: 'plaid', link_token: 'tok-1', portal_url: null })
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const view = render(<QueryClientProvider client={qc}><ConnectFlow open onClose={() => {}} /></QueryClientProvider>)
    fireEvent.click(await screen.findByRole('button', { name: /Fidelity/ }))
    fireEvent.click(await screen.findByRole('checkbox'))
    fireEvent.click(screen.getByRole('button', { name: 'Agree and Continue' }))
    await screen.findByRole('button', { name: 'Continue to Plaid' })
    let settle: { resolve: (v: any) => void; reject: (e: unknown) => void } = { resolve: () => {}, reject: () => {} }
    vi.spyOn(linkedApi, 'exchange').mockReturnValue(new Promise((resolve, reject) => { settle = { resolve, reject } }))
    const onSuccess = plaid.config!.onSuccess
    let flight: Promise<void> | undefined
    act(() => { flight = onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    return { link, qc, view, settle, flight: flight! }
  }

  it('a late exchange failure after close makes no /link call, writes no session, warns about nothing', async () => {
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {})
    const { link, view, settle, flight } = await pendingExchange()
    vi.useFakeTimers({ shouldAdvanceTime: true })
    await act(async () => { await vi.advanceTimersByTimeAsync(LOCK_RELEASE_MS + 1_000) })
    fireEvent.click(screen.getByRole('button', { name: 'Close' })) // escape hatch
    view.unmount()
    window.sessionStorage.setItem('qt.linked.linkToken', 'new-flow-token') // a newer flow's session
    window.sessionStorage.setItem('qt.linked.brokerSlug', 'schwab')
    await act(async () => { settle.reject(new LinkedApiError('x', 502, 'provider_error')); await flight })
    expect(link).toHaveBeenCalledTimes(1)
    expect(window.sessionStorage.getItem('qt.linked.linkToken')).toBe('new-flow-token')
    expect(window.sessionStorage.getItem('qt.linked.brokerSlug')).toBe('schwab')
    expect(errors).not.toHaveBeenCalled()
  })

  it('a late exchange success after close only invalidates the linked queries', async () => {
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {})
    const sync = vi.spyOn(linkedApi, 'sync')
    const { link, qc, view, settle, flight } = await pendingExchange()
    const invalidate = vi.spyOn(qc, 'invalidateQueries')
    view.unmount()
    window.sessionStorage.setItem('qt.linked.linkToken', 'new-flow-token')
    window.sessionStorage.setItem('qt.linked.brokerSlug', 'schwab')
    await act(async () => { settle.resolve({ connection_id: 'c9' }); await flight })
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['linked'] })
    expect(link).toHaveBeenCalledTimes(1)
    expect(sync).not.toHaveBeenCalled()
    expect(window.sessionStorage.getItem('qt.linked.linkToken')).toBe('new-flow-token')
    expect(errors).not.toHaveBeenCalled()
  })
})
