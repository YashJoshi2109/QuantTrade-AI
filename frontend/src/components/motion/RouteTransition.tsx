'use client'

/**
 * <TransitionLink>: a next/link that navigates through the View Transitions
 * API (lib/routeTransition.ts) so the ticker and logo morph into the Research
 * header. Mark the pieces to morph inside it with data-vt-ticker / data-vt-logo.
 * Falls back to a normal link: new-tab clicks, no API support, reduced motion.
 */
import Link from 'next/link'
import { forwardRef, type ComponentProps, type MouseEvent } from 'react'
import { isPlainClick, supportsViewTransitions, useRouteTransition } from '@/lib/routeTransition'

type Props = ComponentProps<typeof Link> & {
  href: string
  /** Look for data-vt-* elements in this ancestor (e.g. "header") instead of inside the link. */
  vtFrom?: string
}

export const TransitionLink = forwardRef<HTMLAnchorElement, Props>(function TransitionLink({ onClick, href, vtFrom, ...rest }, ref) {
  const go = useRouteTransition()
  const handle = (e: MouseEvent<HTMLAnchorElement>) => {
    onClick?.(e)
    if (e.defaultPrevented || !isPlainClick(e) || !supportsViewTransitions()) return
    e.preventDefault()
    const el = e.currentTarget
    go(href, (vtFrom && el.closest(vtFrom)) || el)
  }
  return <Link ref={ref} href={href} onClick={handle} {...rest} />
})

export default TransitionLink
