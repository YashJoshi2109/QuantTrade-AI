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

import ConnectFlow from './ConnectFlow'
import { PRESS_SETTLE_MS } from '@/lib/pressGuard'
import { LinkedApiError, linkedApi, type Broker } from '@/lib/linked'

const brokers: Broker[] = [
  { slug: 'fidelity', name: 'Fidelity', provider: 'plaid', status: 'available' },
  { slug: 'schwab', name: 'Schwab', provider: 'plaid', status: 'linked' },
]
const empty = { accounts: [], holdings: [], totals: { market_value: 0, cash_value: 0, by_type: {} } }
let now = 0

function wrap(ui: ReactNode) {
  return render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{ui}</QueryClientProvider>)
}
function mouseClick(el: Element, clickCount = 1) {
  fireEvent.pointerDown(el, { isPrimary: true, button: 0 })
  fireEvent.mouseDown(el, { detail: clickCount, button: 0 })
  fireEvent.pointerUp(el, { isPrimary: true, button: 0 })
  fireEvent.mouseUp(el, { detail: clickCount, button: 0 })
  fireEvent.click(el, { detail: clickCount, button: 0 })
}
function media(matches: boolean) {
  window.matchMedia = ((q: string) => ({
    matches, media: q, addEventListener: () => {}, removeEventListener: () => {},
    addListener: () => {}, removeListener: () => {}, onchange: null, dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
}

beforeEach(() => {
  now = 10_000
  vi.spyOn(performance, 'now').mockImplementation(() => now)
  vi.spyOn(HTMLElement.prototype, 'offsetParent', 'get').mockImplementation(function (this: HTMLElement) { return this.parentElement })
  media(true)
  plaid.config = null
  vi.spyOn(linkedApi, 'brokers').mockResolvedValue(brokers)
  vi.spyOn(linkedApi, 'holdings').mockResolvedValue(empty)
  vi.spyOn(linkedApi, 'connections').mockResolvedValue([])
})
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.useRealTimers(); window.sessionStorage.clear() })

async function toConsent(onClose: () => void = () => {}) {
  wrap(<ConnectFlow open onClose={onClose} />)
  fireEvent.click(await screen.findByRole('button', { name: /Fidelity/ }))
  await screen.findByRole('checkbox')
}
async function agreeToPlaid() {
  vi.spyOn(linkedApi, 'consent').mockResolvedValue(undefined)
  const link = vi.spyOn(linkedApi, 'link').mockResolvedValue({ provider: 'plaid', link_token: 'tok-1', portal_url: null })
  await toConsent()
  fireEvent.click(screen.getByRole('checkbox'))
  fireEvent.click(screen.getByRole('button', { name: 'Agree and Continue' }))
  await screen.findByRole('button', { name: 'Continue to Plaid' })
  return link
}
const backdrop = () => screen.getByRole('dialog').previousElementSibling as HTMLElement

describe('V1 double click on a broker row (mobile sheet)', () => {
  it('uses one fixed sheet height on phones, not on desktop', async () => {
    media(false)
    wrap(<ConnectFlow open onClose={() => {}} />)
    expect(await screen.findByRole('dialog')).toHaveClass('h-[88dvh]')
    cleanup()
    media(true)
    wrap(<ConnectFlow open onClose={() => {}} />)
    expect(await screen.findByRole('dialog')).not.toHaveClass('h-[88dvh]')
  })

  it('pick then an immediate second click at the same point keeps the flow open, unchecked', async () => {
    media(false)
    const onClose = vi.fn()
    const consent = vi.spyOn(linkedApi, 'consent')
    wrap(<ConnectFlow open onClose={onClose} />)
    const row = await screen.findByRole('button', { name: /Fidelity/ })
    now += 1_000
    mouseClick(row, 1)
    const heading = await screen.findByRole('heading', { name: 'Before you connect' })
    expect(heading).toBeInTheDocument()
    // Same physical point, now over whatever the pointer is above: the backdrop, or the consent label.
    now += 50
    mouseClick(backdrop(), 2)
    mouseClick(screen.getByText('I understand and agree.'), 2)
    expect(onClose).not.toHaveBeenCalled()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Before you connect' })).toBeInTheDocument()
    expect(screen.getByRole('checkbox')).not.toBeChecked()
    expect(consent).not.toHaveBeenCalled()
  })

  it('a deliberate backdrop click after the settle window still closes the sheet', async () => {
    const onClose = vi.fn()
    wrap(<ConnectFlow open onClose={onClose} />)
    await screen.findByRole('button', { name: /Fidelity/ })
    now += PRESS_SETTLE_MS + 100
    mouseClick(backdrop())
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})

describe('B1 focus follows the step', () => {
  it('moves focus to each step heading', async () => {
    wrap(<ConnectFlow open onClose={() => {}} />)
    expect(await screen.findByRole('heading', { name: 'Choose your brokerage' })).toHaveFocus()
    fireEvent.click(await screen.findByRole('button', { name: /Fidelity/ }))
    expect(await screen.findByRole('heading', { name: 'Before you connect' })).toHaveFocus()
  })

  it('focuses the Plaid and Connected headings, and Tab never escapes', async () => {
    await agreeToPlaid()
    expect(screen.getByRole('heading', { name: 'Connect with Plaid' })).toHaveFocus()
    vi.spyOn(linkedApi, 'exchange').mockResolvedValue({ connection_id: 'c1' })
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'Fidelity' } }) })
    const done = await screen.findByRole('heading', { name: 'Connected' })
    await waitFor(() => expect(done).toHaveFocus())
    ;(document.activeElement as HTMLElement).blur() // Plaid's window closed and took focus with it
    fireEvent.keyDown(document, { key: 'Tab' })
    expect(screen.getByRole('dialog')).toContainElement(document.activeElement as HTMLElement)
  })
})

