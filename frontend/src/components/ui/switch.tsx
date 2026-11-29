'use client'

import { cn } from '@/lib/utils'
import { motion } from 'framer-motion'

interface SwitchProps {
  checked: boolean
  onChange: (checked: boolean) => void
  label?: string
  disabled?: boolean
  size?: 'sm' | 'md'
  /** id of the element that names this switch (row label). */
  labelledBy?: string
  /** id of the element that describes it (row description). */
  describedBy?: string
}

// Exact geometry: thumb inset INSET px on every side, travel = track - thumb - 2*inset.
const GEOM = {
  sm: { w: 36, h: 22, thumb: 18 },
  md: { w: 46, h: 28, thumb: 24 },
} as const
const INSET = 2

/**
 * Glass toggle switch. The <button> is the tap target (the global mobile rule
 * makes buttons at least 44x44); the visible track is a fixed-size span centred
 * inside it, so the thumb is always perfectly centred on every screen.
 */
export function Switch({ checked, onChange, label, disabled = false, size = 'md', labelledBy, describedBy }: SwitchProps) {
  const g = GEOM[size]
  const travel = g.w - g.thumb - INSET * 2
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={labelledBy ? undefined : label}
      aria-labelledby={labelledBy}
      aria-describedby={describedBy}
      disabled={disabled}
      onClick={() => !disabled && onChange(!checked)}
      className={cn(
        'group relative inline-flex shrink-0 items-center justify-center rounded-full outline-none',
        // invisible 8px hit area around the track: >= 44px tall tap target on touch
        "before:absolute before:-inset-2 before:content-['']",
        'focus-visible:ring-2 focus-visible:ring-sky-500/60 focus-visible:ring-offset-2 focus-visible:ring-offset-transparent',
        disabled ? 'cursor-not-allowed opacity-45' : 'cursor-pointer',
      )}
      style={{ minWidth: g.w, minHeight: g.h }}
    >
      <span
        aria-hidden
        className={cn(
          'relative block rounded-full border transition-[background-color,border-color,box-shadow] duration-200',
          checked
            ? 'border-sky-400/60 bg-gradient-to-r from-sky-500 to-blue-500 shadow-[inset_0_1px_0_rgba(255,255,255,0.25),0_0_14px_-2px_rgba(14,165,233,0.55)]'
            : 'border-slate-400/35 bg-slate-500/20 shadow-[inset_0_1px_2px_rgba(0,0,0,0.18)] backdrop-blur-sm dark:border-white/15 dark:bg-white/10',
          !disabled && !checked && 'group-hover:bg-slate-500/30 dark:group-hover:bg-white/15',
        )}
        style={{ width: g.w, height: g.h }}
      >
        <motion.span
          className="absolute rounded-full bg-white shadow-[0_1px_3px_rgba(0,0,0,0.3),0_0_0_0.5px_rgba(0,0,0,0.06)]"
          style={{ width: g.thumb, height: g.thumb, top: INSET - 1, left: INSET - 1 }}
          initial={false}
          animate={{ x: checked ? travel : 0 }}
          transition={{ type: 'spring', stiffness: 650, damping: 34, mass: 0.7 }}
        />
      </span>
    </button>
  )
}

/**
 * Rocker-style toggle switch (Yes/No)
 * Use for binary choices where labels help clarity
 */
interface RockerSwitchProps {
  checked: boolean
  onChange: (checked: boolean) => void
  labelOn?: string
  labelOff?: string
  disabled?: boolean
}

export function RockerSwitch({
  checked,
  onChange,
  labelOn = 'Yes',
  labelOff = 'No',
  disabled = false,
}: RockerSwitchProps) {
  return (
    <div
      className={cn(
        'relative inline-flex h-8 rounded-lg bg-surface-raised border border-line-subtle overflow-hidden',
        disabled && 'opacity-40 cursor-not-allowed',
      )}
    >
      <button
        type="button"
        disabled={disabled}
        onClick={() => !disabled && onChange(true)}
        className={cn(
          'relative z-10 px-3 text-xs font-bold transition-colors duration-200',
          checked
            ? 'text-emerald-300'
            : 'text-fg-muted hover:text-fg-secondary',
        )}
      >
        {labelOn}
      </button>
      <button
        type="button"
        disabled={disabled}
        onClick={() => !disabled && onChange(false)}
        className={cn(
          'relative z-10 px-3 text-xs font-bold transition-colors duration-200',
          !checked
            ? 'text-red-300'
            : 'text-fg-muted hover:text-fg-secondary',
        )}
      >
        {labelOff}
      </button>
      {/* Sliding background */}
      <motion.div
        className={cn(
          'absolute top-0.5 bottom-0.5 w-1/2 rounded-md',
          checked
            ? 'bg-emerald-500/20 border border-emerald-500/30'
            : 'bg-red-500/15 border border-red-500/25',
        )}
        animate={{ x: checked ? 0 : '100%' }}
        transition={{ type: 'spring', stiffness: 500, damping: 35 }}
        style={{ left: 2 }}
      />
    </div>
  )
}
