'use client'

/**
 * Glass info popover for "ⓘ" icons: a few plain words on what the thing means,
 * plus how it is calculated.
 *
 * - Mouse: opens on hover (short delay), closes when the pointer leaves both
 *   the icon and the popover.
 * - Touch: a tap toggles it; a tap anywhere else closes it.
 * - Keyboard: opens on focus, closes on blur or Escape.
 *
 * Portaled to <body> with fixed positioning (never clipped by cards), placed
 * above the icon when there is room, else below, and kept 12px inside the
 * viewport. Styled by .qt-tip-glass (globals.css).
 */
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { Info } from 'lucide-react'
import { cn } from '@/lib/utils'

export interface InfoTipProps {
  /** Short heading, e.g. "Trend". */
  title?: string
  /** Plain-language meaning, one or two short sentences. */
  meaning?: ReactNode
  /** How the value is calculated (shown smaller, under the meaning). */
  rule?: ReactNode
  className?: string
  /** Accessible name of the trigger. */
  label?: string
}

const GAP = 8
const EDGE = 12
const OPEN_DELAY = 120
const CLOSE_DELAY = 120

/** Fixed-position coordinates for a popover of size (w, h) next to `r`. */
export function placeTip(r: { top: number; bottom: number; left: number; width: number },
                         w: number, h: number, vw: number, vh: number) {
  const above = r.top - GAP - h >= EDGE || r.bottom + GAP + h > vh - EDGE
  const top = above ? Math.max(EDGE, r.top - GAP - h) : r.bottom + GAP
  const centre = r.left + r.width / 2
  const left = Math.min(Math.max(EDGE, centre - w / 2), Math.max(EDGE, vw - EDGE - w))
  return { top, left, side: above ? 'top' as const : 'bottom' as const }
}

export function InfoTip({ title, meaning, rule, className, label }: InfoTipProps) {
  const [open, setOpen] = useState(false)
  const [pos, setPos] = useState<{ top: number; left: number; side: 'top' | 'bottom' } | null>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const panel = useRef<HTMLDivElement>(null)
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const lastPointer = useRef<string>('mouse')
  const id = useId()
  const name = label ?? (title ? `What ${title} means` : 'More information')

  const clear = () => { if (timer.current) clearTimeout(timer.current); timer.current = null }
  const later = (fn: () => void, ms: number) => { clear(); timer.current = setTimeout(fn, ms) }
  const close = useCallback(() => { clear(); setOpen(false) }, [])

  // Position after the panel renders (its size is known only then).
  useLayoutEffect(() => {
    if (!open || !trigger.current || !panel.current) { setPos(null); return }
    const place = () => {
      const r = trigger.current!.getBoundingClientRect()
      const p = panel.current!.getBoundingClientRect()
      setPos(placeTip(r, p.width, p.height, window.innerWidth, window.innerHeight))
    }
    place()
    window.addEventListener('resize', place)
    window.addEventListener('scroll', place, true)
    return () => { window.removeEventListener('resize', place); window.removeEventListener('scroll', place, true) }
  }, [open])

  // Outside tap / click and Escape close it.
  useEffect(() => {
    if (!open) return
    const onDown = (e: PointerEvent) => {
      const t = e.target as Node
      if (!trigger.current?.contains(t) && !panel.current?.contains(t)) close()
    }
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') { close(); trigger.current?.focus() } }
    document.addEventListener('pointerdown', onDown, true)
    document.addEventListener('keydown', onKey)
    return () => { document.removeEventListener('pointerdown', onDown, true); document.removeEventListener('keydown', onKey) }
  }, [open, close])

  useEffect(() => clear, [])

  const hoverIn = (e: React.PointerEvent) => { if (e.pointerType === 'mouse') later(() => setOpen(true), open ? 0 : OPEN_DELAY) }
  const hoverOut = (e: React.PointerEvent) => { if (e.pointerType === 'mouse') later(() => setOpen(false), CLOSE_DELAY) }

  return (
    <>
      <button
        ref={trigger}
        type="button"
        aria-label={name}
        aria-expanded={open}
        aria-describedby={open ? id : undefined}
        onPointerDown={(e) => { lastPointer.current = e.pointerType }}
        onPointerEnter={hoverIn}
        onPointerLeave={hoverOut}
        onFocus={() => { if (lastPointer.current === 'mouse') setOpen(true) }}
        onBlur={(e) => { if (!panel.current?.contains(e.relatedTarget as Node)) close() }}
        onClick={(e) => {
          e.preventDefault(); e.stopPropagation()
          if (lastPointer.current === 'mouse') setOpen(true)   // click / keyboard Enter keeps it open
          else setOpen((o) => !o)                              // touch / pen: tap toggles
          lastPointer.current = 'mouse'
        }}
        className={cn(
          'inline-flex shrink-0 cursor-help items-center justify-center rounded-full p-0.5 text-fg-muted transition-colors',
          // keep the 44px mobile tap target (global rule) without growing the row
          '-my-3.5 -mx-3.5 md:m-0',
          'hover:text-coral focus:outline-none focus-visible:text-coral focus-visible:ring-2 focus-visible:ring-coral/50',
          open && 'text-coral',
          className,
        )}
      >
        <Info className="h-3.5 w-3.5" aria-hidden />
      </button>
      {open && typeof document !== 'undefined' && createPortal(
        <div
          ref={panel}
          id={id}
          role="tooltip"
          data-side={pos?.side}
          onPointerEnter={hoverIn}
          onPointerLeave={hoverOut}
          style={{ position: 'fixed', top: pos?.top ?? -9999, left: pos?.left ?? -9999, visibility: pos ? 'visible' : 'hidden' }}
          className={cn(
            'qt-tip-glass z-[80] w-[min(18rem,calc(100vw-1.5rem))] overflow-hidden rounded-xl px-3.5 py-3 text-left',
            'animate-in fade-in-0 zoom-in-95 duration-150 motion-reduce:animate-none',
            pos?.side === 'top' ? 'slide-in-from-bottom-1' : 'slide-in-from-top-1',
          )}
        >
          <span aria-hidden className="absolute inset-x-0 top-0 h-px bg-gradient-to-r from-transparent via-coral/70 to-transparent" />
          {title && <div className="text-[12px] font-semibold text-fg-primary">{title}</div>}
          {meaning && <div className={cn('text-[12px] leading-snug text-fg-secondary', title && 'mt-1')}>{meaning}</div>}
          {rule && (
            <div className={cn('text-[11px] leading-snug text-fg-muted', (title || meaning) && 'mt-2 border-t border-line-subtle pt-2')}>
              <span className="font-medium text-fg-secondary">How it&apos;s calculated: </span>{rule}
            </div>
          )}
        </div>,
        document.body,
      )}
    </>
  )
}