describe('B2 busy feedback between consent and Plaid', () => {
  it('stays busy through consent and the link request, and blocks closing', async () => {
    let release: (v: any) => void = () => {}
    vi.spyOn(linkedApi, 'consent').mockResolvedValue(undefined)
    vi.spyOn(linkedApi, 'link').mockReturnValue(new Promise((r) => { release = r }))
    const onClose = vi.fn()
    await toConsent(onClose)
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(screen.getByRole('button', { name: 'Agree and Continue' }))
    const btn = await screen.findByRole('button', { name: 'Connecting…' })
    expect(btn).toHaveAttribute('aria-busy', 'true')
    await act(async () => { await Promise.resolve(); await Promise.resolve() }) // consent has resolved, link still pending
    expect(screen.getByRole('button', { name: 'Connecting…' })).toBeDisabled()
    expect(screen.getByRole('checkbox')).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Back' })).toBeDisabled()
    fireEvent.keyDown(document, { key: 'Escape' })
    now += PRESS_SETTLE_MS + 100
    mouseClick(backdrop())
    expect(onClose).not.toHaveBeenCalled()
    await act(async () => { release({ provider: 'plaid', link_token: 'tok', portal_url: null }) })
    await screen.findByRole('button', { name: 'Continue to Plaid' })
  })
})

