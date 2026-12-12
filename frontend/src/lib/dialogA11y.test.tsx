import { cleanup, fireEvent, render } from '@testing-library/react'
import { useRef } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useDialogA11y } from './dialogA11y'

function Dialog({ onClose = () => {} }: { onClose?: () => void }) {
  const ref = useRef<HTMLDivElement>(null)
  useDialogA11y(ref, true, onClose)
  return (
    <div>
      <button>outside</button>
      <div ref={ref} tabIndex={-1} role="dialog" aria-label="d">
        <button>first</button>
        <button>last</button>
      </div>
    </div>
  )
}

beforeEach(() => {
  // jsdom has no layout: treat every attached element as visible.
  vi.spyOn(HTMLElement.prototype, 'offsetParent', 'get').mockImplementation(function (this: HTMLElement) {
    return this.parentElement
  })
})
afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('useDialogA11y focus trap', () => {
  it('wraps Tab from the last control to the first', () => {
    const { getByText } = render(<Dialog />)
    getByText('last').focus()
    fireEvent.keyDown(document, { key: 'Tab' })
    expect(getByText('first')).toHaveFocus()
  })

  it('pulls focus back in when it escaped the dialog (Tab)', () => {
    const { getByText } = render(<Dialog />)
    getByText('outside').focus()
    fireEvent.keyDown(document, { key: 'Tab' })
    expect(getByText('first')).toHaveFocus()
  })

  it('pulls focus back in to the last control on Shift+Tab', () => {
    const { getByText } = render(<Dialog />)
    ;(document.activeElement as HTMLElement).blur()
    expect(document.body).toHaveFocus()
    fireEvent.keyDown(document, { key: 'Tab', shiftKey: true })
    expect(getByText('last')).toHaveFocus()
  })

  it('Escape still closes', () => {
    const onClose = vi.fn()
    render(<Dialog onClose={onClose} />)
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})
