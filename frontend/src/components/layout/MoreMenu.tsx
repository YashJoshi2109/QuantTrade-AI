'use client'

import { useRouter } from 'next/navigation'
import {
  Bell,
  BellRing,
  Bookmark,
  Briefcase,
  CalendarDays,
  ChevronRight,
  Coins,
  Compass,
  DollarSign,
  FileText,
  Filter,
  Globe,
  HelpCircle,
  Info,
  Lightbulb,
  LogOut,
  MessageCircle,
  Brain as BrainIcon,
  Settings,
  ShieldAlert,
  ShieldCheck,
  Swords,
  User,
  X,
} from 'lucide-react'
import { cn } from '@/lib/utils'
import { useAuth } from '@/contexts/AuthContext'
import { useEffect, useState } from 'react'
import { getSubscriptionStatus, SubscriptionStatus } from '@/lib/api'
import { useIntentPrefetch } from '@/lib/intentPrefetch'
import { tapFeedback } from '@/lib/motion'
import { BottomSheet } from '@/components/motion/BottomSheet'
import { useSystemStatus } from '@/components/status/SystemStatusProvider'
import { STATE_DOT, pillView } from '@/lib/systemStatus'

interface MoreMenuProps {
  open: boolean
  onClose: () => void
}

interface MenuItemProps {
  icon: React.ReactNode
  title: string
  description: string
  href?: string
  badge?: string
  badgeColor?: string
  danger?: boolean
  onClick?: () => void
}

/** Sections that are live but still under construction (see PreviewBanner). */
const PREVIEW_BADGE = 'text-amber-700 bg-amber-500/10 border-amber-500/40 dark:text-amber-300'

/** Mobile home of the quiet status dot: the page-top strip only appears on trouble. */
function StatusMenuItem() {
  const { data, failed } = useSystemStatus()
  const view = pillView(data, failed)
  return (
    <MenuItem
      icon={
        <span className="flex h-4 w-4 items-center justify-center" aria-hidden>
          <span className={cn('h-2.5 w-2.5 rounded-full', view.tone === 'unknown' ? 'bg-slate-400' : STATE_DOT[view.tone])} />
        </span>
      }
      title="System status"
      description={view.label}
      href="/status"
    />
  )
}

function MenuItem({
  icon,
  title,
  description,
  href,
  badge,
  badgeColor,
  danger,
  onClick,
}: MenuItemProps) {
  const router = useRouter()
  // Danger items (sign out) are actions, not routes: never prefetch them.
  const intent = useIntentPrefetch(danger ? null : href)

  const handleClick = () => {
    tapFeedback()
    if (danger && onClick) {
      onClick()
      return
    }
    if (href) {
      router.push(href)
    }
    if (onClick) {
      onClick()
    }
  }

  return (
    <button
      type="button"
      onClick={handleClick}
      {...intent}
      className={cn(
        'w-full flex items-center justify-between rounded-2xl px-3 py-3 mb-2',
        'bg-surface-raised border border-line-subtle backdrop-blur-xl',
        // Press squash comes from the global button rule in globals.css.
        'text-left',
        danger && 'bg-red-500/5 border-red-500/30 text-red-400'
      )}
    >
      <div className="flex min-w-0 flex-1 items-center gap-3">
        {/* shrink-0: long descriptions used to squeeze the icon, so text started at x=90 on some rows and x=94 on others. */}
        <div
          className={cn(
            'w-9 h-9 shrink-0 rounded-full flex items-center justify-center',
            danger ? 'bg-red-500/20 text-red-400' : 'bg-surface-overlay text-fg-primary'
          )}
        >
          {icon}
        </div>
        <div className="flex min-w-0 flex-col">
          <span className={cn('text-sm font-medium text-fg-primary', danger && 'text-red-400')}>{title}</span>
          <span className={cn('text-[11px] text-fg-secondary', danger && 'text-red-300/80')}>
            {description}
          </span>
        </div>
      </div>
      <div className="ml-2 flex shrink-0 items-center gap-2">
        {badge && (
          <span
            className={cn(
              'text-[10px] px-2 py-0.5 rounded-full border border-line-subtle',
              badgeColor ?? 'text-cyan-300 bg-cyan-500/10 border-cyan-400/40'
            )}
          >
            {badge}
          </span>
        )}
        {!danger && <ChevronRight className="w-4 h-4 text-fg-muted" />}
      </div>
    </button>
  )
}

