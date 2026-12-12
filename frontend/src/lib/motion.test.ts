import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  DURATION,
  EASE,
  MOTION_CSS_VARS,
  STAGGER_MS,
  cssEase,
  durationMs,
  durationS,
  spring,
  staggerDelayMs,
  tapFeedback,
  tween,
} from './motion'
import { backdropOpacity, dragOffset, shouldDismiss, DISMISS_VELOCITY } from './sheetDrag'
import { moveDirection, rollCells } from './numberRoll'

function mockReducedMotion(reduced: boolean) {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: (q: string) => ({
      matches: reduced && q.includes('reduce'),
      media: q,
      addEventListener: () => {},
      removeEventListener: () => {},
    }),
  })
}

describe('motion tokens', () => {
  it('has the agreed durations and easings', () => {
    expect(DURATION).toEqual({ instant: 80, fast: 140, base: 220, slow: 320, chart: 600 })
    expect(EASE.standard).toEqual([0.2, 0, 0, 1])
    expect(EASE.exit).toEqual([0.4, 0, 1, 1])
    expect(EASE.emphasized).toEqual([0.16, 1, 0.3, 1])
    expect(STAGGER_MS).toBe(16)
  })

  it('zeroes durations under reduced motion', () => {
    expect(durationMs('slow')).toBe(320)
    expect(durationMs('slow', true)).toBe(0)
    expect(durationS('chart')).toBe(0.6)
    expect(tween('fast', 'exit', true).duration).toBe(0)
    expect(spring('sheet', true)).toEqual({ duration: 0 })
    expect(spring('sheet')).toMatchObject({ type: 'spring' })
  })

  it('caps stagger and skips it when reduced', () => {
    expect(staggerDelayMs(0)).toBe(0)
    expect(staggerDelayMs(3)).toBe(48)
    expect(staggerDelayMs(100)).toBe(12 * 16)
    expect(staggerDelayMs(5, true)).toBe(0)
  })

  it('mirrors tokens as CSS vars', () => {
    expect(cssEase('standard')).toBe('cubic-bezier(0.2, 0, 0, 1)')
    expect(MOTION_CSS_VARS['--motion-base']).toBe('220ms')
    expect(MOTION_CSS_VARS['--ease-emphasized']).toBe('cubic-bezier(0.16, 1, 0.3, 1)')
  })
})

describe('tapFeedback', () => {
  afterEach(() => {
    // @ts-expect-error test cleanup
    delete navigator.vibrate
  })

  it('vibrates 8ms when supported', () => {
    mockReducedMotion(false)
    const vibrate = vi.fn(() => true)
    Object.defineProperty(navigator, 'vibrate', { configurable: true, value: vibrate })
    expect(tapFeedback()).toBe(true)
    expect(vibrate).toHaveBeenCalledWith(8)
  })

  it('is a no-op without vibrate, under reduced motion, or when it throws', () => {
    mockReducedMotion(false)
    expect(tapFeedback()).toBe(false)
    Object.defineProperty(navigator, 'vibrate', {
      configurable: true,
      value: () => {
        throw new Error('blocked')
      },
    })
    expect(tapFeedback()).toBe(false)
    const vibrate = vi.fn(() => true)
    Object.defineProperty(navigator, 'vibrate', { configurable: true, value: vibrate })
    mockReducedMotion(true)
    expect(tapFeedback()).toBe(false)
    expect(vibrate).not.toHaveBeenCalled()
  })
})

describe('BottomSheet drag logic', () => {
  it('dismisses past 30% of height or 160px', () => {
    expect(shouldDismiss(100, 0, 300)).toBe(true) // 90 threshold
    expect(shouldDismiss(80, 0, 300)).toBe(false)
    expect(shouldDismiss(159, 0, 900)).toBe(false) // capped at 160
    expect(shouldDismiss(160, 0, 900)).toBe(true)
  })

  it('dismisses on a fast downward flick, not on an upward one', () => {
    expect(shouldDismiss(20, DISMISS_VELOCITY, 600)).toBe(true)
    expect(shouldDismiss(-5, DISMISS_VELOCITY + 100, 600)).toBe(false)
    expect(shouldDismiss(150, -DISMISS_VELOCITY, 300)).toBe(false)
  })

  it('ignores garbage input', () => {
    expect(shouldDismiss(Number.NaN, 0, 300)).toBe(false)
    expect(shouldDismiss(200, 0, 0)).toBe(true) // falls back to 400 -> 120 threshold
  })

  it('rubber-bands upward drags and fades the backdrop', () => {
    expect(dragOffset(50)).toBe(50)
    expect(dragOffset(-100)).toBeCloseTo(-18)
    expect(backdropOpacity(0, 400)).toBe(1)
    expect(backdropOpacity(200, 400)).toBe(0.5)
    expect(backdropOpacity(-50, 400)).toBe(1)
    expect(backdropOpacity(800, 400)).toBe(0)
  })
})

describe('NumberRoll digit diff', () => {
  it('marks only changed digits', () => {
    const cells = rollCells('$182.41', '$182.37')
    expect(cells.map((c) => c.char).join('')).toBe('$182.41')
    expect(cells.filter((c) => c.changed).map((c) => c.char)).toEqual(['4', '1'])
    expect(cells.find((c) => c.char === '.')?.isDigit).toBe(false)
  })

  it('keys from the right so decimals stay aligned when length grows', () => {
    const prev = rollCells('$99.50')
    const next = rollCells('$100.25', '$99.50')
    expect(next.at(-1)?.key).toBe(prev.at(-1)?.key)
    expect(next.at(-3)?.char).toBe('.')
    expect(next.at(-3)?.key).toBe(prev.at(-3)?.key)
    expect(next[0].changed).toBe(true) // new leading cell
  })

  it('reports nothing changed on first render', () => {
    expect(rollCells('1,234.5').every((c) => !c.changed)).toBe(true)
    expect(rollCells('7').at(0)?.digit).toBe(7)
  })

  it('computes move direction', () => {
    expect(moveDirection(2, 1)).toBe(1)
    expect(moveDirection(1, 2)).toBe(-1)
    expect(moveDirection(1, 1)).toBe(0)
    expect(moveDirection(1, null)).toBe(0)
    expect(moveDirection(Number.NaN, 1)).toBe(0)
  })
})
