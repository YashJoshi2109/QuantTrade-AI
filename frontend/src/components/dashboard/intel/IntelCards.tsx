'use client'

/**
 * The six dashboard intelligence cards. Each leads with a one-line answer,
 * then detail on demand. Colour carries meaning only (gain/loss, risk); the
 * baseline is neutral so a real warning stands out.
 */
import { useMemo, useState } from 'react'
import { motion, useReducedMotion } from 'framer-motion'
import {
  Activity, ArrowDownRight, ArrowUpRight, ChevronDown, ExternalLink, Gauge, Landmark, Minus, Scale, ShieldCheck, Sparkles,
  Wifi, WifiOff,
} from 'lucide-react'
import IntelCard, { TONE_FG, TONE_SOFT, feedOf } from './IntelCard'
import { PriceFlash } from '@/components/motion/PriceFlash'
import { TabGroup, TabIndicator } from '@/components/motion/TabIndicator'
import {
  ECONOMY_TABS, INTEL_POLL_MS, fearGreedBand, groupCommodities, parsePct, policyLabel, radarTone, regimeHeadline, useCommodities, marketOutcomes, fmtDay,
  useEconomy, useEnergy, useOutages, usePredictions, useRadar, useTradePolicy, type EconomyTab, type Tone,
} from '@/lib/marketIntel'
import { EASE, durationS } from '@/lib/motion'
import { cn } from '@/lib/utils'

/** "13965" -> "13,965"; non-numeric values pass through. */
const fmtNum = (v: string) => (/^-?\d+(\.\d+)?$/.test(v) ? Number(v).toLocaleString('en-US', { maximumFractionDigits: 2 }) : v)

const dirTone = (d: string | undefined): Tone => (d === 'up' ? 'positive' : d === 'down' ? 'negative' : 'neutral')

function Delta({ dir, text, className }: { dir?: string; text?: string; className?: string }) {
  if (!text || text === '--') return null
  const Icon = dir === 'up' ? ArrowUpRight : dir === 'down' ? ArrowDownRight : Minus
  return (
    <span className={cn('inline-flex items-center gap-0.5 tabular-nums', TONE_FG[dirTone(dir)], className)}>
      <Icon className="h-3 w-3" aria-hidden />
      {text}
    </span>
  )
}

function Tabs<T extends string>({ id, tabs, value, onChange, label }: { id: string; tabs: readonly { id: T; label: string }[]; value: T; onChange: (t: T) => void; label: string }) {
  return (
    <TabGroup id={id}>
      <div role="tablist" aria-label={label} className="flex gap-1 overflow-x-auto rounded-xl bg-surface-hover p-1 no-scrollbar">
        {tabs.map((t) => (
          <button
            key={t.id}
            role="tab"
            type="button"
            aria-selected={value === t.id}
            onClick={() => onChange(t.id)}
            className={cn(
              'relative min-h-[2.25rem] shrink-0 rounded-lg px-3 text-xs font-semibold transition-colors md:min-h-0 md:py-1.5',
              value === t.id ? 'text-fg-primary' : 'text-fg-muted hover:text-fg-secondary',
            )}
          >
            {value === t.id && <TabIndicator layoutId={`${id}-ind`} className="rounded-lg bg-[rgb(var(--surface-chrome))] shadow-sm" />}
            <span className="relative">{t.label}</span>
          </button>
        ))}
      </div>
    </TabGroup>
  )
}

function ShowAll({ open, onToggle, more }: { open: boolean; onToggle: () => void; more: number }) {
  if (more <= 0) return null
  return (
    <button type="button" onClick={onToggle} aria-expanded={open}
      className="flex w-full min-h-[2.75rem] items-center justify-center gap-1 text-xs font-semibold text-sky-700 hover:bg-surface-hover dark:text-sky-400 md:min-h-0 md:py-2">
      {open ? 'Show less' : `Show ${more} more`}
      <ChevronDown className={cn('h-3.5 w-3.5 transition-transform', open && 'rotate-180')} aria-hidden />
    </button>
  )
}