describe('B3 Plaid exits', () => {
  it('shows Plaid\'s own sentence when it gives one', async () => {
    await agreeToPlaid()
    act(() => plaid.config!.onExit({ error_code: 'X', display_message: 'Your bank is down.' }, {}))
    expect(await screen.findByRole('alert')).toHaveTextContent('Your bank is down.')
  })

  it('falls back to a plain sentence when Plaid gives none', async () => {
    await agreeToPlaid()
    act(() => plaid.config!.onExit({ error_code: 'X', display_message: null }, {}))
    expect(await screen.findByRole('alert')).toHaveTextContent('could not finish that')
  })

  it('says so when the person closed Plaid, and keeps the button to open it again', async () => {
    await agreeToPlaid()
    act(() => plaid.config!.onExit(null, {}))
    expect(await screen.findByText(/^Plaid closed before you finished\./)).toHaveAttribute('role', 'status')
    expect(screen.queryByRole('alert')).toBeNull()
    expect(screen.getByRole('button', { name: 'Continue to Plaid' })).toHaveFocus()
  })

  it('offers Sign in on a 401', async () => {
    await agreeToPlaid()
    vi.spyOn(linkedApi, 'exchange').mockRejectedValue(new LinkedApiError('x', 401))
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    expect(await screen.findByRole('link', { name: 'Sign in' })).toHaveAttribute('href', expect.stringContaining('/auth'))
  })

  it.each(['persist_failed', 'user_limit', 'beta_only', 'slots_full'])('%s offers Start again, which clears the spent token and returns to the picker', async (code) => {
    await agreeToPlaid()
    expect(window.sessionStorage.getItem('qt.linked.linkToken')).toBe('tok-1')
    vi.spyOn(linkedApi, 'exchange').mockRejectedValue(new LinkedApiError('x', 409, code))
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    fireEvent.click(await screen.findByRole('button', { name: 'Start again' }))
    expect(await screen.findByRole('heading', { name: 'Choose your brokerage' })).toBeInTheDocument()
    expect(window.sessionStorage.getItem('qt.linked.linkToken')).toBeNull()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('already_linked offers Go to Settings', async () => {
    await agreeToPlaid()
    vi.spyOn(linkedApi, 'exchange').mockRejectedValue(new LinkedApiError('x', 409, 'already_linked'))
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    expect(await screen.findByRole('link', { name: 'Go to Settings' })).toHaveAttribute('href', '/settings#brokerage')
  })
})

describe('S3 recovery', () => {
  it('Try again after the token request fails (Fix connection skips the picker)', async () => {
    const link = vi.spyOn(linkedApi, 'link').mockRejectedValueOnce(new LinkedApiError('x', 502, 'provider_error'))
    wrap(<ConnectFlow open onClose={() => {}} fix={{ connectionId: 'c1', brokerSlug: 'fidelity' }} />)
    expect(await screen.findByRole('alert')).toBeInTheDocument()
    link.mockResolvedValue({ provider: 'plaid', link_token: 'tok-2', portal_url: null })
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }))
    await screen.findByRole('button', { name: 'Continue to Plaid' })
  })

  it('Retry after the broker list fails to load', async () => {
    // The query retries once on its own before it reports the failure.
    const spy = vi.spyOn(linkedApi, 'brokers').mockRejectedValueOnce(new Error('boom')).mockRejectedValueOnce(new Error('boom'))
    wrap(<ConnectFlow open onClose={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Retry' }, { timeout: 4000 }))
    expect(await screen.findByRole('button', { name: /Fidelity/ })).toBeInTheDocument()
    expect(spy).toHaveBeenCalledTimes(3)
  })

  it('clears the error on Back', async () => {
    vi.spyOn(linkedApi, 'consent').mockRejectedValue(new LinkedApiError('x', 403, 'beta_only'))
    await toConsent()
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(screen.getByRole('button', { name: 'Agree and Continue' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('limited beta')
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))
    await screen.findByRole('heading', { name: 'Choose your brokerage' })
    expect(screen.queryByRole('alert')).toBeNull()
  })
})

describe('S6 slow holdings', () => {
  it('after the polling window says holdings are taking longer, and keeps View on Portfolio primary', async () => {
    await agreeToPlaid()
    vi.spyOn(linkedApi, 'exchange').mockResolvedValue({ connection_id: 'c1' })
    vi.useFakeTimers({ shouldAdvanceTime: true })
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    expect(await screen.findByText('We are loading your holdings. This can take a minute.')).toBeInTheDocument()
    await act(async () => { vi.advanceTimersByTime(61_000) })
    expect(screen.getByText('Your holdings are taking longer than usual. They will appear on Portfolio when ready.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'View on Portfolio' })).toHaveClass('bg-indigo-600')
  })
})

describe('S2 live regions', () => {
  it('announces the connected result in a polite status region', async () => {
    await agreeToPlaid()
    vi.spyOn(linkedApi, 'exchange').mockResolvedValue({ connection_id: 'c1' })
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    await screen.findByRole('heading', { name: 'Connected' })
    expect(screen.getAllByRole('status').some((n) => n.textContent === 'Brokerage connected')).toBe(true)
  })

  it('announces the search result count', async () => {
    wrap(<ConnectFlow open onClose={() => {}} />)
    fireEvent.change(await screen.findByRole('searchbox'), { target: { value: 'fid' } })
    expect(screen.getAllByRole('status').some((n) => n.textContent === '1 brokerage matches')).toBe(true)
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'zzz' } })
    expect(screen.getByText('No brokerage matches that search.')).toHaveAttribute('role', 'status')
  })
})

describe('S9 and S12 picker', () => {
  it('a connected broker is reachable, announced as unavailable, and ignores clicks', async () => {
    const consent = vi.spyOn(linkedApi, 'consent')
    wrap(<ConnectFlow open onClose={() => {}} />)
    const row = await screen.findByRole('button', { name: 'Schwab Connected' })
    expect(row).toHaveAttribute('aria-disabled', 'true')
    fireEvent.click(row)
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(consent).not.toHaveBeenCalled()
  })

  it('Enter in the search box picks the single available result', async () => {
    wrap(<ConnectFlow open onClose={() => {}} />)
    const box = await screen.findByRole('searchbox')
    fireEvent.change(box, { target: { value: 'fidelity' } })
    fireEvent.keyDown(box, { key: 'Enter' })
    expect(await screen.findByRole('heading', { name: 'Before you connect' })).toBeInTheDocument()
  })

  it('matches by slug', async () => {
    wrap(<ConnectFlow open onClose={() => {}} />)
    fireEvent.change(await screen.findByRole('searchbox'), { target: { value: 'schwab' } })
    expect(screen.getByRole('button', { name: /Schwab/ })).toBeInTheDocument()
  })
})
