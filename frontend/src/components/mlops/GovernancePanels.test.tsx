import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import GovernancePanels from './GovernancePanels'
import { allowedDecisions, centralTime, statusTone, type GovernanceSummary, type Proposal } from '@/lib/mlGovernance'

const fetchMock = vi.fn()

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const PROPOSAL: Proposal = {
  proposal_id: 'prop-20261203T220000-abc1234567', kind: 'rollback', model_name: 'lstm_h7', target_version_id: null,
  summary: 'Monitoring breach on lstm_h7 v2: realized_quality', reason: 'realized_quality: breach: IC below 0.05',
  status: 'evidence_attached', opened_by: 'monitoring-job', opened_by_kind: 'automated',
  created_at: '2026-12-03T22:00:00+00:00', missing_evidence: [], monitoring_report_id: 'mon-1', approval: null,
}

const SUMMARY: GovernanceSummary = {
  model_name: 'lstm_h7',
  serving: { model_name: 'lstm_h7', status: 'governed', reason: 'live version resolved', governed: true,
    version_id: 'v2', artifact_sha256: 'a'.repeat(64), pointer_revision: 2 },
  edge: { state: 'pending', key: 'model:lstm_h7:production', pointer_version: 'v2',
    last_sync: { status: 'failed', error: 'ConnectionError: unreachable' } },
  monitoring: {
    report_id: 'mon-1', model_name: 'lstm_h7', version_id: 'v2', created_at: '2026-12-03T22:00:00+00:00',
    status: 'breach', reasons: ['realized_quality: breach: information coefficient -0.2100 < 0.05'],
    dataset_ref: { status: 'not_recorded' },
    metrics: { checks: { freshness: { status: 'ok' }, realized_quality: { status: 'breach' } } },
    thresholds: { monitoring_config_status: 'provisional' },
  },
  proposals: [PROPOSAL],
}

const NOT_LIVE: GovernanceSummary = {
  ...SUMMARY,
  serving: { model_name: 'lstm_h7', status: 'no_pointer', governed: false, version_id: null, artifact_sha256: null,
    pointer_revision: null, reason: 'no model version has been promoted' },
  edge: { state: 'no_pointer', key: 'model:lstm_h7:production', pointer_version: null, last_sync: null },
  monitoring: null, proposals: [],
}

beforeEach(() => {
  fetchMock.mockReset()
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

describe('governance helpers', () => {
  it('offers approve only when the evidence is complete, and never offers execute', () => {
    expect(allowedDecisions({ status: 'opened', missing_evidence: ['justification'] })).toEqual(['reject'])
    expect(allowedDecisions({ status: 'evidence_attached', missing_evidence: ['gate_report'] })).toEqual(['reject'])
    expect(allowedDecisions({ status: 'evidence_attached', missing_evidence: [] })).toEqual(['approve', 'reject'])
    for (const status of ['approved', 'rejected', 'executed', 'withdrawn'] as const) {
      expect(allowedDecisions({ status, missing_evidence: [] })).toEqual([])
    }
  })

  it('maps statuses to tones and shows times in US Central', () => {
    expect(statusTone('breach')).toBe('bad')
    expect(statusTone('not_evaluated')).toBe('warn')
    expect(statusTone('governed')).toBe('ok')
    expect(centralTime('2026-12-03T22:00:00+00:00')).toMatch(/Dec 3, 4:00 PM CST/)
    expect(centralTime(null)).toBe('--')
  })
})

describe('GovernancePanels', () => {
  it.each([false, true])('shows the live version, edge drift, the breach and the proposal (compact=%s)', async (compact) => {
    fetchMock.mockResolvedValue(jsonResponse(SUMMARY))
    render(<GovernancePanels compact={compact} />)
    expect(await screen.findByText('Serving v2')).toBeTruthy()
    expect(String(fetchMock.mock.calls[0][0])).toContain('/api/v1/mlops/governance/summary?model=lstm_h7')
    expect(screen.getByText(/The edge key does not match the pointer/)).toBeTruthy()
    expect(screen.getByText('realized quality: breach')).toBeTruthy()
    expect(screen.getByText(/A breach never changes the live model by itself/)).toBeTruthy()
    expect(screen.getByText(/thresholds provisional/)).toBeTruthy()
    expect(screen.getByText('Monitoring breach on lstm_h7 v2: realized_quality')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Approve' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Reject' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: /execute|promote|roll ?back/i })).toBeNull()
  })

  it.each([false, true])('says plainly when no governed model is served (compact=%s)', async (compact) => {
    fetchMock.mockResolvedValue(jsonResponse(NOT_LIVE))
    render(<GovernancePanels compact={compact} />)
    expect(await screen.findByText('No governed model is being served')).toBeTruthy()
    expect(screen.getByText(/Predictions answer "not ready"; no other file is used/)).toBeTruthy()
    expect(screen.getByText(/No monitoring report yet/)).toBeTruthy()
    expect(screen.getByText(/only a person can approve it/)).toBeTruthy()
  })

  it('needs a reason, posts the decision without naming an approver, then reloads', async () => {
    fetchMock.mockResolvedValue(jsonResponse(SUMMARY))
    render(<GovernancePanels />)
    const approve = await screen.findByRole('button', { name: 'Approve' }) as HTMLButtonElement
    expect(approve.disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('Reason for the decision'), { target: { value: 'live IC is negative' } })
    expect(approve.disabled).toBe(false)
    fetchMock.mockClear()
    fetchMock.mockResolvedValueOnce(jsonResponse({ status: 'approved' }))
    fetchMock.mockResolvedValue(jsonResponse({ ...SUMMARY, proposals: [{ ...PROPOSAL, status: 'approved',
      approval: { approved_by: 'owner@example.invalid', approved_at: '2026-12-03T22:05:00+00:00', reason: 'live IC is negative' } }] }))
    fireEvent.click(approve)
    await waitFor(() => expect(screen.getByText(/Approved, not executed/)).toBeTruthy())
    const [url, init] = fetchMock.mock.calls[0]
    expect(String(url)).toContain(`/api/v1/mlops/governance/proposals/${PROPOSAL.proposal_id}/approve`)
    expect(init.method).toBe('POST')
    expect(init.credentials).toBe('include')
    expect(JSON.parse(init.body)).toEqual({ reason: 'live IC is negative' })
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
  })

  it('shows the server refusal when a decision is not allowed', async () => {
    fetchMock.mockResolvedValue(jsonResponse(SUMMARY))
    render(<GovernancePanels />)
    fireEvent.change(await screen.findByLabelText('Reason for the decision'), { target: { value: 'not convinced' } })
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: 'only a human may reject a proposal' }, 403))
    fireEvent.click(screen.getByRole('button', { name: 'Reject' }))
    expect((await screen.findByRole('alert')).textContent).toContain('only a human may reject a proposal')
  })

  it('tells a non-admin that the section is admin only', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ detail: 'Admin only' }, 403))
    render(<GovernancePanels />)
    expect(await screen.findByText('Model governance is visible to admins only.')).toBeTruthy()
  })
})
