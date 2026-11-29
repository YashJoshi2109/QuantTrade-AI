'use client'

/**
 * Pricing page (desktop + mobile share every fact via lib/pricing.ts).
 *
 * Honest positioning: every tool is in Free; Pro raises the AI limits and adds
 * email alerts. Every number comes from PLAN_LIMITS, which a backend test pins
 * to what the server enforces (backend/tests/test_pricing_parity.py).
 */
import { useEffect, useRef, useState } from 'react'
import { useRouter } from 'next/navigation'
import Link from 'next/link'
import { AnimatePresence, motion, useInView, useReducedMotion } from 'framer-motion'
import { AlertCircle, ArrowRight, Check, ChevronDown, CreditCard, Crown, Lock, Minus, Shield, Tag, Clock, Users } from 'lucide-react'
import AppLayout from '@/components/AppLayout'
import MobileLayout from '@/components/layout/MobileLayout'
import { useAuth } from '@/contexts/AuthContext'
import {
  STRIPE_PAYMENT_LINK_MONTHLY,
  STRIPE_PAYMENT_LINK_YEARLY,
  STRIPE_PROMO_CUSTOMER_CODE,
  buildStripePaymentLinkUrl,
} from '@/lib/stripe-payment'
import { getSubscriptionStatus, type SubscriptionStatus } from '@/lib/api'
import {
  FREE_INCLUDED, PLAN_GROUPS, PLAN_LIMITS, PRO_HIGHLIGHTS, PRO_MONTHLY, PRO_YEARLY_TOTAL, PRO_YEARLY_TRIAL_DAYS, type PlanRow,
} from '@/lib/pricing'
import PageHeading from '@/components/seo/PageHeading'
import { TabGroup, TabIndicator } from '@/components/motion/TabIndicator'
import NumberRoll from '@/components/motion/NumberRoll'
import { EASE, durationS } from '@/lib/motion'
import { cn } from '@/lib/utils'

type Interval = 'monthly' | 'yearly'

const WELCOME_PROMO_AMOUNT_LABEL = '$15'
const YEARLY_PER_MONTH = Math.round((PRO_YEARLY_TOTAL / 12) * 100) / 100
const ANNUAL_SAVINGS = Math.round(PRO_MONTHLY * 12 - PRO_YEARLY_TOTAL)
const SAVE_PERCENT = Math.round((1 - PRO_YEARLY_TOTAL / (PRO_MONTHLY * 12)) * 100)
const FREE_AI = PLAN_LIMITS.free.aiRequestsPerDay
const PRO_AI = PLAN_LIMITS.pro.aiRequestsPerDay

const TRUST = [
  { icon: Lock, label: 'Payments by Stripe' },
  { icon: Clock, label: 'Cancel anytime in Settings' },
  { icon: Shield, label: 'Encrypted in transit' },
  { icon: Users, label: 'Research only, no trading' },
]

const FAQ = [
  {
    q: 'What counts as an AI request?',
    a: 'Each Copilot answer, natural-language screener search, SEC insight or AI analysis is one request. Market data, charts, research pages, the backtester and the game do not use requests.',
  },
  {
    q: 'When do the daily limits reset?',
    a: `Every day at midnight UTC. Free allows ${PLAN_LIMITS.free.aiRequestsPerMinute} requests a minute and Pro ${PLAN_LIMITS.pro.aiRequestsPerMinute}, so a burst of questions is not cut off.`,
  },
  {
    q: 'What does Pro add on top of Free?',
    a: `${PRO_AI} AI requests a day instead of ${FREE_AI}, ${PLAN_LIMITS.pro.aiImagesPerDay} AI images instead of ${PLAN_LIMITS.free.aiImagesPerDay}, more voice mentor time in CoinRealm, and email alerts for your price alerts and watchlist. Every tool on the site is in both plans.`,
  },
  {
    q: 'How does the yearly trial work?',
    a: `The yearly plan starts with a ${PRO_YEARLY_TRIAL_DAYS}-day free trial, then bills $${PRO_YEARLY_TOTAL} for the year. Cancel before the trial ends and you are not charged.`,
  },
  {
    q: 'How do I cancel?',
    a: 'In Settings, open Billing & Subscription and choose Manage Billing. The Stripe portal opens and you can cancel there. Pro stays active until the end of the period you paid for.',
  },
]

