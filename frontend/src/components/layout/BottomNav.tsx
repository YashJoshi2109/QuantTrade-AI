'use client'

import { useEffect, useState } from 'react'
import { usePathname, useRouter } from 'next/navigation'
import { motion } from 'framer-motion'
import {
  Activity,
  Brain,
  LayoutDashboard,
  MoreHorizontal,
  Search,
  TrendingUp,
} from 'lucide-react'
import { cn } from '@/lib/utils'
import MoreMenu from './MoreMenu'
import { prefetchOnce } from '@/lib/intentPrefetch'
import ThemeToggle from '@/components/ui/theme-toggle'
import { POP_TIMES, SCALE, spring, tapFeedback, tween, useMotionPrefs } from '@/lib/motion'

interface NavItem {
  label: string
  icon: React.ReactNode
  href: string
  match: (pathname: string) => boolean
  isMore?: boolean
  isCopilot?: boolean
}

const MORE_PATHS = [
  '/watchlist',
  '/portfolio',
  '/screener',
  '/earnings',
  '/dividends',
  '/outlook',
  '/ideas-lab',
  '/community',
  '/backtest',
  '/mlops',
  '/notifications',
  '/alerts',
  '/game',
  '/pricing',
  '/about',
  '/settings',
  '/settings/profile',
  '/settings/notifications',
  '/help',
  '/legal',
]

const navItems: NavItem[] = [
  {
    label: 'Home',
    icon: <LayoutDashboard className="w-5 h-5" />,
    href: '/',
    match: (pathname) => pathname === '/',
  },
  {
    label: 'Markets',
    icon: <TrendingUp className="w-5 h-5" />,
    href: '/markets',
    match: (pathname) => pathname.startsWith('/markets') || pathname.startsWith('/markets/movers'),
  },
  {
    label: 'Copilot',
    icon: <Brain className="w-5 h-5" />,
    href: '/copilot',
    isCopilot: true,
    match: (pathname) => pathname.startsWith('/copilot'),
  },
  {
    label: 'Research',
    icon: <Search className="w-5 h-5" />,
    href: '/research?symbol=NVDA',
    match: (pathname) => pathname.startsWith('/research'),
  },
  {
    label: 'More',
    icon: <MoreHorizontal className="w-5 h-5" />,
    href: '#more',
    isMore: true,
    match: (pathname) => MORE_PATHS.some((p) => pathname.startsWith(p)),
  },
]

/** Active tab color: #0369a1 on white (5.9:1), #22d3ee on dark chrome (10:1). */
const ACTIVE_TEXT = 'text-sky-700 dark:text-cyan-400'

