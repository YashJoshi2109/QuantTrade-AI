'use client'

import { useState, useEffect, ReactNode, useMemo } from 'react'
import IntentLink from '@/components/nav/IntentLink'
import { motion } from 'framer-motion'
import { groupNavItems } from '@/lib/navGroups'
import { spring, useMotionPrefs } from '@/lib/motion'
import { usePathname } from 'next/navigation'
import {
  LayoutDashboard,
  TrendingUp,
  Bookmark,
  Briefcase,
  FileText,
  Lightbulb,
  Settings,
  Search,
  HelpCircle,
  Activity,
  Zap,
  LogIn,
  LogOut,
  Menu,
  ChevronLeft,
  X,
  Globe,
  Info,
  Sparkles,
  Swords,
  MessageCircle,
  Bell,
  BellRing,
  Compass,
  Plus,
  Brain,
  Filter,
  CalendarDays,
  Coins,
  ShieldCheck,
} from 'lucide-react'
import SystemStatusPill from './status/SystemStatusPill'
import UnifiedNotificationCenter from './UnifiedNotificationCenter'
import MarketTicker from './MarketTicker'
import SiteFooter from './SiteFooter'
import BottomNav from './layout/BottomNav'
import { MobileStatusBar } from './layout/MobileLayout'
import { useMediaQuery } from '@/hooks/use-media-query'
import HelpDialog from './HelpDialog'
import { getSubscriptionStatus } from '@/lib/api'
import GlobalSearch from '@/components/search/GlobalSearch'
import { useMarketStatus } from '@/hooks/useMarketRefresh'
import { useAuth } from '@/contexts/AuthContext'
import { BB8ThemeToggle } from '@/components/ui/star-wars-toggle-switch'

interface AppLayoutProps {
  children: ReactNode
  symbol?: string
  hideFooter?: boolean
  hideSidebar?: boolean
}

function HeaderTooltip({
  label,
  detail,
  children,
}: {
  label: string
  detail: string
  children: ReactNode
}) {
  return (
    <div className="relative group">
      {children}
      <div className="pointer-events-none absolute top-full right-0 mt-2 w-52 rounded-lg border border-line-subtle bg-chrome/95 px-3 py-2 text-[10px] opacity-0 translate-y-1 group-hover:opacity-100 group-hover:translate-y-0 transition-all shadow-xl z-50">
        <div className="text-fg-primary font-semibold">{label}</div>
        <div className="text-fg-muted mt-0.5">{detail}</div>
      </div>
    </div>
  )
}

// Market Status Indicator Component
function MarketStatusIndicator({ compact = false }: { compact?: boolean }) {
  // Shared app-wide market-status query (one poll, 429 backoff).
  const { data: marketStatus, isLoading } = useMarketStatus()

  const isOpen = marketStatus?.is_open ?? false
  const statusText = marketStatus?.status ?? 'CLOSED'

  if (compact) {
    return (
      <HeaderTooltip
        label="Market Status"
        detail={isLoading ? 'Checking exchange session.' : `NYSE + NASDAQ session is ${statusText}.`}
      >
        <div
          className={`hidden lg:flex items-center gap-2 px-2.5 py-1.5 rounded-lg border text-xs font-mono ${
            isOpen
              ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300'
              : 'bg-surface-raised/50 border-line-subtle text-fg-secondary'
          }`}
        >
          <span className={`w-2 h-2 rounded-full ${isOpen ? 'bg-emerald-400 animate-pulse' : 'bg-red-400'}`} />
          <span className="uppercase tracking-wider text-[10px] text-fg-muted">MKT</span>
          <span className={`font-bold ${isOpen ? 'text-emerald-300' : 'text-red-300'}`}>
            {isLoading ? 'LOAD' : statusText}
          </span>
        </div>
      </HeaderTooltip>
    )
  }

  return (
    <div className="p-4 border-t border-line-subtle/50">
      <div className="hud-stat p-3">
        <div className="flex items-center gap-2 mb-2">
          <div className={`w-2 h-2 rounded-full ${isOpen ? 'bg-green-400 animate-pulse' : 'bg-red-400'}`} />
          <span className={`text-xs font-bold ml-3 ${isOpen ? 'text-green-400' : 'text-red-400'}`}>
            {isLoading ? 'LOADING...' : statusText}
          </span>
        </div>
        <div className="text-[10px] text-fg-muted font-mono">
          {isLoading ? 'Checking...' : `Market: ${statusText} · NYSE · NASDAQ`}
        </div>
      </div>
    </div>
  )
}

