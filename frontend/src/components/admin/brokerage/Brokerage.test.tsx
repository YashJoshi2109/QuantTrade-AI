import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import BrokeragePage from '@/app/admin/brokerage/page'
import { AdminRangeProvider } from '@/components/admin/AdminUI'

const user = { id: 7, email_masked: 'a•••@e•••.com', username: 'alice' }
const overview = {
  ready: true, missing: { flag: false, plaid_keys: false, encryption_key: false }, plaid_env: 'production',
  snaptrade_enabled: false, transactions_enabled: false,
  slots: [{ provider: 'plaid', used: 4, limit: 10, remaining: 6, enabled: true },
    { provider: 'snaptrade', used: 0, limit: null, remaining: null, enabled: false }],
  user_default_limit: 2, users_with_connection: 1, connections_total: 1, connections_by_status: { active: 1 },
  in_progress: 0, pending_removals: 1, last_sync_at: '2026-11-30T22:30:00Z',
  access: { mode: null, source: 'default', default_rule: 'admins_only', env_listed_count: 0, grants_count: 1 },
}
const access = {
  mode: null, source: 'default', default_rule: 'admins_only', env_listed_count: 0, plaid_env: 'production', slots_remaining: 6, user_default_limit: 2,
  grants: [{ user: { id: 8, email_masked: 'b•••@e•••.com', username: 'bob' }, granted_by: user, granted_at: '2026-11-30T10:00:00Z',
    note: 'friend', limit_override: null, used: 1, limit: 2 }],
  env_listed: [],
}
const conns = {
  items: [{ id: 'c1', user, institution_name: 'Fidelity', broker_slug: 'fidelity', provider: 'plaid', status: 'login_required',
    created_at: '2026-11-29T10:00:00Z', last_synced_at: null, last_error_code: 'ITEM_LOGIN_REQUIRED', accounts: 2, holdings: 9,
    user_budget_used: 1, user_limit: 2 }],
  total: 1, page: 1, page_size: 25,
}
const removals = { items: [{ id: 'r1', provider: 'plaid', provider_item_id: 'item-abc123', attempts: 3, last_error_code: 'INTERNAL_SERVER_ERROR', gave_up: false, created_at: '2026-11-30T10:00:00Z' }] }
const activity = { items: [{ id: 1, created_at: '2026-11-30T10:00:00Z', event_type: 'connected', user, actor: null, connection_id: 'c1', provider: 'plaid', institution_name: 'Fidelity', detail: null }] }

let calls: { method: string; url: string; body: any }[]
let overrides: Record<string, () => Response>

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
}

