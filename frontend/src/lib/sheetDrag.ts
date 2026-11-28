/**
 * Drag-to-dismiss math for BottomSheet. Pure, so it is unit-tested apart
 * from the gesture layer.
 */

/** Flick speed (px/s, downward) that dismisses regardless of distance. */
export const DISMISS_VELOCITY = 500
/** Fraction of sheet height dragged down that dismisses on release. */
export const DISMISS_FRACTION = 0.3
/** Absolute distance (px) that always dismisses, for very tall sheets. */
export const DISMISS_DISTANCE_MAX = 160
/** Upward drags are damped by this factor so the sheet feels attached. */
export const RUBBER_BAND = 0.18

/**
 * Decide on release whether the sheet should close.
 * offsetY: px dragged (positive = down). velocityY: px/s (positive = down).
 */
export function shouldDismiss(offsetY: number, velocityY: number, sheetHeight: number): boolean {
  if (!Number.isFinite(offsetY) || !Number.isFinite(velocityY)) return false
  // Fast flick down closes, but a flick that ends above the rest point does not.
  if (velocityY >= DISMISS_VELOCITY && offsetY > 0) return true
  // A fast flick back up always keeps it open.
  if (velocityY <= -DISMISS_VELOCITY) return false
  const h = Number.isFinite(sheetHeight) && sheetHeight > 0 ? sheetHeight : 400
  const threshold = Math.min(h * DISMISS_FRACTION, DISMISS_DISTANCE_MAX)
  return offsetY >= threshold
}

/** Visual offset for a raw drag: 1:1 downward, rubber-banded upward. */
export function dragOffset(rawY: number): number {
  if (!Number.isFinite(rawY)) return 0
  return rawY >= 0 ? rawY : rawY * RUBBER_BAND
}

/** Backdrop opacity while dragging: fades out as the sheet goes down. */
export function backdropOpacity(offsetY: number, sheetHeight: number): number {
  const h = sheetHeight > 0 ? sheetHeight : 400
  const t = Math.max(0, Math.min(1, offsetY / h))
  return 1 - t
}
