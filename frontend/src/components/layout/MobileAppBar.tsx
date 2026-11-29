'use client'

import { HTMLAttributes, ReactNode } from 'react'
import { cn } from '@/lib/utils'
import SystemStatusPill from '../status/SystemStatusPill'

/**
 * Status strip for the top of a mobile app bar. Renders nothing while every
 * service the page depends on is healthy, so it never adds empty space.
 */
export function AppBarStatus() {
  return <SystemStatusPill variant="banner" className="pb-2 empty:hidden" />
}

interface MobileAppBarProps extends HTMLAttributes<HTMLElement> {
  children: ReactNode
  /**
   * Bleed edge to edge out of MobileLayout's `px-4` main. Turn off for pages
   * rendered outside MobileLayout (they are already full width).
   */
  bleed?: boolean
}

/**
 * The pinned top bar of a mobile page. It is the only element that pads for
 * the top safe area (the standalone MobileStatusBar hides itself when an app
 * bar is present, see `.mobile-statusbar` in globals.css), it spans the full
 * screen width so its opaque chrome reads as a bar rather than a floating box,
 * and it carries the system status strip so an outage notice sits inside the
 * chrome instead of in a separate row above it.
 */
export default function MobileAppBar({ children, className, bleed = true, ...rest }: MobileAppBarProps) {
  return (
    <header
      data-appbar=""
      data-chrome=""
      {...rest}
      className={cn(
        'sticky top-0 z-30 border-b border-line-subtle bg-chrome/95 pt-safe pb-2.5 backdrop-blur-xl',
        bleed ? '-mx-4 px-4' : 'px-4',
        className,
      )}
    >
      <AppBarStatus />
      {children}
    </header>
  )
}