export default function MoreMenu({ open, onClose }: MoreMenuProps) {
  const { isAuthenticated, logout, user } = useAuth()
  const router = useRouter()
  const [subscription, setSubscription] = useState<SubscriptionStatus | null>(null)

  // Only fetch while the sheet is open: BottomNav is mounted on every page
  // (and twice where a page renders both the desktop and mobile shells).
  useEffect(() => {
    if (!isAuthenticated) {
      setSubscription(null)
      return
    }
    if (!open) return
    let cancelled = false
    ;(async () => {
      try {
        const status = await getSubscriptionStatus()
        if (!cancelled) setSubscription(status)
      } catch {
        if (!cancelled) setSubscription(null)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [isAuthenticated, open])

  const hasActiveSubscription = !!subscription?.has_active

  return (
    <BottomSheet
      open={open}
      onClose={onClose}
      labelledBy="more-menu-title"
      mobileOnly
      zClassName="z-50"
      className="max-w-md"
      testId="more-menu"
      header={
        <div className="flex flex-col px-4 pb-2 pt-1">
          <div className="flex items-center justify-between mb-2">
            <div>
              <h2 id="more-menu-title" className="text-sm font-semibold tracking-wide text-fg-primary">More</h2>
              <p className="text-[11px] text-fg-secondary">Explore tools, settings and help.</p>
            </div>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close menu"
              className="flex h-11 w-11 items-center justify-center rounded-full bg-surface-raised border border-line-subtle text-fg-secondary active:scale-95"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>
      }
    >
        <div className="min-h-0 flex-1 px-4 pb-3 space-y-4 max-h-[70dvh] overflow-y-auto overscroll-contain scrollbar-hide">
          {/* Groups mirror lib/navGroups (desktop sidebar): at most five per group,
              most-used first. Home, Markets, Copilot and Research live in the tab bar. */}
          <div>
            <p className="text-[11px] font-semibold uppercase tracking-[0.16em] text-fg-muted mb-1.5">
              Your money
            </p>
            <MenuItem
              icon={<Bookmark className="w-4 h-4 text-yellow-400" />}
              title="Watchlist"
              description="Track your favorite symbols in one place."
              href="/watchlist"
            />
            <MenuItem
              icon={<Briefcase className="w-4 h-4 text-indigo-400" />}
              title="Portfolio"
              description="Holdings, P&L, allocation and simulated paper trading."
              href="/portfolio"
            />
            <MenuItem
              icon={<BellRing className="w-4 h-4 text-amber-400" />}
              title="Price Alerts"
              description="Price, daily-move and RSI alerts on any ticker."
              href="/alerts"
            />
          </div>

          <div>
            <p className="text-[11px] font-semibold uppercase tracking-[0.16em] text-fg-muted mb-1.5">
              Research tools
            </p>
            <MenuItem
              icon={<Filter className="w-4 h-4 text-emerald-400" />}
              title="Stock Screener"
              description="Filter stocks by valuation, growth, dividends, RSI and trend."
              href="/screener"
            />
            <MenuItem
              icon={<CalendarDays className="w-4 h-4 text-amber-500" />}
              title="Earnings Calendar"
              description="Upcoming reports, EPS and revenue vs. estimates."
              href="/earnings"
            />
            <MenuItem
              icon={<Coins className="w-4 h-4 text-emerald-500" />}
              title="Dividends"
              description="Ex-dividend calendar and your projected dividend income."
              href="/dividends"
            />
            <MenuItem
              icon={<Compass className="w-4 h-4 text-indigo-400" />}
              title="Outlook"
              description="Implied moves, event calendar, hedge and scenario planners."
              href="/outlook"
            />
          </div>

          <div>
            <p className="text-[11px] font-semibold uppercase tracking-[0.16em] text-fg-muted mb-1.5">
              Learn and build
            </p>
            <MenuItem
              icon={<ShieldAlert className="w-4 h-4 text-amber-400" />}
              title="Backtesting"
              description="Test strategies against historical data."
              href="/backtest"
            />
            <MenuItem
              icon={<Lightbulb className="w-4 h-4 text-purple-400" />}
              title="Ideas Lab"
              description="See curated trade setups from AI."
              href="/ideas-lab"
            />
            <MenuItem
              icon={<MessageCircle className="w-4 h-4 text-cyan-400" />}
              title="Community"
              description="Financial discussions, analysis and ideas."
              href="/community"
            />
            <MenuItem
              icon={<DollarSign className="w-4 h-4 text-amber-500" />}
              title="CoinRealm Game"
              description="Play the financial literacy RPG."
              href="/game"
            />
            <MenuItem
              icon={<BrainIcon className="w-4 h-4 text-violet-400" />}
              title="MLOps"
              description="ML model registry, training and monitoring."
              href="/mlops"
              badge="Preview"
              badgeColor={PREVIEW_BADGE}
            />
          </div>

          {/* Admin (cosmetic: the server 404s /admin for non-admins) */}
          {user?.is_admin && (
            <div>
              <p className="text-[11px] font-semibold uppercase tracking-[0.16em] text-fg-muted mb-1.5">Admin</p>
              <MenuItem
                icon={<ShieldCheck className="w-4 h-4 text-cyan-400" />}
                title="Admin console"
                description="Users, AI spend, revenue, system health and audit."
                href="/admin"
              />
            </div>
          )}

          {/* Account */}
          <div>
            <p className="text-[11px] font-semibold uppercase tracking-[0.16em] text-fg-muted mb-1.5">
              Account
            </p>
            <MenuItem
              icon={<User className="w-4 h-4 text-blue-400" />}
              title="Profile"
              description="Manage your trading identity and profile."
              href="/settings/profile"
            />
            <MenuItem
              icon={<DollarSign className="w-4 h-4 text-green-400" />}
              title={hasActiveSubscription ? 'Subscription' : 'Pricing'}
              description={
                hasActiveSubscription
                  ? 'View your current plan and manage billing.'
                  : 'Change or upgrade your subscription.'
              }
              href={hasActiveSubscription ? '/settings' : '/pricing'}
              badge={hasActiveSubscription ? undefined : 'Pro'}
              badgeColor={
                hasActiveSubscription
                  ? undefined
                  : 'text-emerald-300 bg-emerald-500/10 border-emerald-400/40'
              }
            />
            <MenuItem
              icon={<Bell className="w-4 h-4 text-orange-400" />}
              title="Notifications"
              description="Control alerts, emails and signals."
              href="/settings/notifications"
            />
          </div>

          {/* Settings & Support */}
          <div>
            <p className="text-[11px] font-semibold uppercase tracking-[0.16em] text-fg-muted mb-1.5">
              Settings &amp; Support
            </p>
            <MenuItem
              icon={<Settings className="w-4 h-4 text-fg-secondary" />}
              title="Settings"
              description="Tune your workspace and preferences."
              href="/settings"
            />
            <MenuItem
              icon={<Info className="w-4 h-4 text-fg-secondary" />}
              title="About"
              description="Product scope, data sources, and contact."
              href="/about"
            />
            <StatusMenuItem />
            <MenuItem
              icon={<HelpCircle className="w-4 h-4 text-cyan-400" />}
              title="Help Center"
              description="FAQs, guides and troubleshooting."
              href="/help"
            />
            <MenuItem
              icon={<FileText className="w-4 h-4 text-fg-secondary" />}
              title="Terms & Privacy"
              description="Legal, risk disclosures and policies."
              href="/legal"
            />
          </div>

          {/* Account Actions */}
          {isAuthenticated && (
            <div className="pb-1">
              <p className="text-[11px] font-semibold uppercase tracking-[0.16em] text-fg-muted mb-1.5">
                Account Actions
              </p>
              <MenuItem
                icon={<LogOut className="w-4 h-4" />}
                title="Sign Out"
                description="Securely sign out from this device."
                danger
                onClick={async () => {
                  await logout()
                  onClose()
                  router.push('/auth')
                }}
              />
            </div>
          )}
        </div>

        <div className="px-4 pt-2 pb-3 border-t border-line-subtle text-[10px] text-fg-muted flex items-center justify-between">
          <span>QuantTrade AI v1.0 • Next-gen trading copilot</span>
          <span>© {new Date().getFullYear()} QuantTrade Labs</span>
        </div>
    </BottomSheet>
  )
}

