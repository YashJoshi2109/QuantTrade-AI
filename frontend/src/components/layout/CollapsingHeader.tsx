'use client'

import { ReactNode, useLayoutEffect, useRef, useState } from 'react'
import { cn } from '@/lib/utils'
import { useScrollDirection } from '@/lib/useScrollDirection'
import { AppBarStatus } from './MobileAppBar'

interface CollapsingHeaderProps {
  /** Always-pinned title row. */
  title: ReactNode
  /** Secondary rows (search, tabs, actions): hidden on scroll-down, back on scroll-up. */
  children?: ReactNode
  titleClassName?: string
  secondaryClassName?: string
  /** Optional id/test hooks for the secondary block. */
  secondaryProps?: React.HTMLAttributes<HTMLDivElement> & { 'data-testid'?: string }
}

/**
 * Mobile page header: the title row is pinned (sticky), the secondary rows are
 * a second sticky block right under it that slides away while scrolling down.
 *
 * The secondary block keeps its place in the layout and only moves with a
 * transform, so collapsing never shifts page content (no CLS) and needs no
 * height animation. It stays visible while something inside it has focus
 * (e.g. the search input with the keyboard open), so keyboard users who tab
 * into it always see it.
 */
export default function CollapsingHeader({
  title,
  children,
  titleClassName,
  secondaryClassName,
  secondaryProps,
}: CollapsingHeaderProps) {
  const dir = useScrollDirection()
  const titleRef = useRef<HTMLDivElement>(null)
  const [titleH, setTitleH] = useState(0)
  const [focused, setFocused] = useState(false)
  const collapsed = dir === 'down' && !focused

  useLayoutEffect(() => {
    const el = titleRef.current
    if (!el) return
    const update = () => setTitleH(el.offsetHeight)
    update()
    if (typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(update)
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  return (
    <>
      <div
        ref={titleRef}
        data-chrome=""
        data-appbar=""
        className={cn(
          // -mx-4 bleeds out of MobileLayout's px-4 so the chrome spans the screen;
          // px-4 keeps the content aligned with the page below.
          'sticky top-0 z-30 -mx-4 px-4 pt-safe bg-chrome/95 backdrop-blur-xl',
          !children && 'border-b border-line-subtle',
          titleClassName,
        )}
      >
        <AppBarStatus />
        {title}
      </div>
      {children && (
        <div
          {...secondaryProps}
          data-chrome=""
          data-collapsed={collapsed ? 'true' : 'false'}
          onFocus={() => setFocused(true)}
          onBlur={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setFocused(false)
          }}
          style={{
            top: titleH,
            transform: collapsed ? `translateY(calc(-100% - ${titleH}px))` : undefined,
          }}
          className={cn(
            'sticky z-20 -mx-4 px-4 border-b border-line-subtle bg-chrome/95 backdrop-blur-xl',
            'transition-transform duration-200 ease-out motion-reduce:transition-none',
            collapsed && 'pointer-events-none',
            secondaryClassName,
          )}
        >
          {children}
        </div>
      )}
    </>
  )
}
