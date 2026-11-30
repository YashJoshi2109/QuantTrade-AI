import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { MouseEvent, PointerEvent } from 'react'

/** Presses this soon after the region appears belong to the gesture that opened it. */
export const PRESS_SETTLE_MS = 400

/**
 * Pointer clicks inside a freshly swapped-in region count only when the press
 * itself started inside the region, after it appeared, as a single click.
 *
 * Why: when a step replaces its content in place (broker picker to consent),
 * the second click of a double click, or a quick repeat click, lands on
 * whatever is now under the pointer. Reproduced in Brave/Chromium with real
 * mouse events: it checked the consent box. Keyboard and programmatic
 * activation (click detail 0) are not pointer gestures and always pass.
 * So does a click that arrives with no press at all once the settle window is
 * over: that is how voice control and switch control activate things.
 *
 * `onSwallow` runs whenever a click is cancelled, so the region can tell the
 * person to try again. Spread the returned handlers on the region's root element.
 */
export function usePressGuard(settleMs: number = PRESS_SETTLE_MS, onSwallow?: () => void) {
  const shownAt = useRef<number | null>(null)
  const armed = useRef(false)
  const pressSeen = useRef(false)
  const swallowRef = useRef(onSwallow)
  swallowRef.current = onSwallow
  useEffect(() => {
    shownAt.current = performance.now()
  }, [])
  const sinceShown = () => (shownAt.current === null ? 0 : performance.now() - shownAt.current)

  const onPointerDownCapture = useCallback((e: PointerEvent) => {
    pressSeen.current = true
    armed.current = e.isPrimary !== false && sinceShown() >= settleMs
  }, [settleMs])

  const onMouseDownCapture = useCallback((e: MouseEvent) => {
    if (e.detail > 1) armed.current = false // continues a multi-click that began before
  }, [])

  // One press allows one click. The disarm waits for the end of the task so a
  // label can still forward its click to its checkbox.
  const disarmSoon = useCallback(() => {
    setTimeout(() => { armed.current = false; pressSeen.current = false }, 0)
  }, [])

  const onClickCapture = useCallback((e: MouseEvent) => {
    if (e.detail === 0) return
    if (armed.current) {
      disarmSoon()
      return
    }
    if (!pressSeen.current && sinceShown() >= settleMs) return // assistive activation, no pointer press
    swallowRef.current?.()
    e.preventDefault() // also cancels the label forwarding the click to its checkbox
    e.stopPropagation()
  }, [disarmSoon])

  return useMemo(
    () => ({ onPointerDownCapture, onMouseDownCapture, onPointerUpCapture: disarmSoon, onClickCapture }),
    [onPointerDownCapture, onMouseDownCapture, disarmSoon, onClickCapture],
  )
}

/** False for the settle window after mount, then true. Drives a "not live yet" cue. */
export function usePressSettled(settleMs: number = PRESS_SETTLE_MS): boolean {
  const [settled, setSettled] = useState(false)
  useEffect(() => {
    const t = setTimeout(() => setSettled(true), settleMs)
    return () => clearTimeout(t)
  }, [settleMs])
  return settled
}
