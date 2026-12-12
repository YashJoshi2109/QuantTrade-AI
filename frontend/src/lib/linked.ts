/**
 * Linked brokerage accounts client + shared view helpers (desktop and mobile
 * both import from here). Read-only: the backend never returns provider
 * credentials, and this client never sends one.
 *
 * Backend: /api/v1/linked (backend/app/api/linked.py). Auth is the httpOnly
 * session cookie, so every call sends credentials. Errors arrive as
 * {detail: {code, message}}; map the code with linkedErrorText.
 */
import { ApiError, errorText } from '@/lib/portfolio'

const API_URL = process.env.NEXT_PUBLIC_API_URL || ''

export type LinkProvider = 'plaid' | 'snaptrade'
export type BrokerStatus = 'available' | 'linked' | 'waitlist'

export interface Broker {
  slug: string
  name: string
  provider: LinkProvider | null
  status: BrokerStatus
}

export interface LinkResult {
  provider: LinkProvider
  link_token: string | null
  portal_url: string | null
}

export interface ExchangeBody {
  public_token: string
  institution_id: string
  institution_name: string | null
  broker_slug: string
}

export interface LinkedConnection {
  id: string
  provider: string
  broker_slug: string | null
  institution_name: string | null
  status: string
  last_synced_at: string | null
  history_ready: boolean
}

export interface LinkedAccount {
  id: string
  connection_id: string
  name: string | null
  type: string | null
  subtype: string | null
  currency: string | null
  cash_value: number | null
  total_value: number | null
}

export interface LinkedHolding {
  account_id: string
  /** Display name of the institution this holding is at (tells two connections apart). */
  institution_name: string | null
  symbol: string | null
  display_name: string | null
  security_type: string
  quantity: number | null
  price: number | null
  market_value: number | null
  cost_basis: number | null
  currency: string | null
  option_underlying: string | null
  option_type: string | null
  option_strike: number | null
  option_expiry: string | null
  as_of: string | null
}

export interface LinkedHoldingsResponse {
  accounts: LinkedAccount[]
  holdings: LinkedHolding[]
  /** ISO time of the newest successful sync. Older servers omit it. */
  as_of?: string | null
  totals: { market_value: number; cash_value: number; by_type: Record<string, number> }
}

export interface LinkedTransaction {
  id: string
  account_id: string
  date: string
  type: string
  subtype: string | null
  symbol: string | null
  quantity: number | null
  price: number | null
  amount: number | null
  currency: string | null
}

export interface SyncResult {
  holdings: number
  transactions: number
  status: string
}

/** ApiError plus the machine-readable code from {detail: {code, message}}. */
export class LinkedApiError extends ApiError {
  code?: string
  constructor(message: string, status: number, code?: string) {
    super(message, status)
    this.code = code
  }
}

function errorCode(data: unknown): string | undefined {
  const detail = (data as { detail?: unknown })?.detail
  const code = (detail as { code?: unknown } | null)?.code
  return typeof code === 'string' ? code : undefined
}

function errorMessage(data: unknown, status: number): string {
  const detail = (data as { detail?: unknown })?.detail
  const msg = (detail as { message?: unknown } | null)?.message
  if (typeof msg === 'string') return msg
  return errorText(data, status)
}

/** A request that has not settled by then fails with code "timeout" instead of hanging the UI. */
export const READ_TIMEOUT_MS = 20_000
export const WRITE_TIMEOUT_MS = 30_000

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const isRead = (init?.method ?? 'GET').toUpperCase() === 'GET'
  const ms = isRead ? READ_TIMEOUT_MS : WRITE_TIMEOUT_MS
  // AbortController + setTimeout is the fallback form of AbortSignal.timeout and works in every runtime we ship to.
  const ctl = new AbortController()
  let timedOut = false
  const timer = setTimeout(() => { timedOut = true; ctl.abort() }, ms)
  try {
    const res = await fetch(`${API_URL}/api/v1/linked${path}`, {
      ...init,
      headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
      credentials: 'include',
      signal: ctl.signal,
    })
    if (res.status === 204) return undefined as T
    const data = await res.json().catch(() => ({}))
    if (!res.ok) throw new LinkedApiError(errorMessage(data, res.status), res.status, errorCode(data))
    return data as T
  } catch (e) {
    if (timedOut) throw new LinkedApiError(linkedErrorText('timeout'), 0, 'timeout')
    throw e
  } finally {
    clearTimeout(timer)
  }
}

