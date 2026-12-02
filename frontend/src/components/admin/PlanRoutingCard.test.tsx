import { cleanup, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { PlanRoutingData } from '@/components/admin/PlanRoutingCard'

let payload: PlanRoutingData | undefined

vi.mock('@/components/admin/AdminUI', async (orig) => ({
  ...(await orig<typeof import('@/components/admin/AdminUI')>()),
  useAdminQuery: () => ({ data: payload, error: null, refetch: () => {} }),
}))

import { brakeText, PlanRoutingCard } from '@/components/admin/PlanRoutingCard'

const base: PlanRoutingData = {
  window_hours: 24, available: true,
  feature: { on: true, model: 'claude-haiku-5-5', rollout_pct: 25, fallback: 'paid' },
  brake: { open: false },
  groups: [
    { bucket: 'paid', model: 'claude-sonnet-5', answers: 120, postcheck_pass_rate: 0.975, median_latency_ms: 5200, fallbacks: 2, errors: 0, truncated: 0, est_cost_usd: 3.9, est_cost_per_answer_usd: 0.0325 },
    { bucket: 'free_model', model: 'claude-haiku-5-5', answers: 40, postcheck_pass_rate: 0.95, median_latency_ms: 2100, fallbacks: 3, errors: 1, truncated: 2, est_cost_usd: 0.07, est_cost_per_answer_usd: 0.00175 },
    { bucket: 'free_control', model: 'claude-sonnet-5', answers: 90, postcheck_pass_rate: null, median_latency_ms: null, fallbacks: 0, errors: 0, truncated: 0, est_cost_usd: null, est_cost_per_answer_usd: null },
  ],
}

afterEach(() => { cleanup(); payload = undefined })

describe('PlanRoutingCard', () => {
  it('shows the rollout settings, the brake and one row per bucket and model (desktop table and mobile cards)', () => {
    payload = base
    render(<PlanRoutingCard />)
    expect(screen.getByText('Free-user model rollout')).toBeTruthy()
    expect(screen.getByText('On · 25%')).toBeTruthy()
    expect(screen.getAllByText('claude-haiku-5-5').length).toBeGreaterThan(1)       // settings line + row(s)
    expect(screen.getByText('armed')).toBeTruthy()
    const table = screen.getByRole('table')
    const rows = within(table).getAllByRole('row')
    expect(rows).toHaveLength(4)                                                    // header + 3 groups
    expect(within(rows[2]).getByText('Free: cheaper model')).toBeTruthy()
    expect(within(rows[2]).getByText('95.0%')).toBeTruthy()
    expect(within(rows[2]).getByText('$0.0018')).toBeTruthy()
    expect(within(rows[3]).getAllByText('—').length).toBeGreaterThan(0)             // missing values are dashes, not zeros
    const mobile = screen.getByTestId('plan-routing-mobile')
    expect(within(mobile).getAllByRole('listitem')).toHaveLength(3)
    expect(within(mobile).getAllByText('Per answer')).toHaveLength(3)             // mobile shows cost per answer too
    expect(within(rows[2]).getByText('2')).toBeTruthy()                           // empty / cut count
  })

  it('shows an open brake with its reason', () => {
    payload = { ...base, brake: { open: true, seconds_left: 1500, stage: 2, reason: 'post-check failure rate 20% vs control 2%' } }
    render(<PlanRoutingCard />)
    expect(screen.getByText('Brake open')).toBeTruthy()
    expect(screen.getByText(/OPEN, 25 min left, stage 2: post-check failure rate 20% vs control 2%/)).toBeTruthy()
  })

  it('says off when the feature is off, and empty when nothing was routed', () => {
    payload = { ...base, groups: [], feature: { on: false, model: null, rollout_pct: 0, fallback: 'paid' } }
    render(<PlanRoutingCard />)
    expect(screen.getByText('Off')).toBeTruthy()
    expect(screen.getByText('not set')).toBeTruthy()
    expect(screen.getByText('No routed answers in the last 24 hours.')).toBeTruthy()
  })

  it('brakeText', () => {
    expect(brakeText({ open: false })).toBe('armed')
    expect(brakeText({ open: true, seconds_left: 30 })).toBe('OPEN, 1 min left, stage 1')
    expect(brakeText({ open: true, permanent: true, reason: 'x' })).toBe('OFF until an operator resets it: x')
    expect(brakeText({ open: true, available: false })).toContain('state unavailable')
    expect(brakeText({ open: false, confirming: true })).toContain('confirming')
    expect(brakeText({ open: false, baseline_stale: true })).toContain('baseline stale')
    expect(brakeText({ open: false, relative_skipped: 'relative check skipped: control n=4' })).toContain('control n=4')
  })
})