// ── checkout + subscription state (shared by both layouts) ───────────────────

function usePricingLogic() {
  const router = useRouter()
  const { isAuthenticated, user } = useAuth()
  const [billingInterval, setBillingInterval] = useState<Interval>('monthly')
  const [loadingInterval, setLoadingInterval] = useState<Interval | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [subStatus, setSubStatus] = useState<SubscriptionStatus | null>(null)

  useEffect(() => {
    if (!isAuthenticated) {
      setSubStatus(null)
      return
    }
    getSubscriptionStatus().then(setSubStatus).catch(() => setSubStatus(null))
  }, [isAuthenticated])

  function handleSubscribe(interval: Interval) {
    setError(null)
    if (!isAuthenticated || !user) {
      router.push('/auth')
      return
    }
    try {
      setLoadingInterval(interval)
      const base = interval === 'monthly' ? STRIPE_PAYMENT_LINK_MONTHLY : STRIPE_PAYMENT_LINK_YEARLY
      window.location.href = buildStripePaymentLinkUrl(base, { clientReferenceId: String(user.id), prefilledEmail: user.email })
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Unable to open checkout')
      setLoadingInterval(null)
    }
  }

  const onPro = !!(subStatus?.is_pro ?? subStatus?.has_active)
  return { billingInterval, setBillingInterval, loadingInterval, error, handleSubscribe, subStatus, onPro }
}
type Logic = ReturnType<typeof usePricingLogic>

// ── the lead element: daily AI capacity, Free vs Pro ─────────────────────────

function CapacityMeter({ compact = false }: { compact?: boolean }) {
  const ref = useRef<HTMLDivElement>(null)
  const inView = useInView(ref, { once: true, amount: 0.4 })
  const reduce = useReducedMotion()
  const go = inView || !!reduce
  const bar = (pct: number, delay: number) => ({
    initial: { width: reduce ? `${pct}%` : '0%' },
    animate: { width: go ? `${pct}%` : reduce ? `${pct}%` : '0%' },
    transition: { duration: reduce ? 0 : 1.1, ease: EASE.emphasized, delay: reduce ? 0 : delay },
  })
  return (
    <div ref={ref} className={cn('rounded-2xl border border-line-subtle bg-surface-raised', compact ? 'p-4' : 'p-6')}
      role="img" aria-label={`AI requests per day: Free ${FREE_AI}, Pro ${PRO_AI}`}>
      <div className="flex items-baseline justify-between gap-3">
        <p className={cn('font-semibold text-fg-primary', compact ? 'text-sm' : 'text-base')}>AI requests per day</p>
        <p className="text-xs text-fg-muted">Copilot, screener, SEC insights, AI analysis</p>
      </div>
      <div className={cn('mt-4 space-y-3', compact && 'mt-3')}>
        <div className="grid grid-cols-[3.5rem_1fr_3rem] items-center gap-3">
          <span className="text-sm text-fg-secondary">Free</span>
          <div className="h-3 overflow-hidden rounded-full bg-surface-hover">
            <motion.div className="h-full rounded-full bg-slate-400 dark:bg-slate-500" {...bar((FREE_AI / PRO_AI) * 100, 0.1)} />
          </div>
          <span className="text-right text-sm font-semibold tabular-nums text-fg-primary">{FREE_AI}</span>
        </div>
        <div className="grid grid-cols-[3.5rem_1fr_3rem] items-center gap-3">
          <span className="text-sm font-semibold text-sky-700 dark:text-sky-400">Pro</span>
          <div className="h-3 overflow-hidden rounded-full bg-surface-hover">
            <motion.div className="h-full rounded-full bg-gradient-to-r from-sky-500 to-indigo-500" {...bar(100, 0.25)} />
          </div>
          <span className="text-right text-sm font-semibold tabular-nums text-fg-primary">{PRO_AI}</span>
        </div>
      </div>
    </div>
  )
}

