'use client'

/**
 * Modal dialog keyboard behaviour shared by every sheet and drawer:
 * Esc closes, Tab stays inside, focus returns to the opener on close, and the
 * element marked `data-autofocus` (else the dialog itself) gets focus on open.
 */
import { useEffect, useRef, type RefObject } from 'react'

export const FOCUSABLE =
  'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea,[tabindex]:not([tabindex="-1"])'

export function useDialogA11y(
  ref: RefObject<HTMLElement | null>,
  open: boolean,
  onClose: () => void,
  opts: { autoFocus?: boolean } = {},
) {
  const closeRef = useRef(onClose)
  closeRef.current = onClose
  const autoFocus = opts.autoFocus ?? true
  useEffect(() => {
    if (!open) return
    const opener = document.activeElement as HTMLElement | null
    const el = ref.current
    if (autoFocus) {
      const first = el?.querySelector<HTMLElement>('[data-autofocus]') ?? el
      first?.focus({ preventScroll: true })
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        closeRef.current()
        return
      }
      if (e.key !== 'Tab' || !el) return
      const items = Array.from(el.querySelectorAll<HTMLElement>(FOCUSABLE)).filter((n) => n.offsetParent !== null)
      if (!items.length) {
        e.preventDefault()
        return
      }
      const a = items[0]
      const z = items[items.length - 1]
      // Focus can end up outside the dialog (the focused control was removed
      // when a step changed, or a third-party widget closed). Pull it back in.
      if (!el.contains(document.activeElement)) {
        e.preventDefault()
        ;(e.shiftKey ? z : a).focus()
        return
      }
      if (e.shiftKey && (document.activeElement === a || document.activeElement === el)) {
        e.preventDefault()
        z.focus()
      } else if (!e.shiftKey && document.activeElement === z) {
        e.preventDefault()
        a.focus()
      }
    }
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('keydown', onKey)
      opener?.focus?.({ preventScroll: true })
    }
  }, [open, ref, autoFocus])
}

/** Lock page scroll while a modal is open. */
export function useScrollLock(active: boolean) {
  useEffect(() => {
    if (!active) return
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    return () => {
      document.body.style.overflow = prev
    }
  }, [active])
}
