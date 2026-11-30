import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  CONSENT_COPY_VERSION,
  consentCopy,
  connectionStatus,
  filterBrokers,
  linkedErrorAction,
  holdingsPollInterval,
  holdingTitle,
  linkedApi,
  linkedErrorText,
  optionLabel,
  readLinkSession,
  repairSyncMessage,
  saveLinkSession,
  securityTypeLabel,
  sortBrokers,
  sortHoldings,
  type Broker,
  type LinkedHolding,
} from './linked'

const b = (slug: string, name: string, status: Broker['status'] = 'available'): Broker => ({
  slug, name, provider: status === 'waitlist' ? null : 'plaid', status,
})

describe('consentCopy', () => {
  it('states read-only and no trading, names the provider', () => {
    const text = consentCopy('plaid')
    expect(text).toContain('Plaid, a third-party service')
    expect(text).toContain('read-only')
    expect(text).toContain('cannot place trades')
    expect(text).toContain('Disconnect anytime to delete this data.')
    expect(consentCopy('snaptrade')).toContain('SnapTrade, a third-party service')
    expect(CONSENT_COPY_VERSION).toBe('2026-11-30')
  })
})

describe('sortBrokers', () => {
  it('puts the frequent six first in order, then the rest alphabetically', () => {
    const sorted = sortBrokers([
      b('zions', 'Zions'), b('webull', 'Webull'), b('ally', 'Ally Invest'), b('robinhood', 'Robinhood'),
      b('vanguard', 'Vanguard'), b('etrade', 'E*TRADE'), b('schwab', 'Schwab'), b('fidelity', 'Fidelity'), b('merrill', 'Merrill'),
    ])
    expect(sorted.map((x) => x.slug)).toEqual([
      'robinhood', 'fidelity', 'schwab', 'vanguard', 'etrade', 'webull', 'ally', 'merrill', 'zions',
    ])
  })
  it('does not mutate its input', () => {
    const input = [b('b', 'B'), b('a', 'A')]
    sortBrokers(input)
    expect(input[0].slug).toBe('b')
  })
})

describe('filterBrokers', () => {
  const list = [b('etrade', 'E*TRADE'), b('ib', 'Interactive Brokers'), b('fid', 'Fidelity')]
  it('ignores case, spaces and punctuation', () => {
    expect(filterBrokers(list, 'e trade').map((x) => x.slug)).toEqual(['etrade'])
    expect(filterBrokers(list, 'INTERACTIVE').map((x) => x.slug)).toEqual(['ib'])
    expect(filterBrokers(list, 'e*trade').map((x) => x.slug)).toEqual(['etrade'])
  })
  it('also matches the slug', () => {
    expect(filterBrokers([b('tastytrade', 'tastytrade Inc'), b('ib', 'Interactive Brokers')], 'ibkr')).toEqual([])
    expect(filterBrokers([b('ib', 'Interactive Brokers')], 'ib').map((x) => x.slug)).toEqual(['ib'])
    expect(filterBrokers([b('td-ameritrade', 'Ameritrade')], 'td').map((x) => x.slug)).toEqual(['td-ameritrade'])
  })
  it('returns everything for an empty query', () => {
    expect(filterBrokers(list, '  ')).toHaveLength(3)
  })
})

const holding = (over: Partial<LinkedHolding>): LinkedHolding => ({
  account_id: 'a', institution_name: null, symbol: 'AAPL', display_name: null, security_type: 'equity', quantity: 1, price: 1,
  market_value: 1, cost_basis: null, currency: 'USD', option_underlying: null, option_type: null,
  option_strike: null, option_expiry: null, as_of: null, ...over,
})

