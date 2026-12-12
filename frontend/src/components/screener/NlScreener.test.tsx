import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState } from 'react'
import NlScreener from './NlScreener'
import {
  EMPTY_STATE, ScreenerApiError, editRangeChip, nlParamsToState, toSearchParams, type NlScreenResponse, type ScreenerState,
} from '@/lib/screener'

const SAMPLE: NlScreenResponse = {
  status: 'ok',
  query: 'large-cap tech with p/e under 25 and rising earnings',
  params: { mcap_min: '10', pe_max: '25', rev_growth_min: '0', sector: 'Technology' },
  notes: ['earnings growth is not a screener field; used revenue growth YoY above 0% instead'],
  source: 'llm',
  limit_per_day: 10,
  remaining_today: 9,
}

function Harness({ run, onState }: { run: (q: string) => Promise<NlScreenResponse>; onState?: (s: ScreenerState) => void }) {
  const [state, setState] = useState<ScreenerState>({ ...EMPTY_STATE, preset: 'value' })
  const c = { state, setState: (s: ScreenerState) => { setState(s); onState?.(s) } }
  return <NlScreener c={c} run={run} />
}

describe('nl screener helpers', () => {
  it('turns backend params into a fresh screen and drops what the client does not know', () => {
    const s = nlParamsToState({ ...SAMPLE.params, pe_min: 'abc', preset: 'value', bogus: '1', rsi_max: '500' })
    expect(toSearchParams(s).toString()).toBe('mcap_min=10&pe_max=25&rev_growth_min=0&sector=Technology')
    expect(s.preset).toBeUndefined()
  })

  it('edits a range chip within bounds only', () => {
    const s = nlParamsToState(SAMPLE.params)
    expect(editRangeChip(s, 'range:pe', '5', '20')?.ranges.pe).toEqual({ min: 5, max: 20 })
    expect(editRangeChip(s, 'range:pe', '', '')?.ranges.pe).toBeUndefined()
    expect(editRangeChip(s, 'range:pe', '30', '20')).toBeNull()
    expect(editRangeChip(s, 'range:pe', '-1', '')).toBeNull()
    expect(editRangeChip(s, 'sector', '1', '2')).toBeNull()
  })
})

describe('<NlScreener>', () => {
  afterEach(cleanup)

  it('runs the query, applies the screen and shows editable chips', async () => {
    const run = vi.fn().mockResolvedValue(SAMPLE)
    const onState = vi.fn()
    render(<Harness run={run} onState={onState} />)
    fireEvent.change(screen.getByLabelText('Describe the stocks you want'), { target: { value: SAMPLE.query } })
    fireEvent.click(screen.getByRole('button', { name: 'Screen' }))
    await screen.findByText("Here's what I understood")
    expect(run).toHaveBeenCalledWith(SAMPLE.query)
    expect(toSearchParams(onState.mock.calls[0][0]).toString()).toBe('mcap_min=10&pe_max=25&rev_growth_min=0&sector=Technology')
    const chips = screen.getByRole('list', { name: 'Parsed filters' })
    expect(chips.textContent).toContain('Market cap ≥ $10B')
    expect(chips.textContent).toContain('P/E ≤ 25x')
    expect(chips.textContent).toContain('Technology')
    expect(screen.getByText(/used revenue growth/)).toBeInTheDocument()
    expect(screen.getByText('9 AI searches left today. Repeated searches are free.')).toBeInTheDocument()

    // edit the P/E chip
    fireEvent.click(screen.getByRole('button', { name: 'Edit P/E ≤ 25x' }))
    fireEvent.change(screen.getByLabelText('P/E maximum'), { target: { value: '20' } })
    fireEvent.click(screen.getByRole('button', { name: 'Apply' }))
    await waitFor(() => expect(chips.textContent).toContain('P/E ≤ 20x'))
    expect(toSearchParams(onState.mock.calls.at(-1)![0]).get('pe_max')).toBe('20')

    // invalid edit is refused with a message
    fireEvent.click(screen.getByRole('button', { name: 'Edit P/E ≤ 20x' }))
    fireEvent.change(screen.getByLabelText('P/E minimum'), { target: { value: '50' } })
    fireEvent.click(screen.getByRole('button', { name: 'Apply' }))
    expect(screen.getByRole('alert').textContent).toContain('min ≤ max')
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

    // remove the sector chip
    fireEvent.click(screen.getByRole('button', { name: 'Remove Technology' }))
    await waitFor(() => expect(chips.textContent).not.toContain('Technology'))
  })

  it('labels a keyword fallback honestly', async () => {
    const run = vi.fn().mockResolvedValue({ ...SAMPLE, source: 'rules', fallback_reason: 'AI budget for today is used up', remaining_today: undefined })
    render(<Harness run={run} />)
    fireEvent.click(screen.getByRole('button', { name: /large-cap tech/ }))
    await screen.findByText('Keyword match')
    expect(screen.getByText(/AI budget for today is used up; used a simple keyword match instead/)).toBeInTheDocument()
  })

  it('shows sign-in and quota errors without touching the screen', async () => {
    const onState = vi.fn()
    const run = vi.fn().mockRejectedValueOnce(new ScreenerApiError('Sign in to search in plain English.', 401))
      .mockRejectedValueOnce(new ScreenerApiError('Daily limit reached for this AI feature (10/day on the free tier).', 429))
    render(<Harness run={run} onState={onState} />)
    const input = screen.getByLabelText('Describe the stocks you want')
    fireEvent.change(input, { target: { value: 'cheap banks' } })
    fireEvent.submit(input.closest('form')!)
    expect((await screen.findByRole('alert')).textContent).toContain('Sign in')
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/auth')
    fireEvent.submit(input.closest('form')!)
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('Daily limit reached'))
    expect(onState).not.toHaveBeenCalled()
  })
})
