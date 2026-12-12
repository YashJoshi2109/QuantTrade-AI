'use client'

/**
 * The one modal sheet for the app.
 *
 * side="bottom" (phones): springs up from the bottom edge, drag the grab
 * handle or header down to dismiss (distance or flick velocity, see
 * lib/sheetDrag.ts), slides out on close. side="right" (desktop drawer):
 * slides in from the right. size="full": full-screen panel that fades and
 * rises in (search).
 *
 * Every variant: opaque chrome background, focus trap, Esc closes, focus
 * returns to the opener, page scroll locked, safe-area padding. Under reduced
 * motion MotionProvider makes all of this instant.
 */
import {
  AnimatePresence,
  motion,
  useDragControls,
  useIsPresent,
  useMotionValue,
  useTransform,
  type PanInfo,
} from 'framer-motion'
import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react'
import { createPortal } from 'react-dom'
import { useDialogA11y, useScrollLock } from '@/lib/dialogA11y'
import { EASE, SPRING, durationS } from '@/lib/motion'
import { PRESS_SETTLE_MS } from '@/lib/pressGuard'
import { RUBBER_BAND, backdropOpacity, shouldDismiss } from '@/lib/sheetDrag'
import { cn } from '@/lib/utils'

export interface BottomSheetProps {
  open: boolean
  onClose: () => void
  /** Accessible name, or pass labelledBy. */
  label?: string
  labelledBy?: string
  children: ReactNode
  /** Rendered inside the drag zone, under the grab handle. */
  header?: ReactNode
  side?: 'bottom' | 'right'
  size?: 'auto' | 'full'
  /** Panel classes (width, max-height, padding). */
  className?: string
  /** Panel background. Must be opaque. */
  panelClassName?: string
  /** Stacking class for the overlay. */
  zClassName?: string
  /** Hide on md+ (sheet only exists in the mobile shell). */
  mobileOnly?: boolean
  showHandle?: boolean
  /** Focus the dialog (or [data-autofocus]) on open. Default true. */
  autoFocus?: boolean
  testId?: string
  /**
   * Opt-in. false: the backdrop, Escape and drag-down do not close the sheet
   * (use while a request is in flight). Default true.
   */
  dismissible?: boolean
  /** Opt-in. With dismissible false, true still lets Escape close the sheet (an escape hatch). Default false. */
  escapable?: boolean
  /**
   * Opt-in guarded backdrop, for sheets whose content swaps in place under the
   * pointer (a wizard). Change the key on every step change. Then the backdrop
   * closes on click (never on mousedown, so the click that follows cannot fall
   * through to the page behind), ignores presses within PRESS_SETTLE_MS of a
   * key change, and keeps absorbing pointer events while the sheet exits.
   */
  backdropGuardKey?: string | number
}

const NO_DRAG = 'button,a,input,select,textarea,[role="tab"],[role="switch"],[data-no-drag]'

const DragZoneContext = createContext<((e: ReactPointerEvent) => void) | null>(null)

/**
 * Marks a region inside the sheet (e.g. its title row) as a drag handle.
 * Buttons and links inside it still tap normally.
 */
export function SheetDragZone({ children, className }: { children: ReactNode; className?: string }) {
  const start = useContext(DragZoneContext)
  return (
    <div className={cn(start && 'touch-none select-none', className)} onPointerDown={start ?? undefined} data-sheet-drag-zone>
      {children}
    </div>
  )
}

