import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'

import GateExperimentsPanels from './GateExperimentsPanels'
import { gateVectorSummary, icBars, type ExperimentsStatus, type ShadowStatus } from '@/lib/mlopsStatus'

afterEach(() => cleanup())

const VEC = [false, false, true, true, true, true, true, true, true, false]

const EXPERIMENTS: ExperimentsStatus = {
  status: 'ok', source: 'postgres',
  experiments: [{
    id: 'gate-20261128T120000-abcd1234-ef0123', source: 'local', created_at: '2026-11-28T12:00:00Z',
    best_variant: 'pit_composite', gates_passed: 7, verdict: 'NOT_READY', robust: false,
    mean_ic: 0.0123, ic_tstat: 1.41, placebo_ic: -0.0004, ff5_residual_ic: 0.0061, gate_vector: VEC,
    n_symbols: 2075, date_min: '2011-01-03', date_max: '2026-10-29',
    robustness: { n_runs: 15, min_gates: 6, max_gates: 7, ic_min: 0.010, ic_max: 0.014 },
  }],
}

const NO_SHADOW: ShadowStatus = { status: 'empty', series: [], empty_reason: 'The shadow scorer has not run yet.' }

describe('gate vector helpers', () => {
  it('summarizes passes and names the failed checks in gate order', () => {
    expect(gateVectorSummary(VEC)).toEqual({ passed: 7, total: 10, failed: ['IC', 'Hit', 'Regime'] })
  })

  it('draws IC bars above and below a zero line', () => {
    const { bars, zeroY } = icBars([{ date: 'a', ic: 0.1 }, { date: 'b', ic: -0.05 }, { date: 'c', ic: null }], 100, 40)
    expect(bars).toHaveLength(2)
    expect(bars[0].positive && bars[0].y + bars[0].h === zeroY).toBe(true)
    expect(!bars[1].positive && bars[1].y === zeroY).toBe(true)
  })
})

describe('GateExperimentsPanels', () => {
  it.each([false, true])('shows the run, its gate vector and the honest verdict (compact=%s)', (compact) => {
    render(<GateExperimentsPanels experiments={EXPERIMENTS} shadow={NO_SHADOW} compact={compact} />)
    expect(screen.getByText('pit_composite')).toBeTruthy()
    expect(screen.getByText('NOT READY')).toBeTruthy()
    expect(screen.getByRole('img', { name: /7 of 10 gate checks passed; failed: IC, Hit, Regime/ })).toBeTruthy()
    expect(screen.getByText(/IC \+0\.0123/)).toBeTruthy()
    expect(screen.getByText(/15 re-runs: 6–7\/10/)).toBeTruthy()
    expect(screen.getByText('The shadow scorer has not run yet.')).toBeTruthy()
  })

  it('charts live IC when closed windows exist', () => {
    render(<GateExperimentsPanels experiments={EXPERIMENTS} shadow={{
      status: 'ok', model_id: 'pit_composite@x', series: [{ date: '2026-10-01', ic: 0.04 }, { date: '2026-10-02', ic: -0.02 }],
      mean_ic: 0.01, ic_days: 2, last_score_date: '2026-11-27',
    }} />)
    expect(screen.getByRole('img', { name: /Live 20-day IC for 2 score dates, mean \+0\.0100/ })).toBeTruthy()
  })

  it('explains an empty experiments list', () => {
    render(<GateExperimentsPanels experiments={{ status: 'empty', experiments: [], empty_reason: 'No gate-pipeline run has been recorded yet.' }} />)
    expect(screen.getByText('No gate-pipeline run has been recorded yet.')).toBeTruthy()
  })
})
