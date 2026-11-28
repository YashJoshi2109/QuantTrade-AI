'use client'

import { useEffect, useState } from 'react'

export type ScrollDirection = 'up' | 'down'

export interface ScrollDirectionOptions {
  /** Pixels of travel before the direction flips (ignores jitter). Default 8. */
  threshold?: number
  /** Always report 'up' while within this many px of the top. Default 64. */
  topOffset?: number
}

/**
 * Pure reducer behind useScrollDirection, exported for tests.
 * Returns the next direction and the new anchor (scroll position where the
 * current direction started).
 */
export function nextScrollDirection(
  prev: { dir: ScrollDirection; anchor: number },
  y: number,
  { threshold = 8, topOffset = 64 }: ScrollDirectionOptions = {},
): { dir: ScrollDirection; anchor: number } {
  if (y <= topOffset) return { dir: 'up', anchor: y }
  const delta = y - prev.anchor
  if (prev.dir === 'up') {
    if (delta > threshold) return { dir: 'down', anchor: y }
    // keep the anchor at the lowest point seen while going up
    return { dir: 'up', anchor: Math.min(prev.anchor, y) }
  }
  if (delta < -threshold) return { dir: 'up', anchor: y }
  return { dir: 'down', anchor: Math.max(prev.anchor, y) }
}

/**
 * Window scroll direction, throttled to one update per animation frame.
 * Used to collapse secondary header rows on scroll-down and bring them back
 * on scroll-up (mobile chrome). SSR-safe: starts as 'up'.
 */
export function useScrollDirection(options: ScrollDirectionOptions = {}): ScrollDirection {
  const { threshold = 8, topOffset = 64 } = options
  const [dir, setDir] = useState<ScrollDirection>('up')

  useEffect(() => {
    if (typeof window === 'undefined') return
    let state = { dir: 'up' as ScrollDirection, anchor: window.scrollY }
    let frame = 0
    const onScroll = () => {
      if (frame) return
      frame = window.requestAnimationFrame(() => {
        frame = 0
        state = nextScrollDirection(state, window.scrollY, { threshold, topOffset })
        setDir((d) => (d === state.dir ? d : state.dir))
      })
    }
    window.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      window.removeEventListener('scroll', onScroll)
      if (frame) window.cancelAnimationFrame(frame)
    }
  }, [threshold, topOffset])

  return dir
}
