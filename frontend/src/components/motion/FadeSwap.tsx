'use client'

/**
 * Skeleton -> content crossfade inside one fixed box. Both layers share a
 * single grid cell, so the swap never changes layout (no CLS); give the
 * wrapper the content's size (min-h, h-*). Content that is ready on the first
 * render shows immediately, with no animation.
 */
import { AnimatePresence, motion } from 'framer-motion'
import type { ReactNode } from 'react'
import { EASE, durationS } from '@/lib/motion'
import { cn } from '@/lib/utils'

const CELL = { gridArea: '1 / 1' } as const

export function FadeSwap({
  loading,
  skeleton,
  children,
  className,
}: {
  loading: boolean
  skeleton: ReactNode
  children: ReactNode
  className?: string
}) {
  return (
    <div className={cn('grid', className)}>
      <AnimatePresence initial={false}>
        {loading ? (
          <motion.div
            key="skeleton"
            style={CELL}
            initial={{ opacity: 0 }}
            animate={{ opacity: 1, transition: { duration: durationS('fast'), ease: EASE.standard } }}
            exit={{ opacity: 0, transition: { duration: durationS('fast'), ease: EASE.exit } }}
          >
            {skeleton}
          </motion.div>
        ) : (
          <motion.div
            key="content"
            style={CELL}
            className="min-w-0"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1, transition: { duration: durationS('base'), ease: EASE.standard } }}
            exit={{ opacity: 0, transition: { duration: durationS('instant') } }}
          >
            {children}
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}

export default FadeSwap