// ── billing interval toggle ──────────────────────────────────────────────────

function IntervalToggle({ value, onChange, id }: { value: Interval; onChange: (v: Interval) => void; id: string }) {
  return (
    <TabGroup id={id}>
      <div role="radiogroup" aria-label="Billing period" className="inline-flex items-center gap-1 rounded-full border border-line-subtle bg-surface-raised p-1">
        {(['monthly', 'yearly'] as const).map((iv) => (
          <button key={iv} type="button" role="radio" aria-checked={value === iv} onClick={() => onChange(iv)}
            className={cn('relative flex min-h-[2.75rem] items-center gap-2 rounded-full px-5 text-sm font-semibold transition-colors md:min-h-0 md:py-1.5',
              value === iv ? 'text-[#fff]' : 'text-fg-secondary hover:text-fg-primary')}>
            {value === iv && <TabIndicator layoutId={`${id}-ind`} className="rounded-full bg-sky-600" />}
            <span className="relative">{iv === 'monthly' ? 'Monthly' : 'Yearly'}</span>
            {iv === 'yearly' && (
              <span className={cn('relative rounded-full px-1.5 py-0.5 text-[11px] font-semibold',
                value === iv ? 'bg-white/20 text-[#fff]' : 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-400')}>
                Save {SAVE_PERCENT}%
              </span>
            )}
          </button>
        ))}
      </div>
    </TabGroup>
  )
}

// ── plan cards ───────────────────────────────────────────────────────────────

function Bullet({ children, strong }: { children: React.ReactNode; strong?: boolean }) {
  return (
    <li className="flex items-start gap-2.5 text-sm">
      <Check className={cn('mt-0.5 h-4 w-4 shrink-0', strong ? 'text-sky-600 dark:text-sky-400' : 'text-emerald-600 dark:text-emerald-400')} aria-hidden />
      <span className={strong ? 'text-fg-primary' : 'text-fg-secondary'}>{children}</span>
    </li>
  )
}

function FreeCard({ compact }: { compact?: boolean }) {
  return (
    <div className={cn('flex h-full flex-col rounded-2xl border border-line-subtle bg-surface-raised', compact ? 'p-5' : 'p-7')}>
      <p className="text-sm font-semibold text-fg-secondary">Free</p>
      <p className="mt-2 flex items-baseline gap-1.5">
        <span className="text-4xl font-bold tabular-nums text-fg-primary">$0</span>
        <span className="text-sm text-fg-muted">forever</span>
      </p>
      <p className="mt-2 text-sm text-fg-muted">Every tool on the site, with a daily AI allowance.</p>
      <ul className="mt-5 flex-1 space-y-2.5">
        {FREE_INCLUDED.map((f) => <Bullet key={f}>{f}</Bullet>)}
      </ul>
      <Link href="/auth" className="mt-6 flex min-h-[2.75rem] items-center justify-center rounded-xl border border-line-default text-sm font-semibold text-fg-primary transition-colors hover:bg-surface-hover">
        Create a free account
      </Link>
    </div>
  )
}

function ProPrice({ interval }: { interval: Interval }) {
  const monthly = interval === 'monthly' ? PRO_MONTHLY : YEARLY_PER_MONTH
  return (
    <div>
      <p className="mt-2 flex items-baseline gap-1.5">
        <NumberRoll text={`$${monthly.toFixed(2)}`} value={monthly} className="text-4xl font-bold tabular-nums text-fg-primary" srLabel={`${monthly.toFixed(2)} dollars per month`} />
        <span className="text-sm text-fg-muted">/ month</span>
      </p>
      <AnimatePresence mode="wait" initial={false}>
        <motion.p key={interval} initial={{ opacity: 0, y: -4 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: 4 }}
          transition={{ duration: durationS('fast'), ease: EASE.standard }}
          className="mt-1 text-sm text-fg-muted">
          {interval === 'monthly'
            ? 'Billed monthly'
            : <>Billed ${PRO_YEARLY_TOTAL} yearly, save ${ANNUAL_SAVINGS}. <span className="text-emerald-700 dark:text-emerald-400">{PRO_YEARLY_TRIAL_DAYS}-day free trial.</span></>}
        </motion.p>
      </AnimatePresence>
    </div>
  )
}

function ProCard({ logic, compact }: { logic: Logic; compact?: boolean }) {
  const { billingInterval, loadingInterval, handleSubscribe, onPro, subStatus } = logic
  return (
    <div className="relative h-full rounded-2xl bg-gradient-to-br from-sky-500/60 via-indigo-500/50 to-sky-400/40 p-px shadow-[0_12px_40px_-16px_rgba(2,132,199,0.45)]">
      <div className={cn('flex h-full flex-col rounded-[15px] bg-[rgb(var(--surface-chrome))]', compact ? 'p-5' : 'p-7')}>
        <div className="flex items-center justify-between gap-2">
          <p className="text-sm font-semibold text-sky-700 dark:text-sky-400">Pro</p>
          <span className="rounded-full bg-sky-500/10 px-2.5 py-1 text-xs font-semibold text-sky-700 dark:text-sky-300">10× the AI</span>
        </div>
        <ProPrice interval={billingInterval} />
        <ul className="mt-5 flex-1 space-y-2.5">
          {PRO_HIGHLIGHTS.map((f, i) => <Bullet key={f} strong={i < PRO_HIGHLIGHTS.length - 1}>{f}</Bullet>)}
        </ul>
        {onPro ? (
          <Link href="/settings" className="mt-6 flex min-h-[2.75rem] items-center justify-center gap-2 rounded-xl border border-sky-500/40 bg-sky-500/10 text-sm font-semibold text-sky-800 dark:text-sky-200">
            <Crown className="h-4 w-4" aria-hidden /> You are on {subStatus?.plan_label || 'Pro'}. Manage billing
          </Link>
        ) : (
          <button type="button" onClick={() => handleSubscribe(billingInterval)} disabled={loadingInterval !== null}
            className="group mt-6 flex min-h-[2.75rem] items-center justify-center gap-2 rounded-xl bg-sky-600 text-sm font-semibold text-[#fff] transition-colors hover:bg-sky-700 disabled:cursor-not-allowed disabled:opacity-60">
            {loadingInterval === billingInterval ? (
              <><span className="h-4 w-4 rounded-full border-2 border-white/40 border-t-white motion-safe:animate-spin" aria-hidden /> Opening Stripe…</>
            ) : billingInterval === 'monthly' ? (
              <>Upgrade for ${PRO_MONTHLY.toFixed(2)}/month <ArrowRight className="h-4 w-4 transition-transform group-hover:translate-x-0.5" aria-hidden /></>
            ) : (
              <>Start the {PRO_YEARLY_TRIAL_DAYS}-day free trial <ArrowRight className="h-4 w-4 transition-transform group-hover:translate-x-0.5" aria-hidden /></>
            )}
          </button>
        )}
        <p className="mt-3 flex items-start gap-1.5 text-xs text-fg-muted">
          <Tag className="mt-0.5 h-3 w-3 shrink-0" aria-hidden />
          <span>Code <span className="font-mono font-semibold text-fg-secondary">{STRIPE_PROMO_CUSTOMER_CODE}</span> takes {WELCOME_PROMO_AMOUNT_LABEL} off at checkout.</span>
        </p>
        <p className="mt-1.5 flex items-center gap-1.5 text-xs text-fg-muted">
          <CreditCard className="h-3 w-3" aria-hidden /> Secure checkout by Stripe. Cancel anytime.
        </p>
      </div>
    </div>
  )
}

// ── comparison ───────────────────────────────────────────────────────────────

function Cell({ v, pro, edge }: { v: string | boolean; pro?: boolean; edge?: boolean }) {
  if (v === true) return <Check className={cn('h-4 w-4', pro && edge ? 'text-sky-600 dark:text-sky-400' : 'text-emerald-600 dark:text-emerald-400')} aria-label="Included" />
  if (v === false) return <Minus className="h-4 w-4 text-fg-muted" aria-label="Not included" />
  return <span className={cn('tabular-nums', pro && edge ? 'font-semibold text-fg-primary' : 'text-fg-secondary')}>{v}</span>
}

function Comparison({ compact }: { compact?: boolean }) {
  const reduce = useReducedMotion()
  return (
    <section aria-labelledby="compare-title" className="mt-14">
      <h2 id="compare-title" className={cn('font-bold text-fg-primary', compact ? 'text-lg' : 'text-2xl')}>Compare plans</h2>
      <p className="mt-1 text-sm text-fg-muted">Highlighted rows are where Pro differs.</p>
      <div className="mt-5 overflow-hidden rounded-2xl border border-line-subtle bg-surface-raised">
        <div className={cn('grid border-b border-line-subtle text-xs font-semibold text-fg-muted', compact ? 'grid-cols-[1fr_5.5rem_5.5rem] px-3 py-2.5' : 'grid-cols-[1fr_12rem_12rem] px-5 py-3')}>
          <span>Feature</span><span>Free</span><span className="text-sky-700 dark:text-sky-400">Pro</span>
        </div>
        {PLAN_GROUPS.map((g) => (
          <div key={g.title}>
            <div className={cn('bg-surface-hover/60 text-xs font-semibold text-fg-secondary', compact ? 'px-3 py-2' : 'px-5 py-2')}>{g.title}</div>
            {g.rows.map((r: PlanRow, i) => (
              <motion.div key={r.feature}
                // Transform-only: rows are never invisible if the in-view trigger
                // does not fire (jump scrolls, full-page captures, old browsers).
                initial={reduce ? false : { y: 8 }} whileInView={{ y: 0 }} viewport={{ once: true, amount: 0 }}
                transition={{ duration: durationS('base'), ease: EASE.standard, delay: reduce ? 0 : Math.min(i, 6) * 0.04 }}
                className={cn('grid items-center border-t border-line-subtle text-sm',
                  compact ? 'grid-cols-[1fr_5.5rem_5.5rem] gap-2 px-3 py-2.5' : 'grid-cols-[1fr_12rem_12rem] px-5 py-3',
                  r.proEdge && 'bg-sky-500/[0.05]')}>
                <div className="min-w-0 pr-2">
                  <p className="text-fg-primary">{r.feature}</p>
                  {r.detail && <p className="mt-0.5 text-xs text-fg-muted">{r.detail}</p>}
                </div>
                <div className={compact ? 'text-xs' : ''}><Cell v={r.free} /></div>
                <div className={compact ? 'text-xs' : ''}><Cell v={r.pro} pro edge={r.proEdge} /></div>
              </motion.div>
            ))}
          </div>
        ))}
      </div>
    </section>
  )
}

function Faq({ compact }: { compact?: boolean }) {
  const [open, setOpen] = useState<number | null>(0)
  return (
    <section aria-labelledby="faq-title" className="mt-14">
      <h2 id="faq-title" className={cn('font-bold text-fg-primary', compact ? 'text-lg' : 'text-2xl')}>Questions</h2>
      <div className="mt-4 divide-y divide-line-subtle rounded-2xl border border-line-subtle bg-surface-raised">
        {FAQ.map((f, i) => (
          <div key={f.q}>
            <button type="button" aria-expanded={open === i} aria-controls={`faq-${i}`} onClick={() => setOpen(open === i ? null : i)}
              className="flex w-full min-h-[2.75rem] items-center justify-between gap-3 px-4 py-3 text-left text-sm font-semibold text-fg-primary hover:bg-surface-hover">
              {f.q}
              <ChevronDown className={cn('h-4 w-4 shrink-0 text-fg-muted transition-transform', open === i && 'rotate-180')} aria-hidden />
            </button>
            <AnimatePresence initial={false}>
              {open === i && (
                <motion.div id={`faq-${i}`} initial={{ height: 0, opacity: 0 }} animate={{ height: 'auto', opacity: 1 }} exit={{ height: 0, opacity: 0 }}
                  transition={{ duration: durationS('base'), ease: EASE.standard }} className="overflow-hidden">
                  <p className="px-4 pb-4 text-sm leading-relaxed text-fg-secondary">{f.a}</p>
                </motion.div>
              )}
            </AnimatePresence>
          </div>
        ))}
      </div>
    </section>
  )
}

function ErrorNote({ error }: { error: string | null }) {
  if (!error) return null
  return (
    <div role="alert" className="mx-auto mb-6 flex max-w-md items-center gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-sm text-amber-800 dark:text-amber-200">
      <AlertCircle className="h-4 w-4 shrink-0" aria-hidden /> {error}
    </div>
  )
}

const HEADLINE = 'Every tool is free. Pro gives you 10× the AI.'
const SUBHEAD = `Research, backtests, SEC filings and the CoinRealm game are in both plans. Pro raises your AI allowance from ${FREE_AI} to ${PRO_AI} requests a day and adds email alerts.`

function DesktopPricingPage({ logic }: { logic: Logic }) {
  const reduce = useReducedMotion()
  return (
    <AppLayout>
      <div className="mx-auto max-w-5xl px-6 py-12">
        <motion.header initial={reduce ? false : { opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }}
          transition={{ duration: durationS('slow'), ease: EASE.emphasized }} className="mx-auto max-w-2xl text-center">
          <h1 className="text-4xl font-bold tracking-tight text-fg-primary md:text-5xl">{HEADLINE}</h1>
          <p className="mt-4 text-base leading-relaxed text-fg-secondary">{SUBHEAD}</p>
        </motion.header>

        <div className="mx-auto mt-8 max-w-2xl"><CapacityMeter /></div>

        <div className="mt-8 flex justify-center"><IntervalToggle id="pricing-desktop" value={logic.billingInterval} onChange={logic.setBillingInterval} /></div>
        <div className="mt-6"><ErrorNote error={logic.error} /></div>

        <div className="grid items-stretch gap-6 md:grid-cols-2">
          <FreeCard />
          <ProCard logic={logic} />
        </div>

        <ul className="mt-8 flex flex-wrap justify-center gap-x-6 gap-y-2">
          {TRUST.map((t) => (
            <li key={t.label} className="flex items-center gap-2 text-sm text-fg-muted"><t.icon className="h-4 w-4" aria-hidden /> {t.label}</li>
          ))}
        </ul>

        <Comparison />
        <Faq />

        <p className="mt-12 text-center text-sm text-fg-muted">
          Questions about billing? <a href="mailto:quanttrade.us@icloud.com" className="font-medium text-sky-700 hover:underline dark:text-sky-400">quanttrade.us@icloud.com</a>
          <span className="mx-2">·</span><Link href="/terms" className="hover:text-fg-primary">Terms</Link>
        </p>
      </div>
    </AppLayout>
  )
}

function MobilePricingView({ logic }: { logic: Logic }) {
  return (
    <div className="space-y-5 pb-4 pt-3">
      <header className="px-1">
        <PageHeading mobile className="text-[22px] font-bold leading-tight text-fg-primary">{HEADLINE}</PageHeading>
        <p className="mt-2 text-sm leading-relaxed text-fg-secondary">{SUBHEAD}</p>
      </header>
      <CapacityMeter compact />
      <div className="flex justify-center"><IntervalToggle id="pricing-mobile" value={logic.billingInterval} onChange={logic.setBillingInterval} /></div>
      <ErrorNote error={logic.error} />
      <ProCard logic={logic} compact />
      <FreeCard compact />
      <ul className="grid grid-cols-2 gap-2 px-1">
        {TRUST.map((t) => (
          <li key={t.label} className="flex items-center gap-1.5 text-xs text-fg-muted"><t.icon className="h-3.5 w-3.5 shrink-0" aria-hidden /> {t.label}</li>
        ))}
      </ul>
      <Comparison compact />
      <Faq compact />
    </div>
  )
}

export default function PricingClient() {
  const logic = usePricingLogic()
  return (
    <>
      <div className="hidden md:block"><DesktopPricingPage logic={logic} /></div>
      <div className="md:hidden">
        <MobileLayout><MobilePricingView logic={logic} /></MobileLayout>
      </div>
    </>
  )
}
