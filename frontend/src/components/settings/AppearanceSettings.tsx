'use client'

/**
 * Settings > Appearance: light / dark theme as a radio group with a small live
 * preview of each. Same next-themes state as the header toggle; ThemeSyncProvider
 * saves the choice to the account (debounced), so it follows the user across
 * devices. Only light/dark: the account preference stores exactly those two.
 */
import { useEffect, useState } from 'react'
import { useTheme } from 'next-themes'
import { chooseTheme } from '@/lib/themeChoice'
import { motion, useReducedMotion } from 'framer-motion'
import { Check, Moon, Sun } from 'lucide-react'
import { SPRING } from '@/lib/motion'
import { cn } from '@/lib/utils'

const OPTIONS = [
  { id: 'light', label: 'Light', hint: 'Bright, neutral canvas', Icon: Sun },
  { id: 'dark', label: 'Dark', hint: 'Low-glare for long sessions', Icon: Moon },
] as const

function Preview({ dark }: { dark: boolean }) {
  return (
    <div
      aria-hidden
      className={cn(
        'h-16 w-full overflow-hidden rounded-lg border p-2',
        dark ? 'border-white/10 bg-[#0b1220]' : 'border-slate-200 bg-[#f4f6f9]',
      )}
    >
      <div className={cn('mb-1.5 h-2 w-12 rounded', dark ? 'bg-white/20' : 'bg-slate-300')} />
      <div className="flex gap-1.5">
        <div className={cn('h-8 flex-1 rounded-md', dark ? 'bg-white/[0.06]' : 'bg-white shadow-sm')}>
          <div className="m-1.5 h-1.5 w-8 rounded bg-emerald-500/70" />
        </div>
        <div className={cn('h-8 flex-1 rounded-md', dark ? 'bg-white/[0.06]' : 'bg-white shadow-sm')}>
          <div className="m-1.5 h-1.5 w-6 rounded bg-sky-500/70" />
        </div>
      </div>
    </div>
  )
}

export default function AppearanceSettings() {
  const { resolvedTheme, setTheme } = useTheme()
  const reduce = useReducedMotion()
  // next-themes only knows the theme after mount; render a neutral state until then.
  const [mounted, setMounted] = useState(false)
  useEffect(() => setMounted(true), [])
  const current = mounted ? (resolvedTheme === 'dark' ? 'dark' : 'light') : null

  return (
    <div role="radiogroup" aria-label="Theme" className="grid grid-cols-2 gap-3">
      {OPTIONS.map(({ id, label, hint, Icon }) => {
        const selected = current === id
        return (
          <button
            key={id}
            type="button"
            role="radio"
            aria-checked={selected}
            onClick={() => chooseTheme(setTheme, id)}
            className={cn(
              'relative rounded-xl border p-3 text-left transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-500',
              selected ? 'border-sky-500/60' : 'border-line-subtle hover:border-line-default hover:bg-surface-hover',
            )}
            data-testid={`theme-option-${id}`}
          >
            {selected && (
              <motion.span
                layoutId="appearance-selected"
                transition={reduce ? { duration: 0 } : SPRING.snappy}
                className="absolute inset-0 rounded-xl bg-sky-500/[0.06] ring-1 ring-sky-500/40"
                aria-hidden
              />
            )}
            <div className="relative">
              <Preview dark={id === 'dark'} />
              <div className="mt-2.5 flex items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 text-sm font-semibold text-fg-primary">
                  <Icon className="h-4 w-4" aria-hidden />
                  {label}
                </span>
                <span
                  className={cn(
                    'flex h-5 w-5 items-center justify-center rounded-full border transition-colors',
                    selected ? 'border-sky-600 bg-sky-600 text-[#fff]' : 'border-line-default',
                  )}
                  aria-hidden
                >
                  {selected && <Check className="h-3 w-3" />}
                </span>
              </div>
              <p className="mt-0.5 text-[11px] text-fg-muted">{hint}</p>
            </div>
          </button>
        )
      })}
    </div>
  )
}