export default function AppLayout({ children, symbol, hideFooter, hideSidebar = false }: AppLayoutProps) {
  const pathname = usePathname()
  const { user, isAuthenticated, logout, isLoading: authLoading } = useAuth()
  const [planPro, setPlanPro] = useState(false)
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false)
  const [helpOpen, setHelpOpen] = useState(false)

  // Load sidebar state from localStorage on mount
  useEffect(() => {
    const saved = localStorage.getItem('sidebarCollapsed')
    if (saved !== null) {
      setSidebarCollapsed(saved === 'true')
    }
  }, [])

  // Save sidebar state to localStorage
  const toggleSidebar = () => {
    const newState = !sidebarCollapsed
    setSidebarCollapsed(newState)
    localStorage.setItem('sidebarCollapsed', String(newState))
  }

  // Close mobile menu when route changes
  useEffect(() => {
    setMobileMenuOpen(false)
  }, [pathname])

  // Tablet (md..lg): the sidebar is always the 5rem icon rail, so 768-1023px
  // keeps a persistent nav (the BottomNav is phone-only). The saved preference
  // applies from lg up. Width comes from CSS classes so there is no layout
  // shift before this query resolves; JS only decides whether labels render.
  const isTablet = useMediaQuery('(min-width: 768px) and (max-width: 1023.98px)')
  const railOnly = sidebarCollapsed || isTablet

  const isGameActive = pathname?.startsWith('/game')

  useEffect(() => {
    if (!isAuthenticated || authLoading) {
      setPlanPro(false)
      return
    }
    getSubscriptionStatus()
      .then((s) => setPlanPro(!!s.is_pro))
      .catch(() => setPlanPro(false))
  }, [isAuthenticated, authLoading])

  const menuItems = useMemo(
    () => [
      { id: 'dashboard', label: 'Dashboard', icon: LayoutDashboard, href: '/' },
      { id: 'copilot', label: 'AI Copilot', icon: Sparkles, href: '/copilot' },
      { id: 'markets', label: 'Markets', icon: TrendingUp, href: '/markets' },
      { id: 'watchlist', label: 'Watchlist', icon: Bookmark, href: '/watchlist' },
      { id: 'portfolio', label: 'Portfolio', icon: Briefcase, href: '/portfolio' },
      { id: 'earnings', label: 'Earnings', icon: CalendarDays, href: '/earnings' },
      { id: 'dividends', label: 'Dividends', icon: Coins, href: '/dividends' },
      { id: 'outlook', label: 'Outlook', icon: Compass, href: '/outlook' },
      { id: 'research', label: 'Research', icon: FileText, href: '/research' },
      { id: 'screener', label: 'Screener', icon: Filter, href: '/screener' },
      { id: 'backtest', label: 'Backtest', icon: Activity, href: '/backtest' },
      { id: 'ideas', label: 'Ideas Lab', icon: Lightbulb, href: '/ideas-lab' },
      { id: 'mlops', label: 'MLOps', icon: Brain, href: '/mlops', badge: 'Preview' },
      { id: 'community', label: 'Community', icon: MessageCircle, href: '/community' },
      { id: 'notifications', label: 'Notifications', icon: Bell, href: '/notifications' },
      { id: 'alerts', label: 'Price Alerts', icon: BellRing, href: '/alerts' },
      { id: 'game', label: 'CoinRealm', icon: Swords, href: '/game', amber: true },
      {
        id: 'pricing',
        label: 'Pricing',
        icon: Zap,
        href: '/pricing',
        badge: planPro ? 'Pro' : undefined,
      },
      { id: 'settings', label: 'Settings', icon: Settings, href: '/settings' },
      // Cosmetic only: the server 404s /admin for non-admins.
      ...(user?.is_admin ? [{ id: 'admin', label: 'Admin', icon: ShieldCheck, href: '/admin' }] : []),
    ],
    [planPro, user?.is_admin]
  )
  const groupedMenu = useMemo(() => groupNavItems(menuItems), [menuItems])
  const { reduced } = useMotionPrefs()

  return (
    <div className="min-h-screen">
      {/* Market Ticker Bar */}
      <div className="fixed top-0 left-0 right-0 z-[51] hidden md:block">
        <MarketTicker />
      </div>

      {/* Fixed Header (md and up) — md:top-11 clears the ticker so the alert bell badge does not crowd the status pill.
          Below md the mobile shell (status row + BottomNav) replaces it, like MobileLayout. */}
      <header className="hidden md:block fixed top-0 md:top-11 left-0 right-0 h-14 z-50">
        <div className="absolute inset-0 bg-chrome/95 backdrop-blur-xl border-b border-line-subtle" />
        <div className="relative h-full flex items-center px-4 md:px-6 gap-2 md:gap-4 md:pt-1">
          {/* Menu Button */}
          <button
            onClick={() => setMobileMenuOpen(!mobileMenuOpen)}
            className={`${!hideSidebar ? 'md:hidden' : ''} p-2 rounded-lg hover:bg-surface-raised/50 text-fg-muted hover:text-fg-primary transition-colors`}
            aria-label="Toggle menu"
          >
            {mobileMenuOpen ? <X className="w-5 h-5" /> : <Menu className="w-5 h-5" />}
          </button>

          {/* Logo */}
          <IntentLink href="/" className="flex items-center gap-2 group">
            <div className="w-8 h-8 rounded-xl border border-cyan-500/20 flex items-center justify-center overflow-hidden">
              <img src="/logo-sm.webp" width={28} height={28} decoding="async" alt="QuantTrade AI" className="brand-logo w-7 h-7 object-contain scale-150" />
            </div>
            <span className="hidden sm:block text-lg font-bold bg-gradient-to-r from-blue-400 to-cyan-400 bg-clip-text text-transparent">
              QuantTrade AI
            </span>
          </IntentLink>

          {/* Desktop Sidebar Toggle */}
          {!hideSidebar && (
            <button
              onClick={toggleSidebar}
              className="hidden lg:flex p-2 rounded-lg hover:bg-surface-raised/50 text-fg-muted hover:text-fg-primary transition-colors"
              title={sidebarCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
              aria-label={sidebarCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            >
              {sidebarCollapsed ? <Menu className="w-5 h-5" /> : <ChevronLeft className="w-5 h-5" />}
            </button>
          )}

          {/* Search Bar - Hidden on mobile ("/" or ⌘K focuses it; components/search) */}
          <GlobalSearch className="hidden flex-1 max-w-xl md:block" />

          {/* Actions — extra gap before bell so badge does not overlap API chip */}
          <div className="flex items-center gap-2 sm:gap-2.5 shrink-0 md:ml-1">
            {/* Live status of every dependency (desktop popover / mobile bottom sheet) */}
            <SystemStatusPill className="shrink-0" />
            <MarketStatusIndicator compact={true} />
            {/* Live visitors removed — not providing real-time data */}
            <HeaderTooltip
              label="About QuantTrade"
              detail="Product scope, data sources, and operator details."
            >
              <IntentLink
                href="/about"
                className="hud-button p-2 flex items-center justify-center text-fg-muted hover:text-cyan-300 transition-colors rounded-lg hover:bg-surface-raised/60 border border-transparent hover:border-line-subtle shrink-0"
                aria-label="About this product"
                title="About"
              >
                <Info className="w-5 h-5" aria-hidden />
              </IntentLink>
            </HeaderTooltip>
            <div className="shrink-0">
              <BB8ThemeToggle />
            </div>
            <div className="shrink-0 relative z-[52]">
              <UnifiedNotificationCenter />
            </div>
            <HeaderTooltip
              label="Help"
              detail="Shortcuts, product info, and data disclaimer."
            >
              <button
                type="button"
                onClick={() => setHelpOpen(true)}
                className="hud-button p-2 hidden sm:flex items-center justify-center text-fg-muted hover:text-cyan-300 hover:bg-surface-raised/60 rounded-lg border border-transparent hover:border-line-subtle transition-colors"
                aria-label="Help"
                aria-expanded={helpOpen}
                aria-haspopup="dialog"
              >
                <HelpCircle className="w-5 h-5" aria-hidden />
              </button>
            </HeaderTooltip>
          </div>
        </div>
      </header>

      <HelpDialog open={helpOpen} onClose={() => setHelpOpen(false)} />

      {/* Mobile Menu Overlay */}
      {mobileMenuOpen && (
        <div 
          className={`fixed inset-0 bg-black/50 z-40 ${!hideSidebar ? 'md:hidden' : ''}`} 
          onClick={() => setMobileMenuOpen(false)}
        />
      )}

      {/* Fixed Sidebar */}
      <aside 
        data-sidebar=""
        className={`fixed left-0 top-14 md:top-[6.25rem] bottom-0 z-40 transition-all duration-300 ${
          mobileMenuOpen ? 'translate-x-0' : '-translate-x-full'
        } ${!hideSidebar ? 'md:translate-x-0' : ''} w-[14rem] md:w-[5rem] ${sidebarCollapsed ? '' : 'lg:w-[14rem]'}`}
        >
          <div className="absolute inset-0 bg-chrome/95 backdrop-blur-xl border-r border-line-subtle" />
          <div className="relative h-full flex flex-col overflow-hidden">
            {/* Navigation */}
            <nav className="flex-1 p-4 overflow-y-auto">
              {/* Miller/Hick: small named groups (lib/navGroups, shared with the mobile More sheet). */}
              {groupedMenu.map((group, gi) => (
              <div key={group.id} role="group" aria-labelledby={railOnly ? undefined : `nav-group-${group.id}`} aria-label={railOnly ? group.label : undefined} className={gi > 0 ? 'mt-3' : undefined}>
                {railOnly ? (
                  gi > 0 && <div className="mx-3 mb-3 h-px bg-line-subtle" aria-hidden />
                ) : (
                  <div id={`nav-group-${group.id}`} className="sidebar-label hud-label mb-1.5 px-2">{group.label}</div>
                )}
              <ul className="space-y-0.5">
                {group.items.map((item) => {
                  const Icon = item.icon
                  const isActive = item.id === 'game' ? isGameActive : pathname === item.href
                  const isAmber = (item as { amber?: boolean }).amber
                  return (
                    <li key={item.id}>
                      <IntentLink
                        href={item.href}
                        className={`relative w-full flex items-center ${railOnly ? 'justify-center' : 'gap-3'} px-4 py-2.5 min-h-[44px] rounded-xl transition-all group ${
                          isAmber
                            ? isActive
                              ? 'bg-amber-500/15 border border-amber-500/30 text-amber-300'
                              : 'text-amber-500/70 hover:text-amber-400 hover:bg-amber-500/10 border border-transparent hover:border-amber-500/20'
                            : isActive
                            ? 'bg-gradient-to-r from-blue-500/20 to-cyan-500/10 text-white'
                            : 'text-fg-muted hover:text-fg-primary hover:bg-surface-raised/50'
                        }`}
                        title={railOnly ? item.label : undefined}
                      >
                        {isActive && !railOnly && !isAmber && (
                          // Shared layoutId: the bar slides between items (slow in/out, small follow-through).
                          <motion.div
                            layoutId="sidebar-active-bar"
                            transition={spring('indicator', reduced)}
                            className="absolute left-0 top-1/2 -translate-y-1/2 w-1 h-8 bg-gradient-to-b from-blue-400 to-cyan-400 rounded-r-full"
                          />
                        )}
                        <Icon className={`w-5 h-5 ${isAmber ? (isActive ? 'text-amber-400' : 'group-hover:text-amber-400') : isActive ? 'text-blue-400' : 'group-hover:text-blue-400'} transition-colors`} />
                        {!railOnly && (
                          <>
                            <span className="sidebar-label min-w-0 truncate whitespace-nowrap font-medium text-sm">{item.label}</span>
                            {(item as { badge?: string }).badge && (
                              <span className="sidebar-label ml-auto text-xs px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-700 dark:text-amber-400 border border-amber-500/30 font-bold">
                                {(item as { badge?: string }).badge}
                              </span>
                            )}
                            {isActive && !isAmber && (
                              <Zap className="sidebar-label w-3 h-3 text-cyan-400 ml-auto" />
                            )}
                          </>
                        )}
                      </IntentLink>
                      {item.id === 'community' && pathname?.startsWith('/community') && !railOnly && (
                        <div className="sidebar-label ml-8 mt-1 space-y-0.5">
                          {[
                            { label: 'Feed', href: '/community', icon: MessageCircle },
                            { label: 'Discover', href: '/community/discover', icon: Compass },
                            { label: 'Search', href: '/community/search', icon: Search },
                            { label: 'Bookmarks', href: '/community/bookmarks', icon: Bookmark },
                            { label: 'Create', href: '/community/create', icon: Plus },
                          ].map(sub => {
                            const SubIcon = sub.icon
                            return (
                              <IntentLink
                                key={sub.href}
                                href={sub.href}
                                className={`flex items-center gap-2 px-3 py-1.5 rounded-lg text-xs transition-colors ${
                                  pathname === sub.href
                                    ? 'text-cyan-400 bg-cyan-500/10'
                                    : 'text-fg-muted hover:text-fg-secondary hover:bg-white/[0.03]'
                                }`}
                              >
                                <SubIcon className="w-3.5 h-3.5" />
                                {sub.label}
                              </IntentLink>
                            )
                          })}
                        </div>
                      )}
                    </li>
                  )
                })}
              </ul>
              </div>
              ))}
            </nav>

            {/* User Profile */}
            <div className={`p-4 border-t border-line-subtle/50 ${railOnly ? 'flex justify-center' : ''}`}>
              {isAuthenticated && user ? (
                <div className={`hud-card p-3 flex items-center ${railOnly ? 'justify-center' : 'gap-3'}`}>
                  <div className="relative" title={railOnly ? (user.username || user.full_name || undefined) : undefined}>
                    {user.avatar_url ? (
                      <img src={user.avatar_url} alt={user.username} className="w-10 h-10 rounded-xl object-cover" />
                    ) : (
                      <div className="w-10 h-10 rounded-xl bg-gradient-to-br from-blue-500 to-cyan-500 flex items-center justify-center">
                        <span className="text-white text-sm font-bold">
                          {user.username?.slice(0, 2).toUpperCase() || 'U'}
                        </span>
                      </div>
                    )}
                    <div className="absolute -bottom-1 -right-1 w-4 h-4 bg-green-500 rounded-full border-2 border-[#0d1321]" />
                  </div>
                  {!railOnly && (
                    <div className="sidebar-label flex-1 min-w-0">
                      <div className="text-sm font-bold text-white truncate">{user.username || user.full_name}</div>
                      <button 
                        onClick={logout}
                        className="text-xs text-fg-muted hover:text-red-400 flex items-center gap-1 transition-colors"
                      >
                        <LogOut className="w-3 h-3" />
                        Sign Out
                      </button>
                    </div>
                  )}
                </div>
              ) : (
                <IntentLink href="/auth" className={`hud-card p-3 flex items-center ${railOnly ? 'justify-center' : 'gap-3'} hover:border-blue-500/30 transition-all`} title={railOnly ? 'Sign In' : undefined}>
                  <div className="w-10 h-10 rounded-xl bg-surface-raised flex items-center justify-center">
                    <LogIn className="w-5 h-5 text-blue-400" />
                  </div>
                  {!railOnly && (
                    <div className="sidebar-label flex-1">
                      <div className="text-sm font-bold text-white">Sign In</div>
                      <div className="text-xs text-fg-muted">Access all features</div>
                    </div>
                  )}
                </IntentLink>
              )}
            </div>
          </div>
        </aside>

      {/* Mobile shell: same status row as MobileLayout; BottomNav is md:hidden itself */}
      <div className="md:hidden">
        <MobileStatusBar />
      </div>

      {/* Main Content Area */}
      <main 
        data-main-content=""
        tabIndex={-1}
        className={`pb-[var(--bottom-nav-h)] md:pb-0 md:pt-[6.25rem] min-h-screen focus:outline-none transition-all duration-300 ${hideSidebar ? '' : sidebarCollapsed ? 'md:ml-[5rem]' : 'md:ml-[5rem] lg:ml-[14rem]'}`}
      >
        <div className="h-full overflow-y-auto px-4 md:px-6 py-4 md:py-6">
          {children}
          {!hideFooter && <SiteFooter />}
        </div>
      </main>

      <BottomNav />
    </div>
  )
}