describe('holding labels', () => {
  it('formats options as underlying strike C/P expiry', () => {
    const opt = holding({
      symbol: null, security_type: 'option', option_underlying: 'AAPL', option_type: 'call',
      option_strike: 150, option_expiry: '2027-01-15',
    })
    expect(optionLabel(opt)).toBe('AAPL 150C 2027-01-15')
    expect(optionLabel({ ...opt, option_type: 'put', option_strike: 152.5 })).toBe('AAPL 152.5P 2027-01-15')
    expect(holdingTitle(opt)).toBe('AAPL 150C 2027-01-15')
  })
  it('shows display_name when symbol is null', () => {
    expect(holdingTitle(holding({ symbol: null, display_name: 'Acme Bond 2030' }))).toBe('Acme Bond 2030')
    expect(holdingTitle(holding({ symbol: 'MSFT' }))).toBe('MSFT')
  })
  it('sorts by value descending, nulls last', () => {
    const out = sortHoldings([
      holding({ symbol: 'A', market_value: 5 }), holding({ symbol: 'B', market_value: null }), holding({ symbol: 'C', market_value: 50 }),
    ])
    expect(out.map((h) => h.symbol)).toEqual(['C', 'A', 'B'])
  })
})

describe('linkedErrorText', () => {
  it('maps known codes to plain sentences', () => {
    expect(linkedErrorText('slots_full')).toBe(
      'We are at capacity for new connections right now. Please check back soon.',
    )
    expect(linkedErrorText('already_linked')).toBe(
      'This broker is already linked. Use Fix connection if it stopped syncing.',
    )
    for (const c of ['consent_required', 'slots_full_retry', 'provider_unavailable', 'provider_error', 'rate_limited', 'unknown_broker']) {
      expect(linkedErrorText(c).length).toBeGreaterThan(10)
    }
  })
  it('explains persist_failed and not_found', () => {
    expect(linkedErrorText('persist_failed')).toBe(
      'We connected to your broker but could not save the connection. Please try again in a few minutes.',
    )
    expect(linkedErrorText('not_found')).not.toMatch(/something went wrong/i)
  })
  it('explains the beta and limit codes', () => {
    expect(linkedErrorText('user_limit')).toBe('You have reached the limit of brokerage connections for your account.')
    expect(linkedErrorText('beta_only')).toBe('Brokerage connections are in a limited beta. Your account does not have access yet.')
  })
  it('names the next action for recoverable failures', () => {
    expect(linkedErrorAction(Object.assign(new Error('x'), { status: 401 }))).toBe('sign_in')
    for (const code of ['persist_failed', 'user_limit', 'beta_only', 'slots_full']) {
      expect(linkedErrorAction({ code })).toBe('start_again')
    }
    expect(linkedErrorAction({ code: 'already_linked' })).toBe('settings')
    expect(linkedErrorAction({ code: 'provider_error' })).toBeNull()
    expect(linkedErrorAction(new Error('x'))).toBeNull()
  })
  it('shows a sentence-cased label, never the raw enum, for an unknown connection status', () => {
    expect(connectionStatus('some_new_state').label).toBe('Needs attention')
    expect(connectionStatus('active').label).toBe('Connected')
  })
  it('falls back for unknown codes', () => {
    expect(linkedErrorText('???')).toMatch(/something went wrong/i)
    expect(linkedErrorText(undefined)).toMatch(/something went wrong/i)
  })
})

describe('linkedApi', () => {
  afterEach(() => vi.restoreAllMocks())
  const ok = (body: unknown, status = 200) =>
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(status === 204 ? null : JSON.stringify(body), { status }))

  it('exchange sends only the four allowed fields and never access_token', async () => {
    const spy = ok({ connection_id: 'c1' })
    await linkedApi.exchange({ public_token: 'pt', institution_id: 'ins_1', institution_name: 'Fidelity', broker_slug: 'fidelity' })
    const [url, init] = spy.mock.calls[0]
    expect(String(url)).toContain('/api/v1/linked/plaid/exchange')
    expect((init as RequestInit).credentials).toBe('include')
    const sent = JSON.parse(String((init as RequestInit).body))
    expect(Object.keys(sent).sort()).toEqual(['broker_slug', 'institution_id', 'institution_name', 'public_token'])
    expect(JSON.stringify(sent)).not.toContain('access_token')
  })

  it('consent and link post the documented bodies', async () => {
    const spy = ok(null, 204)
    await linkedApi.consent('plaid', '2026-11-30')
    expect(JSON.parse(String((spy.mock.calls[0][1] as RequestInit).body))).toEqual({ provider: 'plaid', copy_version: '2026-11-30' })
    spy.mockResolvedValue(new Response(JSON.stringify({ provider: 'plaid', link_token: 't' }), { status: 200 }))
    await linkedApi.link('fidelity', 'conn1')
    expect(JSON.parse(String((spy.mock.calls[1][1] as RequestInit).body))).toEqual({ broker_slug: 'fidelity', connection_id: 'conn1' })
  })

  it('link in update mode works without a broker slug', async () => {
    const spy = ok({ provider: 'plaid', link_token: 't' })
    await linkedApi.link(null, 'conn1')
    expect(JSON.parse(String((spy.mock.calls[0][1] as RequestInit).body))).toEqual({ connection_id: 'conn1' })
  })

  it('surfaces the error code from detail', async () => {
    ok({ detail: { code: 'slots_full', message: 'full' } }, 409)
    await expect(linkedApi.brokers()).rejects.toMatchObject({ status: 409, code: 'slots_full' })
  })
})

