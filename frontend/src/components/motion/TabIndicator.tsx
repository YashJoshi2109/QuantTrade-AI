'use client'

/**
 * Sliding selection indicator for tabs, chips and segmented controls.
 *
 *   <TabGroup>                      // scopes the layoutId to this tablist
 *     {tabs.map(t => (
 *       <button className="relative …">
 *         {active && <TabIndicator className="bg-… rounded-…" />}
 *         <span className="relative">{label}</span>
 *       </button>
 *     ))}
 *   </TabGroup>
 *
 * The indicator glides between tabs (shared layoutId, 140ms standard ease)
 * while labels crossfade their colour (buttons carry a 150ms colour
 * transition in globals.css). Reduced motion: it jumps.
 */
import { LayoutGroup, motion } from 'framer-motion'
import { useId, type ReactNode } from 'react'
import { EASE, durationS } from '@/lib/motion'
import { cn } from '@/lib/utils'

export function TabGroup({ children, id }: { children: ReactNode; id?: string }) {
  const auto = useId()
  return <LayoutGroup id={id ?? auto}>{children}</LayoutGroup>
}

export const TAB_TRANSITION = { duration: durationS('fast'), ease: EASE.standard }

export function TabIndicator({ className, layoutId = 'tab-indicator' }: { className?: string; layoutId?: string }) {
  return (
    <motion.span
      layoutId={layoutId}
      aria-hidden
      className={cn('pointer-events-none absolute inset-0', className)}
      transition={TAB_TRANSITION}
    />
  )
}

export default TabIndicator
