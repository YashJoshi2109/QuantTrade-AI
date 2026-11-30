import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PRESS_SETTLE_MS } from '@/lib/pressGuard'
import { BottomSheet } from './BottomSheet'

let now = 0
beforeEach(() => {
  now = 10_000
  vi.spyOn(performance, 'now').mockImplementation(() => now)
})
afterEach(() => { cleanup(); vi.restoreAllMocks() })

const backdrop = () => screen.getByRole('dialog').previousElementSibling as HTMLElement
function press(el: Element) {
  fireEvent.pointerDown(el, { isPrimary: true })
  fireEvent.mouseDown(el)
  fireEvent.pointerUp(el, { isPrimary: true })
  fireEvent.mouseUp(el)
  fireEvent.click(el, { detail: 1 })
}

describe('BottomSheet default behaviour is unchanged', () => {
  it('closes on backdrop mousedown', () => {
    const onClose = vi.fn()
    render(<BottomSheet open onClose={onClose} label="x"><p>a</p></BottomSheet>)
    fireEvent.mouseDown(backdrop())
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})

describe('BottomSheet dismissible={false}', () => {
  it('ignores backdrop and Escape', () => {
    const onClose = vi.fn()
    render(<BottomSheet open onClose={onClose} label="x" dismissible={false}><p>a</p></BottomSheet>)
    fireEvent.mouseDown(backdrop())
    press(backdrop())
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(onClose).not.toHaveBeenCalled()
  })
})

describe('BottomSheet backdropGuardKey', () => {
  it('does not close on mousedown, so the click cannot fall through to the page', () => {
    const onClose = vi.fn()
    render(<BottomSheet open onClose={onClose} label="x" backdropGuardKey="a"><p>a</p></BottomSheet>)
    now += PRESS_SETTLE_MS + 10
    fireEvent.pointerDown(backdrop())
    fireEvent.mouseDown(backdrop())
    expect(onClose).not.toHaveBeenCalled()
    fireEvent.click(backdrop(), { detail: 1 })
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('ignores a press that arrives just after the key changes, then works again', () => {
    const onClose = vi.fn()
    const { rerender } = render(<BottomSheet open onClose={onClose} label="x" backdropGuardKey="pick"><p>a</p></BottomSheet>)
    now += PRESS_SETTLE_MS + 10
    rerender(<BottomSheet open onClose={onClose} label="x" backdropGuardKey="consent"><p>b</p></BottomSheet>)
    now += 100
    press(backdrop())
    expect(onClose).not.toHaveBeenCalled()
    now += PRESS_SETTLE_MS
    press(backdrop())
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})
