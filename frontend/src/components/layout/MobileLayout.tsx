'use client'

import { ReactNode } from 'react'
import { cn } from '@/lib/utils'
import BottomNav from './BottomNav'
import SiteFooter from '../SiteFooter'
import SystemStatusPill from '../status/SystemStatusPill'

interface MobileLayoutProps {
  children: ReactNode
  className?: string
  showNav?: boolean
  /** Hide the site footer (full-height app screens such as Copilot). */
  hideFooter?: boolean
  /**
   * Render without the `md:hidden` wrapper. AppLayout uses this to show the
   * mobile shell below md around content it also renders on desktop.
   */
  embedded?: boolean
}

/** Status control row shown above every mobile page. */
export function MobileStatusBar() {
  return (
    <div className="pt-safe">
      <div className="flex items-center justify-end px-2">
        <SystemStatusPill />
      </div>
    </div>
  )
}

export default function MobileLayout({
  children,
  className = '',
  showNav = true,
  hideFooter = false,
  embedded = false,
}: MobileLayoutProps) {
  return (
    <div
      className={cn(
        !embedded && 'md:hidden',
        'min-h-screen bg-surface-base text-fg-primary flex flex-col',
        // Reserve the fixed bottom nav's height (incl. safe area) so the last
        // content and the footer are never hidden underneath it.
        showNav && 'pb-[var(--bottom-nav-h)]',
      )}
    >
      <MobileStatusBar />
      <main data-main-content="" tabIndex={-1} className={cn('flex-1 px-4 pb-4 focus:outline-none', className)}>
        {children}
        {!hideFooter && <SiteFooter />}
      </main>
      {showNav && <BottomNav />}
    </div>
  )
}
