import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PRESS_SETTLE_MS, usePressGuard } from './pressGuard'

let now = 0
function Probe({ onClick, onSwallow }: { onClick: () => void; onSwallow?: () => void }) {
  const guard = usePressGuard(PRESS_SETTLE_MS, onSwallow)
  return <div {...guard}><button onClick={onClick}>go</button></div>
}
function press(el: Element, detail = 1) {
  fireEvent.pointerDown(el, { isPrimary: true, button: 0 })
  fireEvent.mouseDown(el, { detail, button: 0 })
  fireEvent.pointerUp(el, { isPrimary: true, button: 0 })
  fireEvent.mouseUp(el, { detail, button: 0 })
  fireEvent.click(el, { detail, button: 0 })
}
beforeEach(() => {
  now = 10_000
  vi.spyOn(performance, 'now').mockImplementation(() => now)
})
afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('usePressGuard', () => {
  it('swallows a press inside the settle window and reports it', () => {
    const onClick = vi.fn(), onSwallow = vi.fn()
    render(<Probe onClick={onClick} onSwallow={onSwallow} />)
    now += 100
    press(screen.getByText('go'))
    expect(onClick).not.toHaveBeenCalled()
    expect(onSwallow).toHaveBeenCalledTimes(1)
  })

  it('lets a deliberate press through after the settle window', () => {
    const onClick = vi.fn(), onSwallow = vi.fn()
    render(<Probe onClick={onClick} onSwallow={onSwallow} />)
    now += PRESS_SETTLE_MS + 10
    press(screen.getByText('go'))
    expect(onClick).toHaveBeenCalledTimes(1)
    expect(onSwallow).not.toHaveBeenCalled()
  })

  it('cancels a click with no press inside the settle window', () => {
    const onClick = vi.fn(), onSwallow = vi.fn()
    render(<Probe onClick={onClick} onSwallow={onSwallow} />)
    fireEvent.click(screen.getByText('go'), { detail: 1 })
    expect(onClick).not.toHaveBeenCalled()
    expect(onSwallow).toHaveBeenCalledTimes(1)
  })

  it('allows a click with no press once the settle window has passed (voice or switch control)', () => {
    const onClick = vi.fn()
    render(<Probe onClick={onClick} />)
    now += PRESS_SETTLE_MS + 10
    fireEvent.click(screen.getByText('go'), { detail: 1 })
    expect(onClick).toHaveBeenCalledTimes(1)
  })

  it('still cancels the second click of a multi-click after the window', () => {
    const onClick = vi.fn()
    render(<Probe onClick={onClick} />)
    now += PRESS_SETTLE_MS + 10
    press(screen.getByText('go'), 2)
    expect(onClick).not.toHaveBeenCalled()
  })

  it('keyboard activation (detail 0) always works', () => {
    const onClick = vi.fn(), onSwallow = vi.fn()
    render(<Probe onClick={onClick} onSwallow={onSwallow} />)
    fireEvent.click(screen.getByText('go'))
    expect(onClick).toHaveBeenCalledTimes(1)
    expect(onSwallow).not.toHaveBeenCalled()
  })
})