// ── Market radar (the section's lead element) ────────────────────────────────

function FearGreedDial({ value }: { value: number }) {
  const reduce = useReducedMotion()
  const band = fearGreedBand(value)
  // 180° arc, r=40: length = π·40 ≈ 125.66
  const len = Math.PI * 40
  const stroke = band.tone === 'negative' ? '#ef4444' : band.tone === 'caution' ? '#f59e0b' : band.tone === 'positive' ? '#10b981' : '#64748b'
  return (
    <figure className="flex flex-col items-center" aria-label={`Fear and Greed index ${value} of 100, ${band.label}`}>
      <svg viewBox="0 0 100 58" className="w-36 md:w-40" aria-hidden>
        <path d="M10 50 A40 40 0 0 1 90 50" fill="none" stroke="currentColor" className="text-line-default" strokeWidth="8" strokeLinecap="round" />
        <motion.path
          d="M10 50 A40 40 0 0 1 90 50" fill="none" stroke={stroke} strokeWidth="8" strokeLinecap="round"
          strokeDasharray={len}
          initial={{ strokeDashoffset: reduce ? len * (1 - value / 100) : len }}
          animate={{ strokeDashoffset: len * (1 - value / 100) }}
          transition={{ duration: reduce ? 0 : 1.1, ease: EASE.emphasized }}
        />
      </svg>
      <div className="-mt-7 text-center">
        <div className="text-3xl font-bold tabular-nums text-fg-primary">{value}</div>
        <figcaption className={cn('text-xs font-semibold', TONE_FG[band.tone])}>{band.label}</figcaption>
      </div>
    </figure>
  )
}

function Spark({ values, tone }: { values: number[]; tone: Tone }) {
  if (values.length < 2) return null
  const min = Math.min(...values), max = Math.max(...values)
  const pts = values.map((v, i) => `${(i / (values.length - 1)) * 60},${max === min ? 10 : 18 - ((v - min) / (max - min)) * 16}`).join(' ')
  return (
    <svg viewBox="0 0 60 20" className={cn('h-5 w-14 shrink-0', TONE_FG[tone])} aria-hidden>
      <polyline points={pts} fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" strokeLinecap="round" />
    </svg>
  )
}

export function MarketRadarCard({ className }: { className?: string }) {
  const q = useRadar()
  const d = q.data
  const signals = (d?.signals ?? []).filter((s) => s.name !== 'Fear & Greed')
  const head = d ? regimeHeadline(d) : null
  return (
    <IntelCard title="Market radar" icon={Gauge} accent="text-sky-600 dark:text-sky-400" source="FRED, Yahoo Finance, CoinGecko, blockchain.info, alternative.me"
      feed={feedOf(q, !!d && (d.signals?.length ?? 0) > 0)} pollMs={INTEL_POLL_MS.radar} className={className}
      errorText="The radar could not reach its data sources. It retries automatically.">
      {d && head && (
        <div className="flex min-h-full flex-col px-4 pb-4">
          <div className="flex flex-col items-center gap-4 sm:flex-row sm:items-center">
            {d.fear_greed_index != null && <FearGreedDial value={d.fear_greed_index} />}
            <div className="min-w-0 flex-1 text-center sm:text-left">
              <p className={cn('text-lg font-semibold leading-snug', TONE_FG[head.tone])}>{head.title}</p>
              <p className="mt-1 text-[13px] text-fg-muted">
                {`${signals.length} cross-asset signals (liquidity, flows, equity regime, crypto, gold) plus the Fear & Greed index.`}
              </p>
            </div>
          </div>
          {/* tiles stretch to fill the card height on desktop */}
          <ul className="mt-4 grid flex-1 auto-rows-fr grid-cols-1 gap-2 sm:grid-cols-2">
            {signals.map((s) => {
              const tone = radarTone(s.status_color)
              return (
                <li key={s.name} className="flex items-center gap-3 rounded-xl border border-line-subtle bg-surface-hover/60 px-3 py-2">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span className="text-[13px] font-medium text-fg-primary">{s.name}</span>
                      <span className={cn('rounded-md border px-1.5 py-px text-[10px] font-semibold', TONE_SOFT[tone], TONE_FG[tone])}>
                        {s.status.charAt(0) + s.status.slice(1).toLowerCase()}
                      </span>
                    </div>
                    <div className="mt-0.5 truncate text-[11px] text-fg-muted">
                      <span className="font-medium tabular-nums text-fg-secondary">{s.value}</span>{s.detail ? ` · ${s.detail}` : ''}
                    </div>
                  </div>
                  <Spark values={s.sparkline ?? []} tone={tone} />
                </li>
              )
            })}
          </ul>
        </div>
      )}
    </IntelCard>
  )
}

