import { cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const nav = vi.hoisted(() => ({ replace: vi.fn() }))
const auth = vi.hoisted(() => ({ isAuthenticated: false, isLoading: false }))
vi.mock('next/navigation', () => ({ useRouter: () => nav }))
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => auth }))

import { signInGate, useRequireSignIn } from './useRequireSignIn'

beforeEach(() => {
  nav.replace.mockReset()
  auth.isAuthenticated = false
  auth.isLoading = false
})
afterEach(() => cleanup())

describe('signInGate', () => {
  it('waits while the session is being checked, whatever the stale auth flag says', () => {
    expect(signInGate(false, true)).toBe('checking')
    expect(signInGate(true, true)).toBe('checking')
  })
  it('redirects a settled signed-out visitor and allows a signed-in one', () => {
    expect(signInGate(false, false)).toBe('redirect')
    expect(signInGate(true, false)).toBe('allowed')
  })
})

describe('useRequireSignIn', () => {
  it('sends a signed-out visitor to /auth with a return path', () => {
    const { result } = renderHook(() => useRequireSignIn('/mlops'))
    expect(result.current).toBe('redirect')
    expect(nav.replace).toHaveBeenCalledWith('/auth?redirect=%2Fmlops')
  })

  it('does not redirect while auth is still loading', () => {
    auth.isLoading = true
    const { result } = renderHook(() => useRequireSignIn('/mlops'))
    expect(result.current).toBe('checking')
    expect(nav.replace).not.toHaveBeenCalled()
  })

  it('lets a signed-in user through without redirecting', () => {
    auth.isAuthenticated = true
    const { result } = renderHook(() => useRequireSignIn('/mlops'))
    expect(result.current).toBe('allowed')
    expect(nav.replace).not.toHaveBeenCalled()
  })

  it('redirects once loading settles to signed out', () => {
    auth.isLoading = true
    const { rerender } = renderHook(() => useRequireSignIn('/mlops'))
    expect(nav.replace).not.toHaveBeenCalled()
    auth.isLoading = false
    rerender()
    expect(nav.replace).toHaveBeenCalledTimes(1)
    expect(nav.replace).toHaveBeenCalledWith('/auth?redirect=%2Fmlops')
  })
})
