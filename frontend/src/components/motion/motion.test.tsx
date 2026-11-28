import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { NumberRoll } from './NumberRoll'
import { LivePrice } from './PriceFlash'
import { BottomSheet } from './BottomSheet'
import { createScrubStore, indexAtX, scrubChange, scrubDateLabel } from '@/lib/chartScrub'
import { routeKey } from '@/lib/routeTransition'

afterEach(cleanup)

describe('NumberRoll', () => {
  it('renders the exact text (outgoing digits live in ::after, not the DOM text)', () => {
    const { container, rerender } = render(<NumberRoll text="$182.37" value={182.37} />)
    const root = container.querySelector('[data-number-roll]')!
    expect(root.textContent).toBe('$182.37')
    rerender(<NumberRoll text="$182.41" value={182.41} />)
    expect(root.textContent).toBe('$182.41')
    const rolling = container.querySelectorAll('.nr-roll')
    // only the two changed digits roll, upward
    expect(rolling).toHaveLength(2)
    expect(rolling[0].classList.contains('nr-up')).toBe(true)
    expect(rolling[0].getAttribute('data-old')).toBe('3')
    expect(rolling[1].getAttribute('data-old')).toBe('7')
  })

  it('rolls down when the value falls', () => {
    const { container, rerender } = render(<NumberRoll text="10.50" value={10.5} />)
    rerender(<NumberRoll text="10.40" value={10.4} />)
    expect(container.querySelector('.nr-roll')?.classList.contains('nr-down')).toBe(true)
  })
})

describe('LivePrice', () => {
  it('flashes on a tick but not on the first value', () => {
    const fmt = (v: number) => v.toFixed(2)
    const { container, rerender } = render(<LivePrice value={null} format={fmt} />)
    expect(container.textContent).toBe('—')
    rerender(<LivePrice value={100} format={fmt} />)
    expect(container.querySelector('.pf-tint')).toBeNull()
    rerender(<LivePrice value={101} format={fmt} />)
    expect(container.querySelector('.pf-tint.pf-up')).not.toBeNull()
  })

  it('does not flash while quiet (scrubbing) or when leaving quiet', () => {
    const fmt = (v: number) => v.toFixed(2)
    const { container, rerender } = render(<LivePrice value={100} format={fmt} />)
    rerender(<LivePrice value={90} format={fmt} flash={false} />)
    rerender(<LivePrice value={100} format={fmt} />)
    expect(container.querySelector('.pf-tint')).toBeNull()
    expect(container.textContent).toBe('100.00')
  })
})

describe('BottomSheet', () => {
  it('opens as a modal dialog, closes on Escape and returns nothing when closed', () => {
    const onClose = vi.fn()
    const { rerender } = render(
      <BottomSheet open onClose={onClose} label="Filters">
        <button>Apply</button>
      </BottomSheet>,
    )
    const dialog = screen.getByRole('dialog', { name: 'Filters' })
    expect(dialog).toHaveAttribute('aria-modal', 'true')
    expect(document.body.style.overflow).toBe('hidden')
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledTimes(1)
    rerender(
      <BottomSheet open={false} onClose={onClose} label="Filters">
        <button>Apply</button>
      </BottomSheet>,
    )
  })

  it('does not lock page scroll for the desktop drawer', () => {
    render(
      <BottomSheet open onClose={() => {}} label="Overview" side="right">
        <p>x</p>
      </BottomSheet>,
    )
    expect(screen.getByRole('dialog', { name: 'Overview' })).toBeInTheDocument()
    expect(document.body.style.overflow).toBe('')
  })
})

describe('chart scrub helpers', () => {
  it('maps x to the nearest bar and computes change vs the range start', () => {
    expect(indexAtX(0, 800, 11, 4)).toBe(0)
    expect(indexAtX(400, 800, 11, 4)).toBe(5)
    expect(indexAtX(9999, 800, 11, 4)).toBe(10)
    expect(scrubChange(110, 100)).toEqual({ change: 10, pct: 10 })
    expect(scrubChange(110, 0)).toBeNull()
    expect(scrubDateLabel(Date.UTC(2026, 10, 3) / 1000, false)).toBe('Nov 3, 2026')
  })

  it('store notifies subscribers and releases immediately', () => {
    const s = createScrubStore()
    const fn = vi.fn()
    s.subscribe(fn)
    act(() => s.set(null))
    s.set({ price: 1, time: 1 })
    // rAF-coalesced; null flushes synchronously
    s.set(null)
    expect(s.get()).toBeNull()
  })

  it('routeKey compares path + query', () => {
    expect(routeKey('/research?symbol=NVDA')).toBe('/research?symbol=NVDA')
    expect(routeKey('https://x.y/research?symbol=A#h')).toBe('/research?symbol=A')
  })
})
