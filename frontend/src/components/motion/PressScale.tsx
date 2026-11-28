'use client'

/**
 * Press feedback: scales to 0.97 while pressed and gives a light haptic tick
 * on phones that support it. StarPop: a one-shot pop when a toggle turns on
 * (watchlist star). Both are transform-only and skip under reduced motion.
 */
import { motion, useAnimationControls, type HTMLMotionProps } from 'framer-motion'
import { forwardRef, useEffect, useRef, type ReactNode } from 'react'
import { EASE, SPRING, durationS, tapFeedback } from '@/lib/motion'

export const PRESS_SCALE = 0.97

export const PressScale = forwardRef<HTMLButtonElement, HTMLMotionProps<'button'> & { haptic?: boolean }>(
  function PressScale({ haptic = true, onTapStart, children, ...rest }, ref) {
    return (
      <motion.button
        ref={ref}
        whileTap={{ scale: PRESS_SCALE }}
        transition={SPRING.press}
        onTapStart={(e, info) => {
          if (haptic) tapFeedback()
          onTapStart?.(e, info)
        }}
        {...rest}
      >
        {children}
      </motion.button>
    )
  },
)

/**
 * Wrap an icon; it pops (1 -> 1.28 -> 1) when `on` flips to true shortly
 * after the user pressed it (not when data loads and fills the star).
 */
export function StarPop({ on, children }: { on: boolean; children: ReactNode }) {
  const controls = useAnimationControls()
  const prev = useRef(on)
  const pressedAt = useRef(0)
  const el = useRef<HTMLSpanElement>(null)
  // Listen on the surrounding button so a press anywhere on it counts.
  useEffect(() => {
    const target = el.current?.closest('button,a') ?? el.current
    if (!target) return
    const mark = () => (pressedAt.current = Date.now())
    target.addEventListener('pointerdown', mark)
    target.addEventListener('keydown', mark)
    return () => {
      target.removeEventListener('pointerdown', mark)
      target.removeEventListener('keydown', mark)
    }
  }, [])
  useEffect(() => {
    if (on && !prev.current && Date.now() - pressedAt.current < 4000) {
      tapFeedback()
      void controls.start({ scale: [1, 1.28, 1], transition: { duration: durationS('slow'), ease: EASE.emphasized } })
    }
    prev.current = on
  }, [on, controls])
  return (
    <motion.span ref={el} className="inline-flex" animate={controls}>
      {children}
    </motion.span>
  )
}
