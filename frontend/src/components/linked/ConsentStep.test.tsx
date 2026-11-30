import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReactNode } from 'react'

vi.mock('react-plaid-link', () => ({ usePlaidLink: () => ({ open: vi.fn(), ready: true, error: null }) }))
vi.mock('snaptrade-react', () => ({ SnapTradeReact: () => null }))

import ConnectFlow from './ConnectFlow'
import ConsentStep from './ConsentStep'
import { linkedApi, type Broker } from '@/lib/linked'

/*
 * Real-browser finding (Brave/Chromium, reproduced with Playwright real mouse
 * events): picking a broker swaps the consent step in under the pointer, so the
 * second click of a double click (or a quick repeat click) lands on the consent
 * checkbox label and checks it. These tests replay that event sequence.
 */

const brokers: Broker[] = [{ slug: 'fidelity', name: 'Fidelity', provider: 'plaid', status: 'available' }]
let now = 0

function wrap(ui: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>)
}

/** One physical mouse click as Chromium delivers it. clickCount > 1 = part of a multi-click. */
function mouseClick(el: Element, clickCount = 1) {
  fireEvent.pointerDown(el, { isPrimary: true, button: 0 })
  fireEvent.mouseDown(el, { detail: clickCount, button: 0 })
  fireEvent.pointerUp(el, { isPrimary: true, button: 0 })
  fireEvent.mouseUp(el, { detail: clickCount, button: 0 })
  fireEvent.click(el, { detail: clickCount, button: 0 })
}

beforeEach(() => {
  now = 10_000
  vi.spyOn(performance, 'now').mockImplementation(() => now)
  window.matchMedia = ((q: string) => ({
    matches: true, media: q, addEventListener: () => {}, removeEventListener: () => {},
    addListener: () => {}, removeListener: () => {}, onchange: null, dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
  vi.spyOn(linkedApi, 'brokers').mockResolvedValue(brokers)
  vi.spyOn(linkedApi, 'connections').mockResolvedValue([])
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('ConsentStep needs a deliberate action', () => {
  it('ignores the second click of a double click that picked the broker', async () => {
    const consent = vi.spyOn(linkedApi, 'consent').mockResolvedValue(undefined)
    wrap(<ConnectFlow open onClose={() => {}} />)
    const row = await screen.findByRole('button', { name: /Fidelity/ })
    now += 1_000
    mouseClick(row, 1)
    const label = await screen.findByText('I understand and agree.')
    mouseClick(label, 2) // same physical double click, now over the consent label
    expect(screen.getByRole('checkbox')).not.toBeChecked()
    expect(screen.getByRole('button', { name: 'Agree and Continue' })).toBeDisabled()
    expect(consent).not.toHaveBeenCalled()
  })

  it('ignores a click whose press began before the step mounted', () => {
    const onAgree = vi.fn()
    render(<ConsentStep provider="plaid" onAgree={onAgree} />)
    fireEvent.click(screen.getByText('I understand and agree.'), { detail: 1 }) // no press seen here
    expect(screen.getByRole('checkbox')).not.toBeChecked()
  })

  it('ignores presses in the first moments after the step appears', () => {
    render(<ConsentStep provider="plaid" onAgree={() => {}} />)
    now += 100
    mouseClick(screen.getByRole('checkbox'))
    expect(screen.getByRole('checkbox')).not.toBeChecked()
  })

  it('accepts a deliberate click on the checkbox label, then on Agree and Continue', async () => {
    const onAgree = vi.fn()
    render(<ConsentStep provider="plaid" onAgree={onAgree} />)
    now += 1_000
    mouseClick(screen.getByText('I understand and agree.'))
    expect(screen.getByRole('checkbox')).toBeChecked()
    await new Promise((r) => setTimeout(r, 0)) // next task, as for a real second click
    mouseClick(screen.getByRole('button', { name: 'Agree and Continue' }), 2) // second click of a double click
    expect(onAgree).not.toHaveBeenCalled()
    mouseClick(screen.getByRole('button', { name: 'Agree and Continue' }))
    expect(onAgree).toHaveBeenCalledTimes(1)
  })

  it('tells the person to tap again when a click is swallowed, and clears it once checked', async () => {
    render(<ConsentStep provider="plaid" onAgree={() => {}} />)
    now += 100
    mouseClick(screen.getByRole('checkbox'))
    expect(screen.getByText('Tap the box again to agree.')).toBeInTheDocument()
    expect(screen.getByText('Tap the box again to agree.').closest('[role="status"]')).not.toBeNull()
    expect(screen.getByRole('checkbox')).not.toBeDisabled()
    now += 1_000
    mouseClick(screen.getByRole('checkbox'))
    expect(screen.getByRole('checkbox')).toBeChecked()
    expect(screen.queryByText('Tap the box again to agree.')).toBeNull()
  })

  it('accepts a click with no press (voice or switch control) once settled', () => {
    render(<ConsentStep provider="plaid" onAgree={() => {}} />)
    now += 1_000
    fireEvent.click(screen.getByRole('checkbox'), { detail: 1 })
    expect(screen.getByRole('checkbox')).toBeChecked()
  })

  it('shows a busy state: label, aria-busy, status line, controls disabled', () => {
    render(<ConsentStep provider="plaid" busy onAgree={() => {}} onBack={() => {}} />)
    const btn = screen.getByRole('button', { name: 'Connecting…' })
    expect(btn).toHaveAttribute('aria-busy', 'true')
    expect(btn).toBeDisabled()
    expect(screen.getByRole('checkbox')).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Back' })).toBeDisabled()
    expect(screen.getByText('Connecting to your brokerage')).toHaveAttribute('role', 'status')
  })

  it('accepts keyboard activation', () => {
    const onAgree = vi.fn()
    render(<ConsentStep provider="plaid" onAgree={onAgree} />)
    fireEvent.click(screen.getByRole('checkbox')) // Space on a focused checkbox: detail 0
    expect(screen.getByRole('checkbox')).toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: 'Agree and Continue' }))
    expect(onAgree).toHaveBeenCalledTimes(1)
  })

  it('the picker ignores a click carried over from the control that opened it', async () => {
    const consent = vi.spyOn(linkedApi, 'consent')
    wrap(<ConnectFlow open onClose={() => {}} />)
    const row = await screen.findByRole('button', { name: /Fidelity/ })
    mouseClick(row, 2) // second click of the double click on "Connect a brokerage"
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(consent).not.toHaveBeenCalled()
  })

  it('starts unchecked every time the step is shown, including after Back', async () => {
    wrap(<ConnectFlow open onClose={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: /Fidelity/ }))
    fireEvent.click(await screen.findByRole('checkbox'))
    expect(screen.getByRole('checkbox')).toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))
    fireEvent.click(await screen.findByRole('button', { name: /Fidelity/ }))
    expect(await screen.findByRole('checkbox')).not.toBeChecked()
    expect(screen.getByRole('button', { name: 'Agree and Continue' })).toBeDisabled()
  })
})
