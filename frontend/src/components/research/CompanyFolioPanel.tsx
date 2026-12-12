'use client'

import { exchangeLabel } from '@/lib/researchTechnicals'
import { motion } from 'framer-motion'
import {
  BarChart3,
  Briefcase,
  Building2,
  DollarSign,
  ExternalLink,
  Globe,
  MapPin,
  Phone,
  Target,
  Users,
  Scale,
  TrendingUp,
  Wallet,
} from 'lucide-react'
import { MetricGroupCard, type MetricRow } from './MetricGroupCard'
import { useId, useState } from 'react'
import type { CompanyOfficer, TickerInfo } from '@/app/api/quotes/ticker/route'
import { sanitizeTickerInfo } from '@/lib/fundamentalSanity'
import { PriceContextCards } from './PriceContextCards'
import { formatNumber } from '@/lib/format'
import { cn } from '@/lib/utils'
import { TONE_TEXT, type Tone } from '@/lib/toneClasses'
import TickerLogo from '@/components/TickerLogo'

/** Display string is treated as “no data” (hide row/cell). */
function isMissingStatDisplay(value: string): boolean {
  const t = value.trim()
  return t === '' || t === '—' || t === '–' || t === 'N/A'
}

/** Margin as percent points (e.g. 67.9 = 67.9%). Omit near-zero junk from feeds. */
function isMeaningfulMarginPct(value: number): boolean {
  return typeof value === 'number' && Number.isFinite(value) && Math.abs(value) >= 0.01
}

function pickCeo(officers: CompanyOfficer[]): CompanyOfficer | null {
  if (!officers.length) return null
  const hit = officers.find((o) => {
    const t = (o.title || '').toLowerCase()
    return (
      /\bceo\b/.test(t) ||
      /chief executive/.test(t) ||
      /president.*chief executive/.test(t) ||
      t === 'chief executive officer'
    )
  })
  return hit ?? officers[0]
}

/* ────────────── Returns & efficiency — rich data-viz card ────────────── */

interface ReturnMetric {
  label: string
  rawValue: number
  displayValue: string
  maxScale: number
  colors: readonly [string, string]
  thresholds: Readonly<{ good: number; great: number }>
  suffix: string
  invertThreshold?: boolean
  tone: Tone
}

function qualityTag(
  value: number,
  thresholds: Readonly<{ good: number; great: number }>,
  invert?: boolean,
): { text: string; bg: string; fg: string } {
  if (!value || !isFinite(value)) return { text: '—', bg: 'bg-surface-raised', fg: 'text-fg-muted' }
  const v = Math.abs(value)
  if (invert) {
    if (v <= thresholds.great) return { text: 'Excellent', bg: 'bg-emerald-500/15', fg: TONE_TEXT.positive }
    if (v <= thresholds.good) return { text: 'Good', bg: 'bg-cyan-500/15', fg: TONE_TEXT.info }
    return { text: 'High', bg: 'bg-amber-500/15', fg: TONE_TEXT.caution }
  }
  if (v >= thresholds.great) return { text: 'Strong', bg: 'bg-emerald-500/15', fg: TONE_TEXT.positive }
  if (v >= thresholds.good) return { text: 'Good', bg: 'bg-cyan-500/15', fg: TONE_TEXT.info }
  return { text: 'Low', bg: 'bg-amber-500/15', fg: TONE_TEXT.caution }
}

