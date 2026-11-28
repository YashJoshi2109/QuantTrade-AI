import { describe, expect, it } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { nextScrollDirection, useScrollDirection } from '@/lib/useScrollDirection'

describe('nextScrollDirection', () => {
  const up = { dir: 'up' as const, anchor: 100 }

  it('stays up near the top of the page', () => {
    expect(nextScrollDirection({ dir: 'down', anchor: 500 }, 40).dir).toBe('up')
  })

  it('ignores jitter below the threshold', () => {
    expect(nextScrollDirection(up, 105).dir).toBe('up')
    expect(nextScrollDirection({ dir: 'down', anchor: 400 }, 395).dir).toBe('down')
  })

  it('flips to down after the threshold and back up after scrolling up', () => {
    const down = nextScrollDirection(up, 130)
    expect(down).toEqual({ dir: 'down', anchor: 130 })
    const further = nextScrollDirection(down, 600)
    expect(further).toEqual({ dir: 'down', anchor: 600 })
    expect(nextScrollDirection(further, 580).dir).toBe('up')
  })
})

describe('useScrollDirection', () => {
  it('reports the window scroll direction', () => {
    const raf = window.requestAnimationFrame
    window.requestAnimationFrame = (cb: FrameRequestCallback) => {
      cb(0)
      return 0
    }
    const { result } = renderHook(() => useScrollDirection())
    expect(result.current).toBe('up')
    act(() => {
      Object.defineProperty(window, 'scrollY', { value: 400, configurable: true })
      window.dispatchEvent(new Event('scroll'))
    })
    expect(result.current).toBe('down')
    act(() => {
      Object.defineProperty(window, 'scrollY', { value: 300, configurable: true })
      window.dispatchEvent(new Event('scroll'))
    })
    expect(result.current).toBe('up')
    window.requestAnimationFrame = raf
  })
})