// ── Commodities & volatility ─────────────────────────────────────────────────

export function CommoditiesCard({ className }: { className?: string }) {
  const q = useCommodities()
  const groups = useMemo(() => groupCommodities(q.data?.commodities ?? []), [q.data])
  const vix = q.data?.commodities.find((c) => c.symbol === 'VIX')
  const vixVal = vix ? Number(vix.price.replace(/[$,]/g, '')) : null
  const vixRead = vixVal == null ? null : vixVal >= 30 ? { t: 'High stress', tone: 'negative' as Tone } : vixVal >= 20 ? { t: 'Elevated', tone: 'caution' as Tone } : { t: 'Calm', tone: 'positive' as Tone }
  return (
    <IntelCard title="Commodities & volatility" icon={Activity} accent="text-amber-600 dark:text-amber-400" source="Yahoo Finance"
      feed={feedOf(q, groups.length > 0)} pollMs={INTEL_POLL_MS.commodities} className={className}
      errorText="Quotes are unavailable right now. The board refreshes every 30 seconds.">
      <div className="px-4 pb-3">
        {vix && vixRead && (
          <div className={cn('mb-3 flex items-center justify-between rounded-xl border px-3 py-2', TONE_SOFT[vixRead.tone])}>
            <div>
              <div className="text-[11px] text-fg-muted">Volatility (VIX)</div>
              <div className={cn('text-sm font-semibold', TONE_FG[vixRead.tone])}>{vixRead.t}</div>
            </div>
            <div className="text-right">
              <PriceFlash value={vixVal}><span className="text-xl font-bold tabular-nums text-fg-primary">{vix.price}</span></PriceFlash>
              <div className="text-[11px]"><Delta dir={vix.direction} text={vix.change_pct} /></div>
            </div>
          </div>
        )}
        <div className="space-y-3">
          {groups.filter((g) => g.id !== 'macro').map((g) => (
            <div key={g.id}>
              <div className="mb-1 text-[11px] font-medium text-fg-muted">{g.label}</div>
              <ul className="divide-y divide-line-subtle">
                {g.rows.map((c) => (
                  <li key={c.symbol} className="flex items-center justify-between gap-3 py-1.5">
                    <span className="min-w-0 truncate text-[13px] text-fg-primary">{c.name}</span>
                    <span className="flex shrink-0 items-baseline gap-3">
                      <PriceFlash value={Number(c.price.replace(/[$,]/g, '')) || null}>
                        <span className="text-[13px] font-semibold tabular-nums text-fg-primary">{c.price}</span>
                      </PriceFlash>
                      <Delta dir={c.direction} text={c.change_pct} className="w-16 justify-end text-[12px]" />
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      </div>
    </IntelCard>
  )
}

// ── Economic indicators ──────────────────────────────────────────────────────

export function EconomicIndicatorsCard({ className }: { className?: string }) {
  const [tab, setTab] = useState<EconomyTab>('indicators')
  const q = useEconomy(tab)
  const rows = q.data?.tab === tab ? q.data.indicators : []
  return (
    <IntelCard title="Economic indicators" icon={Landmark} accent="text-emerald-600 dark:text-emerald-400" source="FRED (St. Louis Fed)"
      feed={feedOf(q, rows.length > 0)} pollMs={INTEL_POLL_MS.economy} className={className}
      toolbar={<Tabs id="intel-economy" tabs={ECONOMY_TABS} value={tab} onChange={setTab} label="Indicator group" />}
      errorText="FRED did not return this group. It retries automatically.">
      <ul className="divide-y divide-line-subtle px-4 pb-2">
        {rows.map((r) => (
          <li key={r.series_id} className="flex items-center justify-between gap-3 py-2.5">
            <div className="min-w-0">
              <div className="truncate text-[13px] text-fg-primary">{r.name}</div>
              <div className="text-[11px] text-fg-muted">As of {fmtDay(r.date)}</div>
            </div>
            <div className="shrink-0 text-right">
              <div className="text-[15px] font-semibold tabular-nums text-fg-primary">{r.value}</div>
              <Delta dir={r.change_direction} text={r.change} className="text-[11px]" />
            </div>
          </li>
        ))}
      </ul>
    </IntelCard>
  )
}

// ── Prediction markets ───────────────────────────────────────────────────────

const PRED_TABS = [{ id: 'stocks', label: 'Markets & finance' }, { id: 'trending', label: 'Trending' }] as const
type PredTab = (typeof PRED_TABS)[number]['id']

export function PredictionsCard({ className }: { className?: string }) {
  const [tab, setTab] = useState<PredTab>('stocks')
  const [all, setAll] = useState(false)
  const reduce = useReducedMotion()
  const q = usePredictions()
  const items = (tab === 'stocks' ? q.data?.stocks : [...(q.data?.trending ?? []), ...(q.data?.macro ?? [])]) ?? []
  const shown = all ? items : items.slice(0, 5)
  const has = !!q.data && (q.data.stocks.length + q.data.trending.length + q.data.macro.length) > 0
  return (
    <IntelCard title="Prediction markets" icon={Sparkles} accent="text-violet-600 dark:text-violet-400" source="Polymarket"
      feed={feedOf(q, has)} pollMs={INTEL_POLL_MS.predictions} className={className}
      toolbar={<Tabs id="intel-pred" tabs={PRED_TABS} value={tab} onChange={(t) => { setTab(t); setAll(false) }} label="Market group" />}
      errorText="Polymarket did not return markets. It retries every minute.">
      {items.length === 0 ? (
        <p className="px-4 pb-4 text-[13px] text-fg-muted">No open markets in this group right now. Try the other tab.</p>
      ) : (
        <>
          <ul className="space-y-2.5 px-4 pb-2">
            {shown.map((m, i) => {
              const o = marketOutcomes(m)
              return (
                <li key={`${m.slug ?? m.question}-${i}`}>
                  <a href={m.slug ? `https://polymarket.com/event/${m.slug}` : undefined} target="_blank" rel="noopener noreferrer"
                    className="group block rounded-xl px-1 py-1 hover:bg-surface-hover">
                    <span className="line-clamp-2 text-[13px] leading-snug text-fg-primary group-hover:underline">{m.question}</span>
                    <div className="mt-1.5 space-y-1.5">
                      {o.rows.map((r) => (
                        <div key={r.name}>
                          <div className="flex items-baseline justify-between gap-2 text-[12px]">
                            <span className="truncate text-fg-secondary">{o.binary ? 'Chance of yes' : r.name}</span>
                            <span className="shrink-0 font-semibold tabular-nums text-fg-primary">{r.pct}%</span>
                          </div>
                          <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-surface-hover" aria-hidden>
                            <motion.div className="h-full rounded-full bg-violet-500/80"
                              initial={{ width: reduce ? `${r.pct}%` : 0 }} animate={{ width: `${r.pct}%` }}
                              transition={{ duration: reduce ? 0 : durationS('slow'), ease: EASE.standard }} />
                          </div>
                        </div>
                      ))}
                    </div>
                    {m.volume && <div className="mt-1 text-[11px] text-fg-muted">{m.volume} traded</div>}
                  </a>
                </li>
              )
            })}
          </ul>
          <ShowAll open={all} onToggle={() => setAll((v) => !v)} more={items.length - 5} />
        </>
      )}
    </IntelCard>
  )
}

// ── Trade policy ─────────────────────────────────────────────────────────────

export function TradePolicyCard({ className }: { className?: string }) {
  const [all, setAll] = useState(false)
  const q = useTradePolicy()
  const items = q.data?.policies ?? []
  const shown = all ? items : items.slice(0, 5)
  const available = !!q.data && !(items.length === 0 && q.data.source_status === 'unavailable')
  return (
    <IntelCard title="Trade policy" icon={Scale} accent="text-sky-600 dark:text-sky-400" source="The Guardian, GDELT, Google News"
      feed={feedOf(q, available)} pollMs={INTEL_POLL_MS.tradePolicy} className={className}
      errorText="Trade-policy news sources did not respond. They are retried every 5 minutes.">
      {items.length === 0 ? (
        <p className="px-4 pb-4 text-[13px] text-fg-muted">No new trade-policy headlines in the last few days.</p>
      ) : (
        <>
          <ul className="divide-y divide-line-subtle px-4">
            {shown.map((p, i) => {
              const tone: Tone = p.category === 'tariff' || p.category === 'sanctions' || p.category === 'sanction' ? 'negative' : p.category === 'restriction' ? 'caution' : 'neutral'
              return (
                <li key={`${p.url ?? p.title}-${i}`} className="py-2.5">
                  <a href={p.url} target="_blank" rel="noopener noreferrer" className="group flex items-start gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="mb-1 flex flex-wrap items-center gap-1.5 text-[11px]">
                        <span className={cn('rounded-md border px-1.5 py-px font-semibold', TONE_SOFT[tone], TONE_FG[tone])}>{policyLabel(p.category)}</span>
                        {p.country && <span className="text-fg-muted">{p.country}</span>}
                      </div>
                      <p className="line-clamp-2 text-[13px] leading-snug text-fg-primary group-hover:underline">{p.title}</p>
                      <p className="mt-0.5 text-[11px] text-fg-muted">{p.source} · {fmtDay(p.date)}</p>
                    </div>
                    <ExternalLink className="mt-1 h-3.5 w-3.5 shrink-0 text-fg-muted" aria-hidden />
                  </a>
                </li>
              )
            })}
          </ul>
          <ShowAll open={all} onToggle={() => setAll((v) => !v)} more={items.length - 5} />
        </>
      )}
    </IntelCard>
  )
}

// ── Security & infrastructure ────────────────────────────────────────────────

export function SecurityInfraCard({ className }: { className?: string }) {
  const outages = useOutages()
  const energy = useEnergy()
  const quotes = useCommodities()
  const airlines = (quotes.data?.commodities ?? []).filter((c) => c.group === 'airlines')
  const active = (outages.data?.outages ?? []).filter((o) => o.status !== 'normal')
  const hasAny = !!outages.data || !!energy.data || airlines.length > 0
  // The header reflects the outage feed, the section's primary signal.
  const feed = feedOf(outages, hasAny)
  return (
    <IntelCard title="Security & infrastructure" icon={ShieldCheck} accent="text-sky-600 dark:text-sky-400" source="Cloudflare Radar, EIA, Yahoo Finance"
      feed={feed} pollMs={INTEL_POLL_MS.outages} className={className}
      errorText="Infrastructure feeds are unavailable right now. They retry automatically.">
      <div className="grid gap-4 px-4 pb-4 md:grid-cols-3">
        <div>
          <h4 className="mb-2 text-[12px] font-semibold text-fg-secondary">Internet connectivity</h4>
          {!outages.data ? (
            <p className="rounded-xl border border-line-subtle px-3 py-2 text-[13px] text-fg-muted">
              {outages.isError ? 'Outage feed unavailable. Status unknown, not assumed normal.' : 'Checking…'}
            </p>
          ) : active.length === 0 ? (
            <div className={cn('flex items-center gap-2 rounded-xl border px-3 py-2', TONE_SOFT.positive)}>
              <Wifi className={cn('h-4 w-4', TONE_FG.positive)} aria-hidden />
              <span className="text-[13px] text-fg-primary">No major outages detected</span>
            </div>
          ) : (
            <ul className="space-y-1.5">
              {active.slice(0, 5).map((o) => {
                const tone: Tone = o.status === 'outage' ? 'negative' : 'caution'
                return (
                  <li key={o.country_code} className={cn('flex items-center justify-between rounded-xl border px-3 py-1.5', TONE_SOFT[tone])}>
                    <span className="flex items-center gap-2 text-[13px] text-fg-primary"><WifiOff className={cn('h-3.5 w-3.5', TONE_FG[tone])} aria-hidden />{o.country}</span>
                    <span className={cn('text-[11px] font-semibold', TONE_FG[tone])}>{o.status === 'outage' ? 'Outage' : 'Degraded'}</span>
                  </li>
                )
              })}
            </ul>
          )}
        </div>

        <div>
          <h4 className="mb-2 text-[12px] font-semibold text-fg-secondary">Energy prices</h4>
          {!(energy.data?.data ?? []).length ? (
            <p className="rounded-xl border border-line-subtle px-3 py-2 text-[13px] text-fg-muted">{energy.isError ? 'EIA prices unavailable right now.' : 'Loading…'}</p>
          ) : (
            <ul className="divide-y divide-line-subtle">
              {energy.data!.data.slice(0, 4).map((e) => (
                <li key={e.series_id} className="flex items-center justify-between gap-2 py-1.5">
                  <span className="min-w-0 truncate text-[13px] text-fg-primary">{e.name.replace(/ Price.*$/, '')}</span>
                  <span className="shrink-0 text-right text-[13px] font-semibold tabular-nums text-fg-primary">
                    {fmtNum(e.value)} <span className="text-[11px] font-normal text-fg-muted">{e.unit}</span>
                    {e.change && <span className={cn('ml-2 text-[11px]', TONE_FG[(parsePct(e.change) ?? 0) > 0 ? 'positive' : (parsePct(e.change) ?? 0) < 0 ? 'negative' : 'neutral'])}>{e.change}</span>}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>

        <div>
          <h4 className="mb-2 text-[12px] font-semibold text-fg-secondary">Airlines (travel disruption gauge)</h4>
          {!airlines.length ? (
            <p className="rounded-xl border border-line-subtle px-3 py-2 text-[13px] text-fg-muted">{quotes.isError ? 'Airline quotes unavailable right now.' : 'Loading…'}</p>
          ) : (
            <ul className="grid grid-cols-2 gap-1.5">
              {airlines.map((a) => (
                <li key={a.symbol} className="rounded-xl border border-line-subtle bg-surface-hover/60 px-2.5 py-1.5">
                  <div className="flex items-center justify-between text-[12px]">
                    <span className="font-semibold text-fg-primary">{a.symbol}</span>
                    <PriceFlash value={Number(a.price.replace(/[$,]/g, '')) || null}><span className="tabular-nums text-fg-primary">{a.price}</span></PriceFlash>
                  </div>
                  <Delta dir={a.direction} text={a.change_pct} className="text-[11px]" />
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </IntelCard>
  )
}