function SheetPanel({
  onClose,
  label,
  labelledBy,
  children,
  header,
  side = 'bottom',
  size = 'auto',
  className,
  panelClassName = 'bg-chrome',
  zClassName = 'z-[1000]',
  mobileOnly,
  showHandle,
  autoFocus,
  testId,
  dismissible = true,
  escapable = false,
  backdropGuardKey,
}: Omit<BottomSheetProps, 'open'>) {
  const ref = useRef<HTMLDivElement>(null)
  const isPresent = useIsPresent()
  const guarded = backdropGuardKey !== undefined
  const guardUntil = useRef(0)
  const pressOk = useRef<boolean | null>(null)
  useEffect(() => {
    if (guarded) guardUntil.current = performance.now() + PRESS_SETTLE_MS
  }, [guarded, backdropGuardKey])
  const settled = () => performance.now() >= guardUntil.current
  const dismissibleRef = useRef(dismissible)
  dismissibleRef.current = dismissible
  const escapableRef = useRef(escapable)
  escapableRef.current = escapable
  const dismiss = () => {
    if (dismissibleRef.current) onClose()
  }
  const dismissOnEscape = () => {
    if (dismissibleRef.current || escapableRef.current) onClose()
  }
  // Focus goes back to the opener as soon as the exit starts.
  useDialogA11y(ref, isPresent, dismissOnEscape, { autoFocus })
  // Phones: lock the page behind the sheet. The desktop drawer never did, and
  // hiding the scrollbar there would shift the whole layout sideways.
  useScrollLock(side === 'bottom')

  const controls = useDragControls()
  const y = useMotionValue(0)
  const height = useRef(0)
  const dimOpacity = useTransform(y, (v) => backdropOpacity(v, height.current))

  const draggable = side === 'bottom' && size === 'auto'
  const handle = showHandle ?? draggable

  const startDrag = (e: ReactPointerEvent) => {
    if (!draggable) return
    if ((e.target as HTMLElement).closest(NO_DRAG)) return
    height.current = ref.current?.offsetHeight ?? 0
    controls.start(e)
  }

  const onDragEnd = (_: unknown, info: PanInfo) => {
    if (shouldDismiss(info.offset.y, info.velocity.y, height.current || ref.current?.offsetHeight || 0)) dismiss()
  }

  const motionProps =
    side === 'right'
      ? {
          initial: { x: '100%' },
          animate: { x: 0, transition: SPRING.sheet },
          exit: { x: '100%', transition: { duration: durationS('base'), ease: EASE.exit } },
        }
      : size === 'full'
        ? {
            initial: { opacity: 0, y: 24 },
            animate: { opacity: 1, y: 0, transition: { duration: durationS('base'), ease: EASE.emphasized } },
            exit: { opacity: 0, y: 24, transition: { duration: durationS('fast'), ease: EASE.exit } },
          }
        : {
            initial: { y: '100%' },
            animate: { y: 0, transition: SPRING.sheet },
            exit: { y: '100%', transition: { duration: durationS('base'), ease: EASE.exit } },
          }

  const layout =
    side === 'right'
      ? 'right-0 top-0 h-full w-[380px] max-w-[92vw] border-l'
      : size === 'full'
        ? 'inset-0 h-[100dvh] w-full'
        : 'inset-x-0 bottom-0 mx-auto max-h-[88dvh] w-full rounded-t-3xl border-t pb-[env(safe-area-inset-bottom)]'

  // The extra wrapper matters: globals.css strips backgrounds from `body > div > div`
  // (!important), which would make the backdrop and panel transparent.
  return (
    <div className={cn('qt-sheet-root', mobileOnly && 'md:hidden')} data-testid={testId ? `${testId}-root` : undefined}>
      <div className={cn('fixed inset-0', zClassName, !isPresent && !guarded && 'pointer-events-none')}>
        {size !== 'full' && (
          <motion.div
            className="absolute inset-0"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1, transition: { duration: durationS('base'), ease: EASE.standard } }}
            exit={{ opacity: 0, transition: { duration: durationS('base'), ease: EASE.exit } }}
            {...(guarded
              ? {
                  onPointerDown: () => { pressOk.current = settled() },
                  onClick: (e: ReactMouseEvent) => {
                    e.preventDefault()
                    e.stopPropagation()
                    const ok = pressOk.current ?? true
                    pressOk.current = null
                    if (ok && settled() && isPresent) dismiss()
                  },
                }
              : { onMouseDown: dismiss })}
            aria-hidden
          >
            <motion.div
              className={cn('absolute inset-0', side === 'right' ? 'bg-black/25' : 'bg-black/50 backdrop-blur-[2px]')}
              style={{ opacity: draggable ? dimOpacity : 1 }}
            />
          </motion.div>
        )}
        <motion.div
          ref={ref}
          tabIndex={-1}
          role="dialog"
          aria-modal="true"
          aria-label={labelledBy ? undefined : label}
          aria-labelledby={labelledBy}
          data-testid={testId}
          className={cn(
            'absolute flex flex-col border-line-default shadow-[0_-12px_40px_rgba(0,0,0,0.35)] outline-none',
            panelClassName,
            layout,
            className,
          )}
          style={draggable ? { y } : undefined}
          drag={draggable ? 'y' : false}
          dragListener={false}
          dragControls={controls}
          dragConstraints={{ top: 0, bottom: 0 }}
          dragElastic={{ top: RUBBER_BAND, bottom: 1 }}
          dragMomentum={false}
          dragTransition={{ bounceStiffness: SPRING.sheet.stiffness, bounceDamping: SPRING.sheet.damping }}
          onDragEnd={onDragEnd}
          {...motionProps}
        >
          <DragZoneContext.Provider value={draggable ? startDrag : null}>
            {(handle || header) && (
              <div
                className={cn('shrink-0', draggable && 'cursor-grab touch-none select-none active:cursor-grabbing')}
                onPointerDown={startDrag}
                data-sheet-drag-zone
              >
                {handle && (
                  <div className="flex justify-center pb-2 pt-3" aria-hidden>
                    <div className="h-1 w-10 rounded-full bg-surface-active" />
                  </div>
                )}
                {header}
              </div>
            )}
            {children}
          </DragZoneContext.Provider>
        </motion.div>
      </div>
    </div>
  )
}

export function BottomSheet(props: BottomSheetProps) {
  const [mounted, setMounted] = useState(false)
  useEffect(() => setMounted(true), [])
  if (!mounted) return null
  const { open, ...rest } = props
  return createPortal(<AnimatePresence>{open && <SheetPanel key="sheet" {...rest} />}</AnimatePresence>, document.body)
}

export default BottomSheet
