'use client'

/**
 * Route transitions with the View Transitions API (Chrome/Edge 111+, Safari 18+).
 *
 * The ticker symbol and logo morph from the row that was tapped into the
 * Research header: before navigating we tag the source elements
 * ([data-vt-ticker], [data-vt-logo] inside the clicked element) with the
 * shared names, and the Research header carries the same names. Everything
 * else crossfades. Without the API, under reduced motion, or on a modified
 * click, it is a plain router navigation.
 */
import { useRouter } from 'next/navigation'
import { useCallback } from 'react'
import { prefersReducedMotion } from '@/lib/useCountUp'

export const VT_TICKER = 'qt-ticker'
export const VT_LOGO = 'qt-logo'

type Nav = (href: string) => void

interface ViewTransitionLike {
  finished: Promise<void>
}
type DocWithVT = Document & { startViewTransition?: (cb: () => Promise<void> | void) => ViewTransitionLike }

export function supportsViewTransitions(): boolean {
  return typeof document !== 'undefined' && typeof (document as DocWithVT).startViewTransition === 'function'
}

/** Path + query of an href, for comparing against location. */
export function routeKey(href: string, base = 'http://x'): string {
  try {
    const u = new URL(href, base)
    return u.pathname + u.search
  } catch {
    return href
  }
}

/** Resolve once the URL matches and the destination marked itself ready (or after `timeout`). */
function waitForRoute(href: string, timeout = 900): Promise<void> {
  const want = routeKey(href, window.location.origin)
  const start = performance.now()
  return new Promise((resolve) => {
    const tick = () => {
      const here = window.location.pathname + window.location.search
      const ready = here === want && document.querySelector('[data-vt-dest]')
      if (ready || performance.now() - start > timeout) return resolve()
      requestAnimationFrame(tick)
    }
    requestAnimationFrame(tick)
  })
}

function tagSource(source: Element | null | undefined): () => void {
  if (!source) return () => {}
  const tagged: HTMLElement[] = []
  const tag = (sel: string, name: string) => {
    const el = (source.matches?.(sel) ? source : source.querySelector(sel)) as HTMLElement | null
    if (el && el.offsetParent !== null) {
      el.style.setProperty('view-transition-name', name)
      tagged.push(el)
    }
  }
  tag('[data-vt-ticker]', VT_TICKER)
  tag('[data-vt-logo]', VT_LOGO)
  return () => tagged.forEach((el) => el.style.removeProperty('view-transition-name'))
}

/**
 * Navigate to `href`, morphing the tapped row's ticker/logo into the
 * destination header when the browser supports it.
 */
export function navigateWithTransition(nav: Nav, href: string, source?: Element | null): void {
  const doc = document as DocWithVT
  if (!supportsViewTransitions() || prefersReducedMotion()) {
    nav(href)
    return
  }
  const untag = tagSource(source)
  try {
    const vt = doc.startViewTransition!(async () => {
      // The old snapshot has been taken: free the names so the new page owns them.
      untag()
      nav(href)
      await waitForRoute(href)
    })
    vt.finished.catch(() => {}).finally(untag)
  } catch {
    untag()
    nav(href)
  }
}

/** Is this click a plain left click (not opening a new tab/window)? */
export function isPlainClick(e: { button?: number; metaKey?: boolean; ctrlKey?: boolean; shiftKey?: boolean; altKey?: boolean }): boolean {
  return (e.button ?? 0) === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey
}

/** Router-bound helper: `const go = useRouteTransition(); go('/research?symbol=NVDA', el)`. */
export function useRouteTransition(mode: 'push' | 'replace' = 'push') {
  const router = useRouter()
  return useCallback(
    (href: string, source?: Element | null) =>
      navigateWithTransition((h) => (mode === 'replace' ? router.replace(h) : router.push(h)), href, source),
    [router, mode],
  )
}
