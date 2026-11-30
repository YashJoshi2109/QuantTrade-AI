import { useCallback, useEffect, useMemo, useRef } from 'react'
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
 *
 * Spread the returned handlers on the region's root element.
 */
export function usePressGuard(settleMs: number = PRESS_SETTLE_MS) {
  const shownAt = useRef<number | null>(null)
  const armed = useRef(false)
  useEffect(() => {
    shownAt.current = performance.now()
  }, [])

  const onPointerDownCapture = useCallback((e: PointerEvent) => {
    const since = shownAt.current === null ? 0 : performance.now() - shownAt.current
    armed.current = e.isPrimary !== false && since >= settleMs
  }, [settleMs])

  const onMouseDownCapture = useCallback((e: MouseEvent) => {
    if (e.detail > 1) armed.current = false // continues a multi-click that began before
  }, [])

  // One press allows one click. The disarm waits for the end of the task so a
  // label can still forward its click to its checkbox.
  const disarmSoon = useCallback(() => {
    setTimeout(() => { armed.current = false }, 0)
  }, [])

  const onClickCapture = useCallback((e: MouseEvent) => {
    if (e.detail === 0) return
    if (armed.current) {
      disarmSoon()
      return
    }
    e.preventDefault() // also cancels the label forwarding the click to its checkbox
    e.stopPropagation()
  }, [disarmSoon])

  return useMemo(
    () => ({ onPointerDownCapture, onMouseDownCapture, onPointerUpCapture: disarmSoon, onClickCapture }),
    [onPointerDownCapture, onMouseDownCapture, disarmSoon, onClickCapture],
  )
}
