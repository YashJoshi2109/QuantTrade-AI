import { test, expect } from '@playwright/test'
import { mockSignedIn, mockSignedOut } from './fixtures/auth'

// MLOps is for signed-in accounts only (desktop and phone; both projects run this file).

test.describe('MLOps Page', () => {
  test('signed-out visitor is sent to sign-in and returns to /mlops', async ({ page }) => {
    await mockSignedOut(page)
    await page.goto('/mlops')
    await page.waitForURL(/\/auth\?redirect=%2Fmlops/, { timeout: 10_000 })
    expect(new URL(page.url()).searchParams.get('redirect')).toBe('/mlops')
  })

  test('signed-out visitor never sees MLOps content before the redirect', async ({ page }) => {
    await mockSignedOut(page)
    const mlopsData: string[] = []
    page.on('request', (req) => {
      if (/\/api\/v1\/(mlops|internal\/ml)\//.test(req.url())) mlopsData.push(req.url())
    })
    await page.goto('/mlops')
    await page.waitForURL(/\/auth/, { timeout: 10_000 })
    expect(mlopsData).toEqual([])
    await expect(page.getByText(/MLOps Command Center|MLOps Center/i)).toHaveCount(0)
  })

  test('signed-in member stays on /mlops', async ({ page }) => {
    await mockSignedIn(page)
    await page.goto('/mlops')
    await expect(page).toHaveURL(/\/mlops$/)
    const title = await page.title()
    expect(title).toMatch(/QuantTrade|MLOps/i)
  })

  test('signed-in member sees the tab bar', async ({ page }) => {
    await mockSignedIn(page)
    await page.goto('/mlops')
    await expect(page.getByRole('button', { name: /overview/i }).first()).toBeVisible({ timeout: 10_000 })
  })
})