export default function BottomNav() {
  const pathname = usePathname()
  const router = useRouter()
  const [isMoreOpen, setIsMoreOpen] = useState(false)
  const { reduced } = useMotionPrefs()
  // A More item navigates; close the sheet once the route changes.
  useEffect(() => setIsMoreOpen(false), [pathname])

  return (
    <>
      <nav aria-label="Primary" className="md:hidden fixed bottom-0 left-0 right-0 z-40 pb-safe">
        <div className="mx-auto max-w-md px-4 mb-2">
          {/* Opaque bar: the old glass (surface-glass + blur) let heatmap and
              table colors bleed through and made labels unreadable. */}
          <div
            className={cn(
              'relative grid grid-cols-5 items-center rounded-[2rem] py-1.5 overflow-visible',
              'border border-line-default',
              'bg-chrome/95 backdrop-blur-xl',
              'shadow-[0_6px_24px_rgba(15,23,42,0.18)] dark:shadow-[0_6px_24px_rgba(0,0,0,0.5)]'
            )}
          >
            {navItems.map((item) => {
              const isActive = item.match(pathname)

              const handleClick = () => {
                tapFeedback()
                if (item.isMore) {
                  setIsMoreOpen(true)
                  return
                }
                router.push(item.href)
              }

              // Prefetch on intent only (once per session) so a tap feels instant
              // without prefetching every tab on page load.
              const prefetchIntent = item.isMore
                ? undefined
                : () => {
                    prefetchOnce(router, item.href)
                  }

              // Copilot center button — elevated design
              if (item.isCopilot) {
                return (
                  <div key={item.label} className="relative flex justify-center h-full items-center z-10">
                    <button
                      type="button"
                      onClick={handleClick}
                      onMouseEnter={prefetchIntent}
                      onFocus={prefetchIntent}
                      onTouchStart={prefetchIntent}
                      aria-current={isActive ? 'page' : undefined}
                      className="absolute -top-7 flex flex-col items-center justify-center rounded-2xl outline-none focus-visible:ring-2 focus-visible:ring-sky-500"
                    >
                      <motion.div
                        whileTap={{ scale: SCALE.pressIcon }}
                        transition={spring('press', reduced)}
                        className={cn(
                          'w-14 h-14 rounded-full flex items-center justify-center border-2 transition-[background-color,border-color,box-shadow] duration-base',
                          isActive
                            ? 'bg-gradient-to-br from-[#007AFF] to-[#00D9FF] border-transparent shadow-[0_0_24px_rgba(0,217,255,0.5),0_4px_16px_rgba(0,122,255,0.4)]'
                            : 'bg-surface-raised border-line-subtle shadow-[0_4px_14px_rgba(0,0,0,0.22)]'
                        )}
                        style={{
                          backdropFilter: 'blur(20px)',
                        }}
                      >
                        <img 
                          src="/logo-sm.webp"
                          width={48}
                          height={48}
                          decoding="async"
                          alt="Copilot" 
                          className={cn(
                            'w-12 h-12 object-contain scale-[1.2] transition-[filter,opacity] duration-base',
                            isActive ? 'brightness-[0] invert drop-shadow-[0_0_12px_rgba(255,255,255,0.8)]' : 'brand-logo opacity-100'
                          )}
                        />
                      </motion.div>
                      <span
                        className={cn(
                          'text-[11px] leading-none mt-1 font-semibold transition-colors',
                          isActive ? ACTIVE_TEXT : 'text-fg-secondary'
                        )}
                      >
                        {item.label}
                      </span>
                    </button>
                  </div>
                )
              }

              return (
                <button
                  key={item.label}
                  type="button"
                  onClick={handleClick}
                  onMouseEnter={prefetchIntent}
                  onFocus={prefetchIntent}
                  onTouchStart={prefetchIntent}
                  aria-current={isActive && !item.isMore ? 'page' : undefined}
                  aria-haspopup={item.isMore ? 'dialog' : undefined}
                  className="relative flex min-h-[3.25rem] flex-col items-center justify-center gap-0.5 py-1 text-[11px] leading-none font-medium transition-all z-10 w-full rounded-2xl outline-none focus-visible:ring-2 focus-visible:ring-sky-500"
                >
                  <motion.div
                    whileTap={{ scale: SCALE.pressIcon }}
                    transition={spring('press', reduced)}
                    className="relative flex h-8 w-12 items-center justify-center rounded-2xl"
                  >
                    {isActive && (
                      <motion.div
                        layoutId="active-nav-indicator"
                        className="absolute inset-0 bg-sky-600/10 dark:bg-cyan-400/15 rounded-2xl"
                        transition={spring('indicator', reduced)}
                      />
                    )}
                    {/* Keyed on isActive: the icon that just became active winds up, overshoots, settles. */}
                    <motion.span
                      key={isActive ? 'on' : 'off'}
                      initial={isActive && !reduced ? { scale: SCALE.pop[0] } : false}
                      animate={isActive && !reduced ? { scale: [...SCALE.pop] } : { scale: 1 }}
                      transition={{ ...tween('slow', 'standard', reduced), times: [...POP_TIMES] }}
                      className={cn('relative z-10 transition-colors', isActive ? ACTIVE_TEXT : 'text-fg-secondary')}
                    >
                      {item.icon}
                    </motion.span>
                  </motion.div>
                  <span className={cn('mt-0.5 transition-colors', isActive ? cn(ACTIVE_TEXT, 'font-semibold') : 'text-fg-secondary')}>
                    {item.label}
                  </span>
                </button>
              )
            })}
          </div>
        </div>
      </nav>

      <MoreMenu open={isMoreOpen} onClose={() => setIsMoreOpen(false)} />
    </>
  )
}

