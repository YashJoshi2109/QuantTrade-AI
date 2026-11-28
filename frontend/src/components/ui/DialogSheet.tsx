'use client'

/**
 * Modal side drawer (desktop) / bottom sheet (mobile). Shared by the Screener and the
 * Earnings / Dividends calendars. Built on components/motion/BottomSheet: animated in
 * and out, drag-to-dismiss on the bottom variant, Esc closes, Tab stays inside, focus
 * returns to the opener on close; the element marked `data-autofocus` gets focus on open.
 */
import type { ReactNode } from 'react'
import { BottomSheet } from '@/components/motion/BottomSheet'

export { useDialogA11y } from '@/lib/dialogA11y'

export function Sheet({ open, onClose, side, label, children, panelClassName = 'bg-white dark:bg-[#0f1520]' }: {
  open: boolean
  onClose: () => void
  side: 'right' | 'bottom'
  label: string
  children: ReactNode
  /** Panel background. Must be opaque: dark-mode surface tokens are transparent. */
  panelClassName?: string
}) {
  return (
    <BottomSheet open={open} onClose={onClose} side={side} label={label} panelClassName={panelClassName}>
      {children}
    </BottomSheet>
  )
}
