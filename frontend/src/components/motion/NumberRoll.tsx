'use client'

/**
 * Live number that rolls only the digits that changed. Each character sits in
 * its own inline cell; a changed digit slides in (up for a rise, down for a
 * fall) while the old one slides out. Cells are clipped with clip-path, which
 * keeps the text baseline, and digits are tabular, so the width never changes
 * between ticks (no layout shift). Under reduced motion the CSS guard makes it
 * an instant swap.
 */
import { memo, useRef } from 'react'
import { moveDirection, rollCells } from '@/lib/numberRoll'
import { cn } from '@/lib/utils'

interface RollState {
  text: string
  prev: string | null
  gen: number
  dir: -1 | 0 | 1
  value: number | null | undefined
}

export interface NumberRollProps {
  /** Formatted text to show, e.g. "$182.41". */
  text: string
  /** Raw value, used to pick the roll direction. Falls back to comparing text. */
  value?: number | null
  className?: string
  /** Optional tooltip. */
  srLabel?: string
}

function NumberRollImpl({ text, value, className, srLabel }: NumberRollProps) {
  const state = useRef<RollState>({ text, prev: null, gen: 0, dir: 0, value })
  const s = state.current
  if (s.text !== text) {
    let dir = moveDirection(value, s.value)
    if (dir === 0) dir = text > s.text ? 1 : -1
    state.current = { text, prev: s.text, gen: s.gen + 1, dir, value }
  } else if (value !== s.value) {
    s.value = value
  }
  const { prev, gen, dir } = state.current
  const cells = rollCells(text, prev)
  const dirClass = dir >= 0 ? 'nr-up' : 'nr-down'
  const prevChars = prev ? Array.from(prev) : []

  return (
    <span className={cn('nr-root', className)} title={srLabel} data-number-roll>
      {cells.map((c, i) => {
        const fromRight = cells.length - 1 - i
        const old = prevChars[prevChars.length - 1 - fromRight]
        const roll = c.changed && c.isDigit
        if (!c.isDigit) return <span key={c.key}>{c.char}</span>
        // The outgoing digit is drawn by ::after from data-old, so it never
        // appears in textContent / innerText (tests and copy-paste see one value).
        return (
          <span
            key={roll ? `${c.key}-${gen}` : c.key}
            className={roll ? `nr-cell nr-roll ${dirClass}` : 'nr-cell'}
            data-old={roll && old && old >= '0' && old <= '9' ? old : undefined}
          >
            {roll ? <span className="nr-in">{c.char}</span> : c.char}
          </span>
        )
      })}
    </span>
  )
}

export const NumberRoll = memo(NumberRollImpl)
export default NumberRoll
