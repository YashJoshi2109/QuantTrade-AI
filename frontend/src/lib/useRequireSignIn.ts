'use client'

/**
 * Signed-in-only pages: send a signed-out visitor to /auth and bring them back.
 *
 * Shared by the desktop and phone views of a page so both gate the same way.
 * Until the auth check settles, and while the redirect is in flight, the page
 * must render a neutral placeholder: nothing behind the gate is shown or
 * fetched, so there is no flash of signed-in content before the bounce.
 */

import { useEffect } from 'react'
import { useRouter } from 'next/navigation'
import { useAuth } from '@/contexts/AuthContext'
import { signInHref } from './authRedirect'

export type SignInGate = 'checking' | 'redirect' | 'allowed'

/** Pure decision, so it can be tested without React. */
export function signInGate(isAuthenticated: boolean, isLoading: boolean): SignInGate {
  if (isLoading) return 'checking'
  return isAuthenticated ? 'allowed' : 'redirect'
}

/**
 * Gate the current page behind sign-in. Returns the gate state; render the
 * page only when it is `'allowed'`.
 */
export function useRequireSignIn(returnTo: string): SignInGate {
  const { isAuthenticated, isLoading } = useAuth()
  const router = useRouter()
  const gate = signInGate(isAuthenticated, isLoading)

  useEffect(() => {
    if (gate === 'redirect') router.replace(signInHref(returnTo))
  }, [gate, returnTo, router])

  return gate
}