function ReturnsCard({ metrics }: { metrics: ReturnMetric[] }) {
  const uid = useId().replace(/:/g, '')

  return (
    <div className="rounded-lg border border-line-subtle bg-surface-raised p-4 overflow-hidden">
      <h5 className="mb-4 flex items-center gap-2 text-xs font-bold text-fg-primary">
        <Target className="h-3.5 w-3.5 text-emerald-700 dark:text-emerald-400" /> Returns &amp; efficiency
      </h5>
      <div className="space-y-3.5">
        {metrics.map((m, i) => {
          const pct = m.rawValue && isFinite(m.rawValue)
            ? Math.min(Math.abs(m.rawValue) / m.maxScale, 1) * 100
            : 0
          const tag = qualityTag(m.rawValue, m.thresholds, m.invertThreshold)
          const gradId = `ret-grad-${uid}-${i}`
          return (
            <div key={m.label}>
              <div className="mb-1.5 flex items-center justify-between gap-2">
                <span className="text-[11px] text-fg-muted">{m.label}</span>
                <div className="flex items-center gap-2">
                  <span className={cn('rounded-full px-2 py-0.5 text-[9px] font-bold', tag.bg, tag.fg)}>
                    {tag.text}
                  </span>
                  {/* Theme-safe tone (the bar keeps the bright gradient; the 400-shade
                      text was 1.7-2.7:1 on white). */}
                  <span className={cn('font-mono text-xs font-extrabold tabular-nums', TONE_TEXT[m.tone])}>
                    {m.displayValue}
                  </span>
                </div>
              </div>
              <div className="relative h-2.5 overflow-hidden rounded-full bg-surface-raised">
                <svg className="absolute inset-0 h-full w-full" preserveAspectRatio="none">
                  <defs>
                    <linearGradient id={gradId} x1="0%" y1="0%" x2="100%" y2="0%">
                      <stop offset="0%" stopColor={m.colors[0]} stopOpacity="0.6" />
                      <stop offset="100%" stopColor={m.colors[1]} stopOpacity="1" />
                    </linearGradient>
                  </defs>
                  <rect
                    x="0"
                    y="0"
                    width={`${pct}%`}
                    height="100%"
                    rx="5"
                    fill={`url(#${gradId})`}
                    className="transition-all duration-700 ease-out"
                  />
                </svg>
                {pct > 6 && (
                  <div
                    className="absolute top-0 h-full rounded-full opacity-40 blur-sm"
                    style={{
                      width: `${pct}%`,
                      background: `linear-gradient(90deg, ${m.colors[0]}60, ${m.colors[1]}80)`,
                    }}
                  />
                )}
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}

export interface CompanyFolioPanelProps {
  symbol: string
  info: TickerInfo | undefined
  isLoading: boolean
  /** Narrow column (Research right rail): one/two-column layouts regardless
   *  of viewport width, since the lg:/sm: breakpoints track the window. */
  compact?: boolean
}

export function CompanyFolioPanel({ symbol, info: rawInfo, isLoading, compact = false }: CompanyFolioPanelProps) {
  // Implausible values (unadjusted splits: PARA's $39,200 52W high, $25,891
  // EPS) are hidden and explained in a note instead of shown as facts.
  const sane = rawInfo ? sanitizeTickerInfo(rawInfo) : null
  const info = sane ? sane.info : rawInfo
  const hiddenFields = sane?.hidden ?? []
  const [bioExpanded, setBioExpanded] = useState(false)

  if (isLoading && !info) {
    return (
      <div className="col-span-12">
        <div className="relative overflow-hidden rounded-xl border border-blue-500/15 bg-surface-raised">
          <div className="absolute -inset-[30%] animate-research-flow will-change-transform bg-gradient-to-r from-blue-600/10 via-indigo-500/5 to-cyan-600/10 opacity-50" />
          <div className="relative space-y-4 p-5">
            <div className="flex gap-3">
              <div className="h-10 w-10 animate-pulse rounded-lg bg-surface-active" />
              <div className="flex-1 space-y-2">
                <div className="h-4 w-48 animate-pulse rounded bg-surface-active" />
                <div className="h-3 w-full max-w-md animate-pulse rounded bg-surface-hover" />
              </div>
            </div>
            <div className={compact ? 'grid grid-cols-2 gap-2' : 'grid grid-cols-2 gap-2 sm:grid-cols-4'}>
              {Array.from({ length: 8 }).map((_, i) => (
                <div key={i} className="h-14 animate-pulse rounded-lg bg-surface-hover" />
              ))}
            </div>
          </div>
        </div>
      </div>
    )
  }

  if (!info || !info.name) {
    return (
      <div className="col-span-12">
        <div className="rounded-xl border border-line-subtle bg-surface-raised p-6 text-center">
          <Briefcase className="mx-auto mb-2 h-8 w-8 text-fg-muted" />
          <p className="text-sm text-fg-muted">
            Company Folio will appear when profile data loads for{' '}
            <span className="font-mono text-fg-secondary">{symbol}</span>.
          </p>
          <p className="mt-2 text-xs text-fg-muted">
            Data is fetched on demand (Yahoo Finance) for symbols in your universe — no separate static file per ticker.
          </p>
        </div>
      </div>
    )
  }

  const fmtBig = (n: number) => {
    if (!n || !isFinite(n)) return '—'
    if (n >= 1e12) return `$${(n / 1e12).toFixed(2)}T`
    if (n >= 1e9) return `$${(n / 1e9).toFixed(2)}B`
    if (n >= 1e6) return `$${(n / 1e6).toFixed(2)}M`
    return `$${formatNumber(n, 0)}`
  }
  const fmtPct = (n: number) => (n && isFinite(n) ? `${n.toFixed(2)}%` : '—')
  const fmtNum = (n: number, d = 2) => (n && isFinite(n) ? formatNumber(n, d) : '—')

  const recColor = (r: string) =>
    r === 'buy' || r === 'strongBuy'
      ? 'border-emerald-500/20 bg-emerald-500/10 text-emerald-700 dark:text-emerald-400'
      : r === 'sell' || r === 'strongSell'
        ? 'border-red-500/20 bg-red-500/10 text-red-600 dark:text-red-400'
        : 'border-amber-500/20 bg-amber-500/10 text-amber-700 dark:text-amber-400'

  const marginBar = (label: string, value: number) => {
    const color =
      value > 20 ? 'bg-emerald-500' : value > 10 ? 'bg-cyan-500' : value > 0 ? 'bg-amber-500' : 'bg-red-500'
    return (
      <div>
        <div className="mb-0.5 flex justify-between">
          <span className="text-[10px] text-fg-muted">{label}</span>
          <span
            className={cn(
              'font-mono text-[10px] font-bold',
              value > 0 ? 'text-emerald-700 dark:text-emerald-400' : value < 0 ? 'text-red-600 dark:text-red-400' : 'text-fg-muted',
            )}
          >
            {value.toFixed(1)}%
          </span>
        </div>
        <div className="h-1.5 overflow-hidden rounded-full bg-surface-raised">
          <div
            className={cn('h-full rounded-full', color)}
            style={{ width: `${Math.min(Math.abs(value), 100)}%` }}
          />
        </div>
      </div>
    )
  }

  const ceo = pickCeo(info.officers ?? [])
  const addressLine = [info.address, info.city, info.state, info.zip].filter(Boolean).join(', ')

  const balanceSheetRows = [
    { label: 'Total Cash', value: fmtBig(info.total_cash), hint: 'Cash and short-term investments the company holds.' },
    { label: 'Total Debt', value: fmtBig(info.total_debt), hint: 'Everything the company has borrowed and must repay.' },
    {
      label: 'Shares Out',
      value: info.shares_outstanding ? `${(info.shares_outstanding / 1e9).toFixed(2)}B` : '—',
      hint: 'Number of shares that exist. Fewer shares (buybacks) means each owns more of the company.',
    },
    { label: 'Insider %', value: fmtPct(info.held_percent_insiders), hint: 'Share of the company owned by executives and directors.' },
    { label: 'Institutional %', value: fmtPct(info.held_percent_institutions), hint: 'Share owned by funds, pensions and other large investors.' },
    { label: 'Short % Float', value: fmtPct(info.short_percent_of_float), hint: 'Share of tradable stock sold short, i.e. bets the price will fall.' },
  ].filter((m) => !isMissingStatDisplay(m.value)) as MetricRow[]
  const showBalanceSheetCard = balanceSheetRows.length > 0

  const keep = (rows: MetricRow[]) => rows.filter((m) => !isMissingStatDisplay(m.value))
  const growthTone = (v: number | null | undefined) => (typeof v === 'number' && isFinite(v) && v !== 0 ? (v > 0 ? 'up' : 'down') : null)
  const metricGroups = [
    {
      key: 'size', title: 'Size & growth', icon: <TrendingUp className="h-3.5 w-3.5" aria-hidden />,
      rows: keep([
        { label: 'Market Cap', value: fmtBig(info.market_cap), hint: 'What the whole company is worth on the stock market: share price × shares.' },
        { label: 'Enterprise Value', value: fmtBig(info.enterprise_value), hint: 'Market cap plus debt minus cash: roughly the price to buy the whole business.' },
        { label: 'Revenue', value: fmtBig(info.revenue), hint: 'Total sales over the last 12 months.' },
        { label: 'Revenue Growth', value: fmtPct(info.revenue_growth), tone: growthTone(info.revenue_growth), hint: 'How much sales grew versus a year earlier.' },
      ]),
    },
    {
      key: 'earnings', title: 'Earnings & cash flow', icon: <Wallet className="h-3.5 w-3.5" aria-hidden />,
      rows: keep([
        { label: 'Net Income', value: fmtBig(info.net_income), tone: growthTone(info.net_income) === 'down' ? 'down' : null, hint: 'Profit left after every cost, interest and tax (last 12 months).' },
        { label: 'EBITDA', value: fmtBig(info.ebitda), hint: 'Profit before interest, taxes and accounting charges for wear on assets. A rough view of operating earnings.' },
        { label: 'Free Cash Flow', value: fmtBig(info.free_cash_flow), tone: growthTone(info.free_cash_flow) === 'down' ? 'down' : null, hint: 'Cash left after running and investing in the business. It pays dividends, buybacks and debt.' },
        { label: 'Operating Cash Flow', value: fmtBig(info.operating_cashflow), hint: 'Cash the day-to-day business brought in.' },
      ]),
    },
    {
      key: 'valuation', title: 'Valuation & leverage', icon: <Scale className="h-3.5 w-3.5" aria-hidden />,
      rows: keep([
        { label: 'P/E Ratio', value: fmtNum(info.pe_ratio), hint: 'Price ÷ last year\'s earnings per share. Dollars paid for $1 of profit.' },
        { label: 'Forward P/E', value: fmtNum(info.forward_pe), hint: 'Price ÷ expected earnings for next year.' },
        { label: 'PEG Ratio', value: fmtNum(info.peg_ratio), hint: 'P/E divided by expected growth. Around 1 is often seen as fair for the growth.' },
        { label: 'EPS', value: info.eps ? `$${fmtNum(info.eps)}` : '—', hint: 'Profit per share over the last 12 months.' },
        { label: 'P/B', value: fmtNum(info.price_to_book), hint: 'Price ÷ book value (assets minus debts) per share.' },
        { label: 'EV/EBITDA', value: fmtNum(info.enterprise_to_ebitda), hint: 'Enterprise value ÷ EBITDA. Compares value across companies with different debt.' },
        { label: 'EV/Revenue', value: fmtNum(info.enterprise_to_revenue), hint: 'Enterprise value ÷ yearly sales.' },
        { label: 'Debt/Equity', value: fmtNum(info.debt_to_equity), hint: 'Debt compared with shareholders\' equity. Higher means more borrowed money.' },
      ]),
    },
  ].filter((g) => g.rows.length > 0)

  const marginEntries = (
    [
      ['Gross Margin', info.gross_margins] as const,
      ['Operating Margin', info.operating_margins] as const,
      ['EBITDA Margin', info.ebitda_margins] as const,
      ['Profit Margin', info.profit_margins] as const,
    ] as const
  ).filter(([, v]) => isMeaningfulMarginPct(v))

  const returnsMetrics = [
    {
      label: 'Return on Equity',
      rawValue: info.return_on_equity,
      displayValue: fmtPct(info.return_on_equity),
      maxScale: 60,
      colors: ['#F59E0B', '#FBBF24'] as const,
      tone: 'caution' as const,
      thresholds: { good: 15, great: 25 } as const,
      suffix: '%',
    },
    {
      label: 'Return on Assets',
      rawValue: info.return_on_assets,
      displayValue: fmtPct(info.return_on_assets),
      maxScale: 30,
      colors: ['#10B981', '#34D399'] as const,
      tone: 'positive' as const,
      thresholds: { good: 5, great: 10 } as const,
      suffix: '%',
    },
    {
      label: 'Revenue Growth',
      rawValue: info.revenue_growth,
      displayValue: fmtPct(info.revenue_growth),
      maxScale: 50,
      colors: ['#06B6D4', '#22D3EE'] as const,
      tone: 'info' as const,
      thresholds: { good: 10, great: 20 } as const,
      suffix: '%',
    },
    {
      label: 'Beta',
      rawValue: info.beta,
      displayValue: fmtNum(info.beta),
      maxScale: 3,
      colors: ['#8B5CF6', '#A78BFA'] as const,
      tone: 'accent' as const,
      thresholds: { good: 1.2, great: 0.8 } as const,
      suffix: '',
      invertThreshold: true,
    },
  ].filter((m) => !isMissingStatDisplay(m.displayValue))

  const returnsRows = returnsMetrics.map((m) => ({
    label: m.label,
    value: m.displayValue,
  }))

  const hasAnalystPriceTargets =
    !!(info.target_high && isFinite(info.target_high)) ||
    !!(info.target_low && isFinite(info.target_low)) ||
    !!(info.target_price && isFinite(info.target_price))

  // Price context (52W range, analyst targets) is drawn by PriceContextCards;
  // these are the remaining plain values, shown as tiles when present.
  const contextTiles = [
    { label: 'Avg volume', value: info.avg_volume ? `${(info.avg_volume / 1e6).toFixed(1)}M` : '—',
      hint: 'Shares traded on an average day. Higher means easier to buy or sell without moving the price.' },
    { label: 'Dividend yield', value: fmtPct(info.dividend_yield),
      hint: 'Yearly dividends as a % of the share price.' },
    { label: 'Dividend rate', value: info.dividend_rate ? `$${fmtNum(info.dividend_rate)}` : '—',
      hint: 'Dividends paid per share over a year.' },
  ].filter((m) => !isMissingStatDisplay(m.value))

  const bottomCardsCount =
    (marginEntries.length > 0 ? 1 : 0) + (returnsRows.length > 0 ? 1 : 0) + (showBalanceSheetCard ? 1 : 0)

  return (
    <div className="col-span-12">
      <motion.section
        className="relative overflow-hidden rounded-xl border border-blue-500/20 shadow-[0_0_0_1px_rgba(0,122,255,0.06),0_24px_48px_-24px_rgba(0,0,0,0.6)]"
        initial={{ opacity: 0, y: 12 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.4, ease: [0.22, 1, 0.36, 1] }}
      >
        <div className="pointer-events-none absolute inset-0 opacity-[0.45]" aria-hidden>
          <div
            className={cn(
              'absolute -inset-[30%] animate-research-flow will-change-transform',
              'bg-gradient-to-br from-blue-600/15 via-violet-600/10 to-cyan-600/12',
            )}
          />
          <div className="absolute inset-0 bg-gradient-to-b from-transparent via-surface-base/90 to-surface-base" />
        </div>

        <div className="relative">
          {/* Title rail */}
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-blue-500/15 bg-surface-raised px-4 py-3 sm:px-5">
            <div className="flex items-center gap-2.5">
              <TickerLogo
                symbol={symbol}
                companyName={info?.name}
                size={36}
                className="rounded-lg border border-blue-500/20"
              />
              <div>
                <h3 className="font-display text-sm font-bold tracking-tight text-fg-primary sm:text-base">
                  {info?.name || 'Company Folio'}
                </h3>
                <p className="text-[10px] text-fg-muted">
                  Profile, leadership, cash flow &amp; ownership — wired to live quote summary
                </p>
              </div>
            </div>
            <span className="font-mono text-[10px] text-fg-muted">{symbol}</span>
          </div>

          <motion.div
            className="border-b border-line-subtle px-4 py-4 sm:px-5"
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.35, ease: [0.22, 1, 0.36, 1] }}
          >
            <div className={compact ? 'flex flex-col gap-4' : 'flex flex-col gap-4 lg:flex-row lg:items-start lg:justify-between'}>
              <div className="min-w-0 flex-1">
                <div className="mb-2 flex flex-wrap items-center gap-2">
                  <Building2 className="h-5 w-5 shrink-0 text-[#007AFF]" />
                  <h4 className="text-lg font-bold text-fg-primary">{info.name}</h4>
                  {info.recommendation && (
                    <span
                      className={cn(
                        'rounded-md border px-2 py-0.5 text-[10px] font-bold',
                        recColor(info.recommendation),
                      )}
                    >
                      {info.recommendation.replace('strong', 'Strong ').toUpperCase()}
                      {info.analyst_count ? ` (${info.analyst_count})` : ''}
                    </span>
                  )}
                </div>

                <div className="mb-3 flex flex-wrap gap-2">
                  {info.sector && (
                    <span className="rounded-md border border-violet-500/25 bg-violet-500/10 px-2 py-0.5 text-[10px] font-bold text-violet-700 dark:text-violet-300">
                      {info.sector}
                    </span>
                  )}
                  {info.industry && (
                    <span className="rounded-md bg-surface-raised px-2 py-0.5 text-[10px] text-fg-muted">
                      {info.industry}
                    </span>
                  )}
                  {info.country && (
                    <span className="flex items-center gap-1 text-[10px] text-fg-muted">
                      <Globe className="h-3 w-3" />
                      {info.country}
                    </span>
                  )}
                  {info.founded && (
                    <span className="text-[10px] text-fg-muted">Est. {info.founded}</span>
                  )}
                  {info.employees > 0 && (
                    <span className="flex items-center gap-1 text-[10px] text-fg-muted">
                      <Users className="h-3 w-3" />
                      {info.employees.toLocaleString()} employees
                    </span>
                  )}
                  {info.exchange_display && (
                    <span className="rounded-md bg-surface-raised px-2 py-0.5 font-mono text-[10px] text-fg-muted">
                      {exchangeLabel(info.exchange_display)} · {info.currency}
                    </span>
                  )}
                </div>

                {info.description && (
                  <div>
                    <p
                      className={cn(
                        'text-[12px] leading-relaxed text-fg-muted',
                        bioExpanded ? '' : 'line-clamp-4',
                      )}
                    >
                      {info.description}
                    </p>
                    {info.description.length > 240 && (
                      <button
                        type="button"
                        onClick={() => setBioExpanded((e) => !e)}
                        className="mt-1 text-[10px] text-[#007AFF] transition-colors hover:text-blue-300"
                      >
                        {bioExpanded ? 'Show less' : 'Read more'}
                      </button>
                    )}
                  </div>
                )}
              </div>

              <div className="flex w-full shrink-0 flex-col gap-3 sm:w-auto sm:min-w-[220px]">
                {ceo && (
                  <div className="rounded-xl border border-blue-500/20 bg-gradient-to-br from-blue-500/10 to-slate-900/40 p-3">
                    <div className="mb-2 text-[9px] font-bold uppercase tracking-wider text-blue-400/80">
                      Leadership
                    </div>
                    <div className="flex items-center gap-3">
                      <div className="flex h-12 w-12 items-center justify-center rounded-full border border-line-default bg-gradient-to-br from-blue-500/25 to-violet-500/20 text-sm font-bold text-fg-secondary">
                        {ceo.name
                          ?.split(' ')
                          .map((w) => w[0])
                          .join('')
                          .slice(0, 2) ?? '?'}
                      </div>
                      <div className="min-w-0">
                        <div className="truncate text-sm font-bold text-fg-primary">{ceo.name}</div>
                        <div className="truncate text-[11px] text-fg-muted">{ceo.title}</div>
                      </div>
                    </div>
                  </div>
                )}
                {(addressLine || info.phone) && (
                  <div className="space-y-2 rounded-xl border border-line-subtle bg-surface-raised p-3 text-[11px] text-fg-muted">
                    {addressLine && (
                      <div className="flex gap-2">
                        <MapPin className="mt-0.5 h-3.5 w-3.5 shrink-0 text-fg-muted" />
                        <span>{addressLine}</span>
                      </div>
                    )}
                    {info.phone && (
                      <div className="flex items-center gap-2">
                        <Phone className="h-3.5 w-3.5 shrink-0 text-fg-muted" />
                        <span className="font-mono">{info.phone}</span>
                      </div>
                    )}
                  </div>
                )}
                {info.website && (
                  <a
                    href={info.website}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="flex items-center justify-center gap-2 rounded-lg border border-line-default px-3 py-2 text-center text-[11px] text-fg-muted transition-colors hover:border-[rgba(0,122,255,0.4)] hover:text-white"
                  >
                    <ExternalLink className="h-3 w-3" /> Corporate site
                  </a>
                )}
              </div>
            </div>
          </motion.div>

          {info.officers && info.officers.length > 1 && (
            <div className="border-b border-line-subtle px-4 py-3 sm:px-5">
              <div className="mb-2 text-[10px] font-bold uppercase tracking-wider text-fg-muted">
                Executive team
              </div>
              <div className={compact ? 'grid grid-cols-1 gap-2' : 'grid grid-cols-2 gap-2 sm:grid-cols-4'}>
                {info.officers.slice(0, 4).map((o, i) => (
                  <div
                    key={`${o.name}-${i}`}
                    className="flex items-center gap-2 rounded-lg bg-surface-hover px-2.5 py-2"
                  >
                    <div className="flex h-7 w-7 items-center justify-center rounded-full border border-line-subtle bg-gradient-to-br from-blue-500/20 to-violet-500/20 text-[10px] font-bold text-fg-secondary">
                      {o.name?.split(' ').map((w) => w[0]).join('').slice(0, 2)}
                    </div>
                    <div className="min-w-0">
                      <div className="truncate text-[11px] font-bold text-fg-primary">{o.name}</div>
                      <div className="truncate text-[9px] text-fg-muted">{o.title}</div>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Key figures, grouped (glass cards) */}
          {metricGroups.length > 0 && (
            <div className={cn('grid gap-3 border-t border-line-subtle p-3', !compact && 'lg:grid-cols-3 lg:p-4')} data-testid="folio-metric-groups">
              {metricGroups.map((grp) => (
                <MetricGroupCard key={grp.key} icon={grp.icon} title={grp.title} rows={grp.rows} testId={`folio-${grp.key}`} />
              ))}
            </div>
          )}

          {bottomCardsCount > 0 && (
            <div
              className={cn(
                compact ? 'grid grid-cols-1 gap-3 p-3' : 'grid grid-cols-1 gap-4 p-4 lg:p-5',
                !compact && bottomCardsCount === 1 && 'lg:grid-cols-1',
                !compact && bottomCardsCount === 2 && 'lg:grid-cols-2',
                !compact && bottomCardsCount >= 3 && 'lg:grid-cols-3',
              )}
            >
              {marginEntries.length > 0 && (
                <div className="rounded-lg border border-line-subtle bg-surface-raised p-4">
                  <h5 className="mb-3 flex items-center gap-2 text-xs font-bold text-fg-primary">
                    <BarChart3 className="h-3.5 w-3.5 text-cyan-700 dark:text-cyan-400" /> Profitability margins
                  </h5>
                  <div className="space-y-2.5">
                    {marginEntries.map(([label, v]) => (
                      <div key={label}>{marginBar(label, v)}</div>
                    ))}
                  </div>
                </div>
              )}
              {returnsMetrics.length > 0 && (
                <ReturnsCard metrics={returnsMetrics} />
              )}
              {showBalanceSheetCard && (
                <MetricGroupCard
                  icon={<DollarSign className="h-3.5 w-3.5" aria-hidden />}
                  title="Balance sheet & ownership"
                  rows={balanceSheetRows}
                  testId="folio-balance"
                />
              )}
            </div>
          )}

          <div className="border-t border-line-subtle">
            <PriceContextCards
              price={info.price}
              week52Low={info.week_52_low}
              week52High={info.week_52_high}
              targetLow={hasAnalystPriceTargets ? info.target_low : null}
              targetHigh={hasAnalystPriceTargets ? info.target_high : null}
              targetAvg={hasAnalystPriceTargets ? info.target_price : null}
              recommendation={info.recommendation}
              tiles={contextTiles}
            />
          </div>
          {hiddenFields.length > 0 && (
            <p
              data-testid="folio-hidden-fields"
              title={hiddenFields.map((h) => `${h.label}: ${h.reason}`).join('\n')}
              className="cursor-help border-t border-line-subtle px-4 py-2 text-[11px] text-fg-muted"
            >
              Hidden as implausible: {hiddenFields.map((h) => h.label).join(', ')} (hover for why)
            </p>
          )}
        </div>
      </motion.section>
    </div>
  )
}
