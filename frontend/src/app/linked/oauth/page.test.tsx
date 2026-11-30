import { cleanup, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const plaid = vi.hoisted(() => ({ open: vi.fn(), config: null as null | Record<string, any> }))
vi.mock('react-plaid-link', () => ({
  usePlaidLink: (config: Record<string, any>) => {
    plaid.config = config
    return { open: plaid.open, ready: true, error: null }
  },
}))
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn() }) }))

import LinkedOAuthPage from './page'

const wrap = () =>
  render(<QueryClientProvider client={new QueryClient()}><LinkedOAuthPage /></QueryClientProvider>)

beforeEach(() => plaid.open.mockReset())
afterEach(() => { cleanup(); window.sessionStorage.clear() })

describe('/linked/oauth', () => {
  it('opens Link exactly once with the saved token and redirect uri', async () => {
    window.sessionStorage.setItem('qt.linked.linkToken', 'link-1')
    window.sessionStorage.setItem('qt.linked.brokerSlug', 'fidelity')
    wrap()
    await screen.findByRole('button', { name: /Open Plaid/ })
    expect(plaid.open).toHaveBeenCalledTimes(1)
    expect(plaid.config?.token).toBe('link-1')
    expect(plaid.config?.receivedRedirectUri).toBe(window.location.href)
  })

  it('offers Start again when the token is gone', async () => {
    wrap()
    const link = await screen.findByRole('link', { name: 'Start again' })
    expect(link).toHaveAttribute('href', '/settings#brokerage')
    expect(plaid.open).not.toHaveBeenCalled()
  })
})
