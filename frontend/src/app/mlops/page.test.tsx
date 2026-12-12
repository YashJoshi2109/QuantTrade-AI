import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const nav = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn() }))
const auth = vi.hoisted(() => ({ isAuthenticated: false, isLoading: false }))
vi.mock('next/navigation', () => ({ useRouter: () => nav, usePathname: () => '/mlops' }))
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => auth }))
// The shells are not under test; stand-ins make "did the gated view mount?" observable.
vi.mock('@/components/AppLayout', () => ({ default: ({ children }: { children: unknown }) => <div data-testid="desktop-mlops">{children as never}</div> }))
vi.mock('@/components/layout/MobileMLOps', () => ({ default: () => <div data-testid="mobile-mlops" /> }))
vi.mock('@/components/layout/BottomNav', () => ({ default: () => null }))

import MLOpsDashboard from './page'

beforeEach(() => {
  nav.replace.mockReset()
  auth.isAuthenticated = false
  auth.isLoading = false
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 401 })))
  // The signed-in desktop view opens the live run stream.
  vi.stubGlobal('EventSource', vi.fn(() => ({ close: vi.fn() })))
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('/mlops sign-in gate', () => {
  it('sends a signed-out visitor to /auth and renders no MLOps view', () => {
    render(<MLOpsDashboard />)
    expect(nav.replace).toHaveBeenCalledWith('/auth?redirect=%2Fmlops')
    expect(screen.queryByTestId('desktop-mlops')).toBeNull()
    expect(screen.queryByTestId('mobile-mlops')).toBeNull()
    expect(screen.getByLabelText('Loading MLOps')).toBeTruthy()
    expect(fetch).not.toHaveBeenCalled()
    expect(EventSource).not.toHaveBeenCalled()
  })

  it('shows only the placeholder while the session is checked (no flash, no redirect yet)', () => {
    auth.isLoading = true
    render(<MLOpsDashboard />)
    expect(nav.replace).not.toHaveBeenCalled()
    expect(screen.queryByTestId('desktop-mlops')).toBeNull()
    expect(screen.queryByTestId('mobile-mlops')).toBeNull()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('renders the desktop and phone views for a signed-in user', () => {
    auth.isAuthenticated = true
    render(<MLOpsDashboard />)
    expect(nav.replace).not.toHaveBeenCalled()
    expect(screen.getByTestId('desktop-mlops')).toBeTruthy()
    expect(screen.getByTestId('mobile-mlops')).toBeTruthy()
  })
})
