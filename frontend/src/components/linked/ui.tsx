'use client'

/**
 * Small pieces shared by the connect flow, the Settings list and the Portfolio
 * panel, so desktop and mobile render identical controls.
 */
import { useEffect, useRef, type ReactNode } from 'react'
import Link from 'next/link'
import { signInHref } from '@/lib/authRedirect'
import type { ErrorAction } from '@/lib/linked'

const FOCUS = 'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500'

/** Filled button. Full width on phones; hover stays dark enough for white text (indigo-700 is 8:1). */
export const primaryBtn =
  `inline-flex min-h-11 w-full items-center justify-center gap-1.5 rounded-xl bg-indigo-600 px-5 text-sm font-semibold text-[#fff] transition-colors duration-base ease-standard hover:bg-indigo-700 sm:w-auto ${FOCUS} disabled:opacity-50`

export const secondaryBtn =
  `inline-flex min-h-11 items-center justify-center rounded-xl border border-line-default px-4 text-sm font-medium text-fg-secondary transition-colors duration-base ease-standard hover:bg-surface-raised hover:text-fg-primary ${FOCUS} disabled:opacity-50`

export const linkCls =
  `inline-flex min-h-11 items-center text-sm font-medium text-indigo-600 underline-offset-2 hover:underline ${FOCUS} dark:text-indigo-400`

/** One polite live region. Keep it mounted; change only its text. */
export function StatusRegion({ children, className = 'sr-only' }: { children?: ReactNode; className?: string }) {
  return <p role="status" aria-live="polite" className={className}>{children}</p>
}

/** Step title. Takes focus when it mounts, so a screen reader hears where it is after a step change. */
export function StepHeading({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLHeadingElement>(null)
  useEffect(() => {
    ref.current?.focus({ preventScroll: true })
  }, [])
  return (
    <h3 ref={ref} tabIndex={-1} data-autofocus className="mb-3 text-sm font-semibold text-fg-primary outline-none">
      {children}
    </h3>
  )
}

/** Action row that stays at the bottom of the sheet's scroll area. Opaque, so content never shows through. */
export function StickyActions({ children }: { children: ReactNode }) {
  return (
    <div className="sticky bottom-0 z-10 -mx-4 mt-auto flex flex-col gap-2 border-t border-line-subtle bg-white px-4 pb-3 pt-3 dark:bg-[#0f1520] sm:flex-row sm:flex-wrap">
      {children}
    </div>
  )
}

/** A failed step: the message, and the one thing the person can do about it. */
export function ErrorNotice({
  message,
  action,
  onStartAgain,
  returnTo,
}: {
  message: string
  action: ErrorAction | null
  onStartAgain?: () => void
  /** Where sign-in should come back to. */
  returnTo?: string
}) {
  return (
    <div className="mt-3">
      <p role="alert" className="text-sm text-red-600 dark:text-red-400">{message}</p>
      {action === 'sign_in' && (
        <Link href={signInHref(returnTo ?? (typeof window !== 'undefined' ? window.location.pathname : '/'))} className={linkCls}>Sign in</Link>
      )}
      {action === 'start_again' && onStartAgain && (
        <button type="button" onClick={onStartAgain} className={`${secondaryBtn} mt-2`}>Start again</button>
      )}
      {action === 'settings' && <Link href="/settings#brokerage" className={linkCls}>Go to Settings</Link>}
    </div>
  )
}