beforeEach(() => {
  calls = []
  overrides = {}
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo, init?: RequestInit) => {
    const url = String(input)
    const method = init?.method || 'GET'
    calls.push({ method, url, body: init?.body ? JSON.parse(String(init.body)) : undefined })
    const key = `${method} ${url.replace(/^.*\/api\/v1\/admin/, '').split('?')[0]}`
    if (overrides[key]) return overrides[key]()
    if (key === 'GET /linked/overview') return json(overview)
    if (key === 'GET /linked/access') return json(access)
    if (key === 'GET /linked/connections') return json(conns)
    if (key === 'GET /linked/pending-removals') return json(removals)
    if (key === 'GET /linked/activity') return json(activity)
    return json({ changed: true, cleared: true, status: 'active', disconnected: true })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function renderPage() {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AdminRangeProvider><BrokeragePage /></AdminRangeProvider>
    </QueryClientProvider>,
  )
}

describe('admin brokerage page', () => {
  it('shows the overview, slots remaining and no money values', async () => {
    const { container } = renderPage()
    expect(await screen.findByText('Linked accounts are on and ready.')).toBeInTheDocument()
    expect(screen.getByText('6 slots')).toBeInTheDocument()
    expect(screen.getByText(/4 of 10 used for good/)).toBeInTheDocument()
    expect(container.textContent).not.toMatch(/market value|cost basis|\$\d/i)
  })

  it('explains what is missing when the feature is not ready', async () => {
    overrides['GET /linked/overview'] = () => json({ ...overview, ready: false, missing: { flag: true, plaid_keys: false, encryption_key: true } })
    renderPage()
    const alert = await screen.findByRole('alert')
    expect(within(alert).getByText(/LINKED_ENABLED switch is off/)).toBeInTheDocument()
    expect(within(alert).getByText(/encryption key/)).toBeInTheDocument()
    expect(within(alert).queryByText(/Plaid client id/)).toBeNull()
  })

  it('changing to everyone needs a confirmation that states the remaining slots', async () => {
    renderPage()
    const radio = await screen.findByRole('radio', { name: /Everyone/ })
    fireEvent.click(radio)
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/6 slots remain/)).toBeInTheDocument()
    const confirm = within(dialog).getByRole('button', { name: 'Open to everyone' })
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: 'Opening the beta' } })
    expect(confirm).toBeDisabled() // reason alone is not enough: the slot acknowledgement is required
    fireEvent.click(within(dialog).getByRole('checkbox', { name: /use up the 6 slots/ }))
    expect(confirm).toBeEnabled()
    expect(calls.some((c) => c.method === 'PUT')).toBe(false)
    fireEvent.click(confirm)
    await waitFor(() => expect(calls.find((c) => c.method === 'PUT' && c.url.endsWith('/access/mode'))).toBeTruthy())
    const put = calls.find((c) => c.method === 'PUT')!
    expect(put.body).toEqual({ mode: 'everyone', reason: 'Opening the beta', confirm_slots_remaining: 6 })
    expect(await screen.findByText('Access is now everyone.')).toBeInTheDocument()
  })

  it('cancelling the confirmation changes nothing and returns focus', async () => {
    renderPage()
    const radio = await screen.findByRole('radio', { name: /Everyone/ })
    radio.focus()
    fireEvent.click(radio)
    const dialog = await screen.findByRole('dialog')
    expect(dialog.contains(document.activeElement)).toBe(true) // focus moved into the dialog
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(calls.some((c) => c.method === 'PUT')).toBe(false)
  })

  it('Escape closes the dialog', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('radio', { name: /Allowlist/ }))
    await screen.findByRole('dialog')
    fireEvent.keyDown(document, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })

  it('a stale slot number is refused by the server and the admin is told the new one', async () => {
    overrides['PUT /linked/access/mode'] = () => json({ detail: { code: 'confirmation_required', message: 'x', slots_remaining: 5 } }, 409)
    renderPage()
    fireEvent.click(await screen.findByRole('radio', { name: /Everyone/ }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: 'Opening the beta' } })
    fireEvent.click(within(dialog).getByRole('checkbox'))
    fireEvent.click(within(dialog).getByRole('button', { name: 'Open to everyone' }))
    expect(await within(dialog).findByText(/remaining slots changed to 5/)).toBeInTheDocument()
  })

  it('renders the connections as a table on desktop and stacked cards on mobile, with named actions', async () => {
    renderPage()
    const table = await screen.findByRole('table', { name: 'Linked brokerage connections', hidden: true })
    expect(table.closest('div.hidden.md\\:block')).not.toBeNull() // visible from md up
    const cards = screen.getByRole('list', { name: 'Linked brokerage connections', hidden: true })
    expect(cards.className).toContain('md:hidden') // visible only below md
    const items = within(cards).getAllByRole('listitem', { hidden: true })
    const card = items.find((i) => i.textContent?.includes('Fidelity'))!
    expect(card).toBeTruthy()
    for (const name of ['Sync Fidelity for alice', 'Disconnect Fidelity for alice', 'Details for Fidelity for alice']) {
      expect(within(card).getByRole('button', { name, hidden: true })).toBeInTheDocument()
      expect(within(table).getByRole('button', { name, hidden: true })).toBeInTheDocument()
    }
    expect(within(table).getByRole('columnheader', { name: /Last synced/, hidden: true })).toHaveAttribute('aria-sort', 'none')
  })

  it('shows no holdings, balances or market values in the connections table', async () => {
    renderPage()
    const table = await screen.findByRole('table', { name: 'Linked brokerage connections', hidden: true })
    const headers = within(table).getAllByRole('columnheader', { hidden: true }).map((h) => h.textContent?.toLowerCase() ?? '')
    expect(headers.join('|')).not.toMatch(/value|balance|cost|quantity|price/)
    expect(table.textContent).toContain('9') // holdings count only
  })

  it('disconnect confirm says it never frees a slot and sends the reason', async () => {
    renderPage()
    const table = await screen.findByRole('table', { name: 'Linked brokerage connections', hidden: true })
    fireEvent.click(within(table).getByRole('button', { name: 'Disconnect Fidelity for alice', hidden: true }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/never frees a connection slot/)).toBeInTheDocument()
    expect(within(dialog).getByText(/deletes the holdings and activity stored for this account/)).toBeInTheDocument()
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: 'User asked by email' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete data and disconnect' }))
    await waitFor(() => expect(calls.find((c) => c.url.endsWith('/connections/c1/disconnect'))).toBeTruthy())
    expect(calls.find((c) => c.url.endsWith('/connections/c1/disconnect'))!.body).toEqual({ reason: 'User asked by email' })
    expect(await screen.findByText(/Disconnected Fidelity for alice/)).toBeInTheDocument()
  })

  it('pending removals show the provider item id and a named retry action', async () => {
    renderPage()
    const table = await screen.findByRole('table', { name: 'Pending provider removals', hidden: true })
    expect(within(table).getByText('item-abc123')).toBeInTheDocument()
    fireEvent.click(within(table).getByRole('button', { name: 'Retry removal of plaid item item-abc123', hidden: true }))
    await waitFor(() => expect(calls.find((c) => c.url.endsWith('/pending-removals/r1/retry'))).toBeTruthy())
    expect(await screen.findByText(/Removed plaid item item-abc123/)).toBeInTheDocument()
  })

  it('adds a user to the allowlist by email or id', async () => {
    renderPage()
    const form = await screen.findByRole('form', { name: 'Add a user to the allowlist' })
    fireEvent.change(within(form).getByLabelText('Email or user id'), { target: { value: '42' } })
    fireEvent.change(within(form).getByLabelText(/Lifetime limit/), { target: { value: '3' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Add to allowlist' }))
    expect(await screen.findByText(/Give a reason/)).toBeInTheDocument()
    expect(calls.some((c) => c.method === 'PUT')).toBe(false)
    fireEvent.change(within(form).getByLabelText(/Reason/), { target: { value: 'Friend of the owner' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Add to allowlist' }))
    await waitFor(() => expect(calls.find((c) => c.method === 'PUT' && c.url.endsWith('/access/grants'))).toBeTruthy())
    expect(calls.find((c) => c.url.endsWith('/access/grants'))!.body).toEqual({ user_id: 42, limit_override: 3, reason: 'Friend of the owner' })
  })

  it('shows an error state with retry when the connections request fails', async () => {
    overrides['GET /linked/connections'] = () => json({ detail: 'boom' }, 500)
    renderPage()
    expect(await screen.findByText('boom', {}, { timeout: 4000 })).toBeInTheDocument()
  })

  it('shows empty states', async () => {
    overrides['GET /linked/connections'] = () => json({ items: [], total: 0, page: 1, page_size: 25 })
    overrides['GET /linked/pending-removals'] = () => json({ items: [] })
    overrides['GET /linked/activity'] = () => json({ items: [] })
    overrides['GET /linked/access'] = () => json({ ...access, grants: [] })
    renderPage()
    expect(await screen.findByText('No one has connected a brokerage yet.')).toBeInTheDocument()
    expect(await screen.findByText('No pending removals.')).toBeInTheDocument()
    expect(await screen.findByText(/No activity recorded yet/)).toBeInTheDocument()
    expect(await screen.findByText('No one is on the allowlist.')).toBeInTheDocument()
  })

  it('describes the default rule precisely, apart from the explicit modes', async () => {
    overrides['GET /linked/access'] = () => json({ ...access, default_rule: 'env_list', env_listed_count: 2 })
    renderPage()
    expect(await screen.findByText(/Not set\. Using the deployment list: only the 2 listed users can connect/)).toBeInTheDocument()
    expect(screen.getByText(/Not set\. Admins only\./)).toBeInTheDocument() // overview tile, from the overview payload
    for (const r of screen.getAllByRole('radio')) expect(r).not.toBeChecked()
  })

  it('masks emails and shows n/a lifetime for SnapTrade rows', async () => {
    overrides['GET /linked/connections'] = () => json({ ...conns, items: [{ ...conns.items[0], provider: 'snaptrade', user_budget_used: null, user_limit: null }] })
    const { container } = renderPage()
    await screen.findByRole('table', { name: 'Linked brokerage connections', hidden: true })
    expect(container.textContent).not.toContain('@example.com')
    expect(container.textContent).toContain('a•••@e•••.com')
    expect(screen.getAllByText('n/a').length).toBeGreaterThan(0)
  })

  it('changing a lifetime limit asks for a reason first', async () => {
    renderPage()
    const select = await screen.findAllByLabelText('Lifetime limit for bob', { selector: 'select' })
    fireEvent.change(select[0], { target: { value: '3' } })
    const dialog = await screen.findByRole('dialog')
    expect(calls.some((c) => c.method === 'PATCH')).toBe(false)
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: 'Needs two brokers' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Change limit' }))
    await waitFor(() => expect(calls.find((c) => c.method === 'PATCH')).toBeTruthy())
    expect(calls.find((c) => c.method === 'PATCH')!.body).toEqual({ limit_override: 3, reason: 'Needs two brokers' })
  })

  it('Escape does not close a dialog while its request is in flight', async () => {
    let release: (r: Response) => void = () => {}
    overrides['POST /linked/connections/c1/disconnect'] = () => new Promise<Response>((res) => { release = res }) as unknown as Response
    renderPage()
    const table = await screen.findByRole('table', { name: 'Linked brokerage connections', hidden: true })
    fireEvent.click(within(table).getByRole('button', { name: 'Disconnect Fidelity for alice', hidden: true }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: 'User asked by email' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete data and disconnect' }))
    await within(dialog).findByText('Working…')
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    release(json({ disconnected: true }))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })
})
