import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const plaid = vi.hoisted(() => ({ open: vi.fn(), config: null as null | Record<string, any> }))
vi.mock('react-plaid-link', () => ({
  usePlaidLink: (config: Record<string, any>) => {
    plaid.config = config
    return { open: plaid.open, ready: true, error: null }
  },
}))
const nav = vi.hoisted(() => ({ replace: vi.fn() }))
vi.mock('next/navigation', () => ({ useRouter: () => nav }))

import LinkedOAuthPage from './page'
import { LinkedApiError, linkedApi } from '@/lib/linked'

const wrap = () =>
  render(<QueryClientProvider client={new QueryClient()}><LinkedOAuthPage /></QueryClientProvider>)

beforeEach(() => { plaid.open.mockReset(); nav.replace.mockReset() })
afterEach(() => { cleanup(); window.sessionStorage.clear(); vi.restoreAllMocks() })

function savedUpdate(slug = 'other') {
  window.sessionStorage.setItem('qt.linked.linkToken', 'link-u')
  window.sessionStorage.setItem('qt.linked.brokerSlug', slug)
  window.sessionStorage.setItem('qt.linked.connectionId', 'c1')
}

describe('/linked/oauth', () => {
  it('opens Link exactly once with the saved token and redirect uri', async () => {
    window.sessionStorage.setItem('qt.linked.linkToken', 'link-1')
    window.sessionStorage.setItem('qt.linked.brokerSlug', 'fidelity')
    wrap()
    await screen.findByRole('button', { name: /Continue to Plaid/ })
    expect(plaid.open).toHaveBeenCalledTimes(1)
    expect(plaid.config?.token).toBe('link-1')
    expect(plaid.config?.receivedRedirectUri).toBe(window.location.href)
  })

  it('update mode syncs the repaired connection before redirecting', async () => {
    const sync = vi.spyOn(linkedApi, 'sync').mockResolvedValue({ holdings: 3, transactions: 0, status: 'active' })
    savedUpdate('')
    wrap()
    await screen.findByRole('button', { name: /Continue to Plaid/ })
    await act(async () => { await plaid.config!.onSuccess('public-x', {}) })
    await waitFor(() => expect(nav.replace).toHaveBeenCalledWith('/portfolio#linked'))
    expect(sync).toHaveBeenCalledWith('c1')
    expect(sync.mock.invocationCallOrder[0]).toBeLessThan(nav.replace.mock.invocationCallOrder[0])
  })

  it('update mode shows a failed sync instead of redirecting', async () => {
    vi.spyOn(linkedApi, 'sync').mockResolvedValue({ holdings: 0, transactions: 0, status: 'login_required' })
    savedUpdate()
    wrap()
    await screen.findByRole('button', { name: /Continue to Plaid/ })
    await act(async () => { await plaid.config!.onSuccess('public-x', {}) })
    expect(await screen.findByRole('alert')).toHaveTextContent(/sign in/i)
    expect(nav.replace).not.toHaveBeenCalled()
    expect(screen.getByRole('link', { name: /Settings/ })).toHaveAttribute('href', '/settings#brokerage')
  })

  it('offers Start again when the token is gone', async () => {
    wrap()
    const link = await screen.findByRole('link', { name: 'Start again' })
    expect(link).toHaveAttribute('href', '/settings#brokerage')
    expect(plaid.open).not.toHaveBeenCalled()
  })

  it('closing Plaid shows a message and keeps the button to open it again', async () => {
    window.sessionStorage.setItem('qt.linked.linkToken', 'link-1')
    window.sessionStorage.setItem('qt.linked.brokerSlug', 'fidelity')
    wrap()
    await screen.findByRole('button', { name: /Continue to Plaid/ })
    act(() => plaid.config!.onExit(null, {}))
    expect(await screen.findByText(/^Plaid closed before you finished\./)).toHaveAttribute('role', 'status')
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('a spent-token failure offers Start again, which clears the saved session', async () => {
    window.sessionStorage.setItem('qt.linked.linkToken', 'link-1')
    window.sessionStorage.setItem('qt.linked.brokerSlug', 'fidelity')
    wrap()
    await screen.findByRole('button', { name: /Continue to Plaid/ })
    vi.spyOn(linkedApi, 'exchange').mockRejectedValue(new LinkedApiError('x', 409, 'persist_failed'))
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    fireEvent.click(await screen.findByRole('button', { name: 'Start again' }))
    expect(window.sessionStorage.getItem('qt.linked.linkToken')).toBeNull()
  })

  it('after any exchange failure the spent token is dropped and only Start again remains', async () => {
    window.sessionStorage.setItem('qt.linked.linkToken', 'link-1')
    window.sessionStorage.setItem('qt.linked.brokerSlug', 'fidelity')
    wrap()
    await screen.findByRole('button', { name: /Continue to Plaid/ })
    vi.spyOn(linkedApi, 'exchange').mockRejectedValue(new LinkedApiError('x', 502, 'provider_error'))
    await act(async () => { await plaid.config!.onSuccess('pt', { institution: { institution_id: 'i', name: 'F' } }) })
    expect(await screen.findByRole('button', { name: 'Start again' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Continue to Plaid/ })).toBeNull()
    expect(window.sessionStorage.getItem('qt.linked.linkToken')).toBeNull()
  })
})
