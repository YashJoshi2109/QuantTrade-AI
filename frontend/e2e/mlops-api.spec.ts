import { test, expect } from '@playwright/test'

// MLOps data is for signed-in accounts only: an anonymous call must get 401.
// (Signed-in 200s are covered by backend/tests/test_mlops_auth.py.)

const PAGE_ENDPOINTS = [
  '/api/v1/mlops/status',
  '/api/v1/mlops/overview',
  '/api/v1/mlops/models',
  '/api/v1/mlops/monitoring/alerts',
  '/api/v1/mlops/features/symbols',
  '/api/v1/mlops/governance/summary',
  '/api/v1/internal/ml/runs?limit=20',
  '/api/v1/internal/ml/dashboard',
  '/api/v1/internal/ml/health',
  '/api/v1/internal/ml/models/versions',
  '/api/v1/internal/ml/config/effective',
]

test.describe('MLOps API Integration', () => {
  test.describe.configure({ mode: 'serial' })
  test.setTimeout(90_000)

  const baseURL = process.env.BACKEND_URL || 'http://localhost:8000'

  test.beforeAll(async ({ request }) => {
    // Warm up the route so connection/middleware init costs hit beforeAll, not the test
    await request.get(`${baseURL}/api/v1/mlops/overview`, { timeout: 60_000 }).catch(() => {})
  })

  for (const path of PAGE_ENDPOINTS) {
    test(`anonymous ${path} is 401`, async ({ request }) => {
      const response = await request.get(`${baseURL}${path}`, { timeout: 55_000 })
      expect(response.status()).toBe(401)
    })
  }

  test('mlops experiments compare endpoint is reachable (not shadowed)', async ({ request }) => {
    // Previously shadowed by /{run_id}; 401 (auth first) means the route exists, 404 would mean shadowed.
    const response = await request.get(`${baseURL}/api/v1/mlops/experiments/compare`, { timeout: 30_000 })
    expect(response.status()).not.toBe(404)
  })
})