describe('holdingsPollInterval', () => {
  it('polls every 3 s for 60 s while holdings are empty, then stops', () => {
    expect(holdingsPollInterval(null, 0, 1000)).toBe(false)
    expect(holdingsPollInterval(1000, 0, 1000)).toBe(3000)
    expect(holdingsPollInterval(1000, undefined, 60_999)).toBe(3000)
    expect(holdingsPollInterval(1000, 0, 61_000)).toBe(false)
    expect(holdingsPollInterval(1000, 4, 2000)).toBe(false)
  })
})


describe('securityTypeLabel', () => {
  it('maps every backend type enum to a label', () => {
    expect(['equity', 'etf', 'mutual_fund', 'option', 'crypto', 'fixed_income', 'cash', 'other'].map(securityTypeLabel))
      .toEqual(['Equity', 'ETF', 'Mutual fund', 'Option', 'Crypto', 'Fixed income', 'Cash', 'Other'])
  })
  it('never shows a raw enum for an unknown value', () => {
    expect(securityTypeLabel('closed_end_fund')).toBe('Closed end fund')
    expect(securityTypeLabel('')).toBe('Other')
  })
})

describe('repairSyncMessage', () => {
  it('is null when the repaired connection synced', () => {
    expect(repairSyncMessage({ holdings: 1, transactions: 0, status: 'active' })).toBeNull()
  })
  it('explains a connection that still needs sign-in, or a failed sync', () => {
    expect(repairSyncMessage({ holdings: 0, transactions: 0, status: 'login_required' })).toMatch(/sign in/i)
    expect(repairSyncMessage({ holdings: 0, transactions: 0, status: 'error' })).toMatch(/could not refresh/i)
    expect(repairSyncMessage(new Error('x'))).toMatch(/could not refresh/i)
  })
})

describe('link session', () => {
  afterEach(() => window.sessionStorage.clear())
  it('keeps an update-mode session that has no broker slug', () => {
    saveLinkSession('tok', null, 'c1')
    expect(readLinkSession()).toEqual({ token: 'tok', brokerSlug: '', connectionId: 'c1' })
  })
  it('drops a new-link session without a broker slug', () => {
    saveLinkSession('tok', null)
    expect(readLinkSession()).toBeNull()
  })
})

describe('request timeout', () => {
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals() })
  const hang = () =>
    vi.stubGlobal('fetch', vi.fn((_u: string, init: RequestInit) => new Promise((_res, rej) => {
      init.signal?.addEventListener('abort', () => rej(Object.assign(new Error('aborted'), { name: 'AbortError' })))
    })))

  it('a write that never settles fails with code timeout after 30 s, not before', async () => {
    vi.useFakeTimers()
    hang()
    const p = linkedApi.consent('plaid', 'v').then(() => null, (e) => e)
    await vi.advanceTimersByTimeAsync(29_000)
    let settled = false
    void p.then(() => { settled = true })
    await vi.advanceTimersByTimeAsync(0)
    expect(settled).toBe(false)
    await vi.advanceTimersByTimeAsync(1_500)
    const e = await p
    expect(e).toMatchObject({ code: 'timeout' })
    expect(linkedErrorText('timeout')).toBe('This is taking longer than expected. Check your connection and try again.')
  })

  it('a read times out after 20 s', async () => {
    vi.useFakeTimers()
    hang()
    const p = linkedApi.holdings().then(() => null, (e) => e)
    await vi.advanceTimersByTimeAsync(20_500)
    expect(await p).toMatchObject({ code: 'timeout' })
  })
})