export const linkedApi = {
  brokers: () => req<Broker[]>('/brokers'),
  consent: (provider: LinkProvider, copyVersion: string) =>
    req<void>('/consent', { method: 'POST', body: JSON.stringify({ provider, copy_version: copyVersion }) }),
  /** New link: brokerSlug. Fix connection (update mode): connectionId alone is enough. */
  link: (brokerSlug: string | null, connectionId?: string) =>
    req<LinkResult>('/link', {
      method: 'POST',
      body: JSON.stringify({
        ...(brokerSlug ? { broker_slug: brokerSlug } : {}),
        ...(connectionId ? { connection_id: connectionId } : {}),
      }),
    }),
  /** Only these four fields are ever sent. Credentials stay on the server. */
  exchange: (body: ExchangeBody) =>
    req<{ connection_id: string }>('/plaid/exchange', {
      method: 'POST',
      body: JSON.stringify({
        public_token: body.public_token,
        institution_id: body.institution_id,
        institution_name: body.institution_name,
        broker_slug: body.broker_slug,
      }),
    }),
  /** SnapTrade: the portal reports an authorization id; the server verifies it belongs to this user. */
  snaptradeComplete: (body: { authorization_id: string; broker_slug: string }) =>
    req<{ connection_id: string }>('/snaptrade/complete', {
      method: 'POST',
      body: JSON.stringify({ authorization_id: body.authorization_id, broker_slug: body.broker_slug }),
    }),
  connections: () => req<LinkedConnection[]>('/connections'),
  sync: (id: string) => req<SyncResult>(`/connections/${encodeURIComponent(id)}/sync`, { method: 'POST' }),
  remove: (id: string) => req<void>(`/connections/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  holdings: () => req<LinkedHoldingsResponse>('/holdings'),
  transactions: (days = 90) => req<LinkedTransaction[]>(`/transactions?days=${days}`),
}

export const linkedKeys = {
  all: ['linked'] as const,
  brokers: ['linked', 'brokers'] as const,
  connections: ['linked', 'connections'] as const,
  holdings: ['linked', 'holdings'] as const,
}

// ── consent + copy ──────────────────────────────────────────────────────────

export const CONSENT_COPY_VERSION = '2026-11-30'

export const READ_ONLY_CAPTION = 'Read-only. Informational only, not investment advice.'
export const DISCONNECT_CONFIRM =
  'Disconnecting deletes the holdings and activity we stored for this account. It does not close your brokerage account.'

export function consentCopy(provider: LinkProvider): string {
  const name = provider === 'plaid' ? 'Plaid' : 'SnapTrade'
  return (
    `QuantTrade AI uses ${name}, a third-party service, to connect your brokerage account read-only. ` +
    'We can see holdings and activity. We cannot place trades or move money. ' +
    'Your holdings (tickers, quantities, values) are processed by our AI provider to answer your questions. ' +
    'Disconnect anytime to delete this data.'
  )
}

const ERROR_TEXT: Record<string, string> = {
  consent_required: 'Please accept the connection terms first.',
  already_linked: 'This broker is already linked. Use Fix connection if it stopped syncing.',
  slots_full:
    'We are at capacity for new connections right now. Please check back soon.',
  slots_full_retry: 'That took a moment too long. Please try again.',
  provider_unavailable: 'This broker is not available yet.',
  provider_error: 'The connection service could not finish that. Please try again in a few minutes.',
  rate_limited: 'This was synced recently. Please try again in a few minutes.',
  unknown_broker: 'We do not support that brokerage.',
  persist_failed: 'We connected to your broker but could not save the connection. Please try again in a few minutes.',
  timeout: 'This is taking longer than expected. Check your connection and try again.',
  user_limit: 'You have reached the limit of brokerage connections for your account.',
  beta_only: 'Brokerage connections are in a limited beta. Your account does not have access yet.',
  not_found: 'That connection no longer exists. Refresh the page to see your current connections.',
}

export function linkedErrorText(code: string | undefined | null): string {
  return (code && ERROR_TEXT[code]) || 'Something went wrong. Please try again.'
}

/** Plain sentence for any thrown value from this client. */
export function linkedErrorMessage(e: unknown): string {
  if (e instanceof LinkedApiError && e.code) return linkedErrorText(e.code)
  if ((e as { code?: unknown })?.code && typeof (e as { code?: unknown }).code === 'string') {
    return linkedErrorText((e as { code: string }).code)
  }
  if (e instanceof ApiError && e.status === 401) return 'Please sign in to connect a brokerage.'
  return linkedErrorText(null)
}

/** What the person can do next after a failed step. null: nothing but read the message. */
export type ErrorAction = 'sign_in' | 'start_again' | 'settings'

/** Codes where retrying the same token or the same step can never work. */
const START_AGAIN_CODES = new Set(['persist_failed', 'user_limit', 'beta_only', 'slots_full'])

export function linkedErrorAction(e: unknown): ErrorAction | null {
  if ((e as { status?: unknown })?.status === 401) return 'sign_in'
  const code = (e as { code?: unknown })?.code
  if (typeof code !== 'string') return null
  if (START_AGAIN_CODES.has(code)) return 'start_again'
  if (code === 'already_linked') return 'settings'
  return null
}

/**
 * After Fix connection: null when the repaired connection synced, else a
 * plain sentence (the broker still wants a sign-in, or the sync failed).
 */
export function repairSyncMessage(result: SyncResult | unknown): string | null {
  const status = (result as SyncResult | null)?.status
  if (status === 'active') return null
  if (status === 'login_required') return 'Your broker still needs you to sign in. Use Fix connection to try again.'
  return 'We reconnected but could not refresh your holdings yet. Use Sync now in Settings in a few minutes.'
}

// ── connection status (Settings list and Portfolio panel) ───────────────────

export const CONNECTION_STATUS: Record<string, { label: string; tone: string }> = {
  active: { label: 'Connected', tone: 'text-emerald-700 dark:text-emerald-400' },
  login_required: { label: 'Sign-in needed', tone: 'text-amber-700 dark:text-amber-400' },
  pending_disconnect: { label: 'Expiring soon', tone: 'text-amber-700 dark:text-amber-400' },
  error: { label: 'Sync problem', tone: 'text-red-600 dark:text-red-400' },
}

export function connectionStatus(status: string): { label: string; tone: string } {
  return CONNECTION_STATUS[status] ?? { label: 'Needs attention', tone: 'text-amber-700 dark:text-amber-400' }
}

/** True when the backend feature flag is off (every linked route 404s). */
export function isLinkedDisabled(e: unknown): boolean {
  return e instanceof ApiError && e.status === 404 && !(e as LinkedApiError).code
}

// ── brokers ─────────────────────────────────────────────────────────────────

export const FREQUENT_BROKERS = ['robinhood', 'fidelity', 'schwab', 'vanguard', 'etrade', 'webull'] as const

export function sortBrokers(brokers: Broker[]): Broker[] {
  const rank = (slug: string) => (FREQUENT_BROKERS as readonly string[]).indexOf(slug)
  return [...brokers].sort((a, b) => {
    const ra = rank(a.slug)
    const rb = rank(b.slug)
    if (ra !== -1 || rb !== -1) {
      if (ra === -1) return 1
      if (rb === -1) return -1
      return ra - rb
    }
    return a.name.localeCompare(b.name)
  })
}

const squash = (s: string) => s.toLowerCase().replace(/[^a-z0-9]/g, '')

export function filterBrokers(brokers: Broker[], query: string): Broker[] {
  const q = squash(query)
  if (!q) return brokers
  return brokers.filter((b) => squash(b.name).includes(q) || squash(b.slug).includes(q))
}

/** Poll for holdings right after connecting: every 3 s for up to 60 s, until some arrive. */
export const HOLDINGS_POLL_MS = 3000
export const HOLDINGS_POLL_MAX_MS = 60_000
export function holdingsPollInterval(startedAt: number | null, count: number | undefined, now = Date.now()): number | false {
  if (startedAt == null || count) return false
  return now - startedAt < HOLDINGS_POLL_MAX_MS ? HOLDINGS_POLL_MS : false
}

// ── holdings ────────────────────────────────────────────────────────────────

export function optionLabel(h: LinkedHolding): string | null {
  if (!h.option_underlying) return null
  const side = (h.option_type ?? '').toLowerCase().startsWith('p') ? 'P' : 'C'
  const strike = h.option_strike == null ? '' : String(Number(h.option_strike))
  return [h.option_underlying + ' ' + strike + side, h.option_expiry].filter(Boolean).join(' ')
}

const SECURITY_TYPE_LABEL: Record<string, string> = {
  equity: 'Equity',
  etf: 'ETF',
  mutual_fund: 'Mutual fund',
  option: 'Option',
  crypto: 'Crypto',
  fixed_income: 'Fixed income',
  cash: 'Cash',
  other: 'Other',
}

/** Human label for a backend security_type enum; never shows the raw enum. */
export function securityTypeLabel(type: string | null | undefined): string {
  if (!type) return 'Other'
  const known = SECURITY_TYPE_LABEL[type]
  if (known) return known
  const words = type.replace(/[_\s]+/g, ' ').trim().toLowerCase()
  return words ? words[0].toUpperCase() + words.slice(1) : 'Other'
}

export function holdingTitle(h: LinkedHolding): string {
  return optionLabel(h) ?? h.symbol ?? h.display_name ?? 'Unknown holding'
}

export function sortHoldings(holdings: LinkedHolding[]): LinkedHolding[] {
  return [...holdings].sort((a, b) => (b.market_value ?? -Infinity) - (a.market_value ?? -Infinity))
}

// ── OAuth hand-off (bank apps redirect away from the page and back) ────────

export const LINK_TOKEN_KEY = 'qt.linked.linkToken'
export const LINK_BROKER_KEY = 'qt.linked.brokerSlug'
export const LINK_CONNECTION_KEY = 'qt.linked.connectionId'

/** brokerSlug may be null in update mode (Fix connection needs only the connection id). */
export function saveLinkSession(token: string, brokerSlug: string | null, connectionId?: string): void {
  try {
    window.sessionStorage.setItem(LINK_TOKEN_KEY, token)
    window.sessionStorage.setItem(LINK_BROKER_KEY, brokerSlug ?? '')
    if (connectionId) window.sessionStorage.setItem(LINK_CONNECTION_KEY, connectionId)
    else window.sessionStorage.removeItem(LINK_CONNECTION_KEY)
  } catch {
    /* storage blocked: the OAuth return will ask to start again */
  }
}

export function readLinkSession(): { token: string; brokerSlug: string; connectionId?: string } | null {
  try {
    const token = window.sessionStorage.getItem(LINK_TOKEN_KEY)
    const brokerSlug = window.sessionStorage.getItem(LINK_BROKER_KEY) ?? ''
    const connectionId = window.sessionStorage.getItem(LINK_CONNECTION_KEY) ?? undefined
    // A new link needs the picked broker for the exchange; update mode only the connection.
    if (!token || (!brokerSlug && !connectionId)) return null
    return { token, brokerSlug, connectionId }
  } catch {
    return null
  }
}

export function clearLinkSession(): void {
  try {
    for (const k of [LINK_TOKEN_KEY, LINK_BROKER_KEY, LINK_CONNECTION_KEY]) window.sessionStorage.removeItem(k)
  } catch {
    /* nothing to clear */
  }
}
