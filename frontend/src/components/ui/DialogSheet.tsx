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

export function Sheet({ open, onClose, side, label, children, panelClassName = 'bg-white dark:bg-[#0f1520]', className, dismissible, escapable, backdropGuardKey }: {
  open: boolean
  onClose: () => void
  side: 'right' | 'bottom'
  label: string
  children: ReactNode
  /** Panel background. Must be opaque: dark-mode surface tokens are transparent. */
  panelClassName?: string
  /** Extra panel classes (opt-in, e.g. a fixed height). */
  className?: string
  /** See BottomSheet: false blocks backdrop, Escape and drag dismissal. */
  dismissible?: boolean
  /** See BottomSheet: Escape still closes while dismissible is false. */
  escapable?: boolean
  /** See BottomSheet: opt-in guarded backdrop for step-by-step content. */
  backdropGuardKey?: string | number
}) {
  return (
    <BottomSheet open={open} onClose={onClose} side={side} label={label} panelClassName={panelClassName} className={className} dismissible={dismissible} escapable={escapable} backdropGuardKey={backdropGuardKey}>
      {children}
    </BottomSheet>
  )
}
