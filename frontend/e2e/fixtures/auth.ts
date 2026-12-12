import type { Page } from '@playwright/test'

/**
 * Signed-in session for e2e without a real account: answers the frontend's
 * session check (`/api/v1/auth/session`) with a member, so pages gated on
 * `useAuth()` render their signed-in view. Backend data calls are untouched
 * and may still 401 against a real API, which pages already handle.
 */
export const E2E_USER = {
  id: 999001,
  email: 'e2e-member@example.com',
  username: 'e2e-member',
  full_name: 'E2E Member',
  avatar_url: null,
  is_verified: true,
  created_at: '2026-01-01T00:00:00Z',
  is_admin: false,
}

export async function mockSignedIn(page: Page, user = E2E_USER) {
  await page.route('**/api/v1/auth/session', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ authenticated: true, user }) }),
  )
}

export async function mockSignedOut(page: Page) {
  await page.context().clearCookies()
  await page.route('**/api/v1/auth/session', (route) =>
    route.fulfill({ status: 401, contentType: 'application/json', body: JSON.stringify({ detail: 'Not authenticated' }) }),
  )
}
