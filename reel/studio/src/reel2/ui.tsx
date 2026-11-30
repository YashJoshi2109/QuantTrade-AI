/**
 * Illustrated, animated product UI for Reel 02 (no screenshots).
 * A fictional company ("Nova Robotics", NOVA) and illustrative numbers are used
 * throughout, so nothing reads as a real-ticker recommendation.
 */
import React from 'react'
import { evolvePath } from '@remotion/paths'
import { Easing, interpolate, random, useCurrentFrame } from 'remotion'
import { C, body, display, mono } from '../reel/theme'

const clamp = { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' } as const
export const ease = Easing.out(Easing.cubic)
const fade = (f: number, at: number, d = 8) => interpolate(f, [at, at + d], [0, 1], clamp)
const rise = (f: number, at: number, d = 12, by = 24) => interpolate(f, [at, at + d], [by, 0], { ...clamp, easing: ease })

// ── Device frames ────────────────────────────────────────────────────────────

export const Laptop: React.FC<{ width: number; children: React.ReactNode; glow?: string }> = ({ width, children, glow = C.cyan }) => {
  const sw = width, sh = Math.round(width * 0.625)
  return (
    <div style={{ width: sw + 40, filter: `drop-shadow(0 40px 80px ${glow}33)` }}>
      <div style={{ width: sw + 40, height: sh + 40, borderRadius: 26, padding: 20, background: 'linear-gradient(160deg,#2B3544,#0B1018 55%,#1A2230)',
        boxShadow: '0 0 0 1.5px rgba(255,255,255,0.10)' }}>
        <div style={{ width: sw, height: sh, borderRadius: 10, overflow: 'hidden', position: 'relative', background: '#070C14' }}>
          {children}
          <div style={{ position: 'absolute', inset: 0, background: 'linear-gradient(155deg, rgba(255,255,255,0.07), transparent 40%)', pointerEvents: 'none' }} />
        </div>
      </div>
      <div style={{ width: sw + 140, height: 22, marginLeft: -50, borderRadius: '0 0 30px 30px', background: 'linear-gradient(#3A4556,#141B26)' }} />
    </div>
  )
}

export const PhoneFrame: React.FC<{ width: number; children: React.ReactNode; glow?: string }> = ({ width, children, glow = C.cyan }) => {
  const h = Math.round(width * 2.16)
  return (
    <div style={{ width: width + 24, height: h + 24, borderRadius: width * 0.16, padding: 12, background: 'linear-gradient(145deg,#2A3445,#0B1018 45%,#1C2533)',
      boxShadow: `0 0 0 1.5px rgba(255,255,255,0.10), 0 40px 100px -30px ${glow}66` }}>
      <div style={{ width, height: h, borderRadius: width * 0.13, overflow: 'hidden', position: 'relative', background: '#070C14' }}>
        {children}
        <div style={{ position: 'absolute', top: 10, left: '50%', width: width * 0.28, height: width * 0.075, marginLeft: -width * 0.14, borderRadius: 20, background: '#000' }} />
      </div>
    </div>
  )
}

// ── Shared app chrome ────────────────────────────────────────────────────────

const AppBar: React.FC<{ compact: boolean; title: string }> = ({ compact, title }) => (
  <div style={{ height: compact ? 64 : 46, display: 'flex', alignItems: 'center', gap: 10, padding: compact ? '26px 18px 0' : '0 18px',
    borderBottom: '1px solid rgba(255,255,255,0.06)', fontFamily: body, fontWeight: 700, fontSize: compact ? 17 : 15, color: C.white }}>
    <span style={{ width: compact ? 22 : 20, height: compact ? 22 : 20, borderRadius: 6, background: `linear-gradient(135deg, ${C.cyan}, #0A6B8F)` }} />
    {title}
    {!compact && <span style={{ marginLeft: 'auto', fontFamily: mono, fontSize: 12, color: C.muted }}>quanttrade.us</span>}
  </div>
)

const Side: React.FC<{ active: number }> = ({ active }) => (
  <div style={{ width: 150, borderRight: '1px solid rgba(255,255,255,0.06)', padding: '14px 10px', display: 'flex', flexDirection: 'column', gap: 6 }}>
    {['Dashboard', 'AI Copilot', 'Markets', 'Research', 'Backtest'].map((l, i) => (
      <div key={l} style={{ fontFamily: body, fontSize: 12.5, fontWeight: 600, padding: '7px 10px', borderRadius: 8,
        color: i === active ? C.white : C.muted, background: i === active ? `${C.cyan}22` : 'transparent' }}>{l}</div>
    ))}
  </div>
)

const Card: React.FC<{ style?: React.CSSProperties; children: React.ReactNode }> = ({ style, children }) => (
  <div style={{ borderRadius: 14, background: 'rgba(255,255,255,0.045)', border: '1px solid rgba(255,255,255,0.08)', padding: 12, ...style }}>{children}</div>
)

const Bar: React.FC<{ w: string | number; c?: string; h?: number }> = ({ w, c = 'rgba(255,255,255,0.12)', h = 8 }) => (
  <div style={{ width: w, height: h, borderRadius: h, background: c }} />
)

// ── 1. Copilot: question types, answer streams, source chips pop ────────────

export const CopilotUI: React.FC<{ compact: boolean }> = ({ compact }) => {
  const f = useCurrentFrame()
  const q = 'Is Nova Robotics growing profitably?'
  const typed = q.slice(0, Math.floor(interpolate(f, [6, 40], [0, q.length], clamp)))
  const lines = [
    'Revenue grew in each of the last four quarters.',
    'Operating margin turned positive last year.',
    'Main risk: one customer is a large share of sales.',
  ]
  const s = compact ? 1 : 1
  return (
    <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column' }}>
      <AppBar compact={compact} title="AI Copilot" />
      <div style={{ flex: 1, display: 'flex' }}>
        {!compact && <Side active={1} />}
        <div style={{ flex: 1, padding: compact ? 16 : 22, display: 'flex', flexDirection: 'column', gap: 12, transform: `scale(${s})` }}>
          <div style={{ alignSelf: 'flex-end', maxWidth: '82%', padding: '12px 16px', borderRadius: '18px 18px 4px 18px', background: C.cyan,
            color: C.ink, fontFamily: body, fontWeight: 700, fontSize: compact ? 17 : 16, opacity: fade(f, 4) }}>
            {typed}<span style={{ opacity: f % 16 < 8 && f < 44 ? 1 : 0 }}>▍</span>
          </div>
          <div style={{ maxWidth: '92%', padding: '14px 16px', borderRadius: '18px 18px 18px 4px', background: 'rgba(255,255,255,0.06)',
            border: '1px solid rgba(255,255,255,0.08)', opacity: fade(f, 46), transform: `translateY(${rise(f, 46)}px)` }}>
            {lines.map((l, i) => {
              const at = 52 + i * 14
              const n = Math.floor(interpolate(f, [at, at + 16], [0, l.length], clamp))
              return (
                <div key={i} style={{ fontFamily: body, fontSize: compact ? 16 : 15, lineHeight: 1.45, color: C.white, minHeight: 22 }}>
                  {l.slice(0, n)}{n > 0 && <sup style={{ color: C.cyan, fontWeight: 800, marginLeft: 3 }}>{i + 1}</sup>}
                </div>
              )
            })}
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginTop: 12 }}>
              {['10-K annual report', 'Q3 earnings call', 'XBRL financials'].map((c, i) => (
                <span key={c} style={{ fontFamily: mono, fontSize: compact ? 12 : 11.5, fontWeight: 700, color: C.cyan, padding: '5px 9px', borderRadius: 8,
                  border: `1px solid ${C.cyan}66`, background: `${C.cyan}14`, opacity: fade(f, 96 + i * 6, 5),
                  transform: `scale(${interpolate(f, [96 + i * 6, 102 + i * 6], [0.7, 1], { ...clamp, easing: Easing.out(Easing.back(2)) })})` }}>
                  [{i + 1}] {c}
                </span>
              ))}
            </div>
          </div>
          <div style={{ marginTop: 'auto', fontFamily: body, fontSize: 11, color: C.muted, textAlign: 'center' }}>Illustrative example · Not financial advice</div>
        </div>
      </div>
    </div>
  )
}

// ── 2. Research: price line draws, filings + plain-English summary ──────────

const LINE = (() => {
  const p: string[] = []; let y = 120
  for (let i = 0; i <= 70; i++) { y -= (random(`r2${i}`) - 0.45) * 9; p.push(`${i ? 'L' : 'M'} ${i * 6} ${Math.max(10, Math.min(150, y))}`) }
  return p.join(' ')
})()

export const ResearchUI: React.FC<{ compact: boolean }> = ({ compact }) => {
  const f = useCurrentFrame()
  const prog = interpolate(f, [8, 60], [0, 1], { ...clamp, easing: Easing.inOut(Easing.quad) })
  const { strokeDasharray, strokeDashoffset } = evolvePath(prog, LINE)
  return (
    <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column' }}>
      <AppBar compact={compact} title="Research" />
      <div style={{ flex: 1, display: 'flex' }}>
        {!compact && <Side active={3} />}
        <div style={{ flex: 1, padding: compact ? 14 : 18, display: 'grid', gap: 10, gridTemplateColumns: compact ? '1fr' : '1.4fr 1fr', alignContent: 'start' }}>
          <Card>
            <div style={{ display: 'flex', alignItems: 'baseline', gap: 10 }}>
              <span style={{ fontFamily: display, fontWeight: 800, fontSize: compact ? 22 : 20, color: C.white }}>NOVA</span>
              <span style={{ fontFamily: body, fontSize: 12, color: C.muted }}>Nova Robotics · illustrative</span>
            </div>
            <svg viewBox="0 0 420 160" width="100%" height={compact ? 130 : 150} style={{ marginTop: 6 }}>
              {[40, 80, 120].map((y) => <line key={y} x1={0} x2={420} y1={y} y2={y} stroke="rgba(255,255,255,0.06)" />)}
              <path d={LINE} fill="none" stroke={C.cyan} strokeWidth={3} strokeDasharray={strokeDasharray} strokeDashoffset={strokeDashoffset}
                style={{ filter: `drop-shadow(0 0 6px ${C.cyan}88)` }} />
            </svg>
          </Card>
          <Card style={{ opacity: fade(f, 30), transform: `translateY(${rise(f, 30)}px)` }}>
            <div style={{ fontFamily: mono, fontSize: 11, letterSpacing: '0.14em', color: C.cyan }}>AI SUMMARY · PLAIN ENGLISH</div>
            {['Sales are growing faster than costs.', 'Cash covers two years of spending.', 'Watch: customer concentration.'].map((t, i) => (
              <div key={t} style={{ fontFamily: body, fontSize: compact ? 15 : 13.5, color: C.white, marginTop: 7, opacity: fade(f, 40 + i * 9),
                display: 'flex', gap: 8 }}><span style={{ color: i === 2 ? C.coral : C.green }}>●</span>{t}</div>
            ))}
          </Card>
          <Card style={{ gridColumn: compact ? undefined : '1 / span 2', opacity: fade(f, 58) }}>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              {['10-K', '10-Q', '8-K', 'Earnings call', 'Balance sheet', 'Cash flow'].map((t, i) => (
                <span key={t} style={{ fontFamily: mono, fontSize: 12, fontWeight: 700, color: C.white, padding: '6px 10px', borderRadius: 8,
                  background: 'rgba(255,255,255,0.07)', opacity: fade(f, 62 + i * 4, 5) }}>📄 {t}</span>
              ))}
            </div>
          </Card>
        </div>
      </div>
    </div>
  )
}

// ── 3. Markets: heatmap pulses, sentiment gauge, rates line, LIVE ───────────

export const MarketsUI: React.FC<{ compact: boolean }> = ({ compact }) => {
  const f = useCurrentFrame()
  const tiles = Array.from({ length: compact ? 24 : 40 }, (_, i) => i)
  const gauge = interpolate(f, [10, 50], [0, 0.62], { ...clamp, easing: ease })
  const ang = -180 + 180 * gauge
  const rate = 'M 0 60 C 40 50, 70 70, 110 45 S 170 30, 210 38 S 260 20, 300 26'
  const { strokeDasharray, strokeDashoffset } = evolvePath(interpolate(f, [20, 70], [0, 1], clamp), rate)
  return (
    <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column' }}>
      <AppBar compact={compact} title="Market intelligence" />
      <div style={{ flex: 1, display: 'flex' }}>
        {!compact && <Side active={0} />}
        <div style={{ flex: 1, padding: compact ? 14 : 18, display: 'grid', gap: 10, gridTemplateColumns: compact ? '1fr' : '1.3fr 1fr', alignContent: 'start' }}>
          <Card style={{ gridRow: compact ? undefined : 'span 2' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', fontFamily: mono, fontSize: 11, color: C.muted }}>
              <span>SECTOR HEATMAP</span>
              <span style={{ color: C.green }}>● LIVE</span>
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: `repeat(${compact ? 6 : 8}, 1fr)`, gap: 4, marginTop: 8 }}>
              {tiles.map((i) => {
                const v = Math.sin(i * 1.7 + f / 14) * 0.5 + (random(`hm${i}`) - 0.5)
                const c = v > 0 ? `rgba(34,227,154,${0.25 + Math.min(0.6, v)})` : `rgba(255,93,108,${0.25 + Math.min(0.6, -v)})`
                return <div key={i} style={{ aspectRatio: '1.3', borderRadius: 4, background: c, opacity: fade(f, 4 + (i % 10) * 2, 6) }} />
              })}
            </div>
          </Card>
          <Card style={{ opacity: fade(f, 8) }}>
            <div style={{ fontFamily: mono, fontSize: 11, color: C.muted }}>RISK RADAR</div>
            <svg viewBox="0 0 200 110" width="100%" height={compact ? 90 : 100}>
              <path d="M 20 100 A 80 80 0 0 1 180 100" fill="none" stroke="rgba(255,255,255,0.1)" strokeWidth={14} strokeLinecap="round" />
              <path d="M 20 100 A 80 80 0 0 1 180 100" fill="none" stroke="url(#g)" strokeWidth={14} strokeLinecap="round" strokeDasharray={`${251 * gauge} 400`} />
              <defs><linearGradient id="g"><stop offset="0" stopColor={C.red} /><stop offset="0.5" stopColor="#F5C451" /><stop offset="1" stopColor={C.green} /></linearGradient></defs>
              <line x1={100} y1={100} x2={100 + 62 * Math.cos((ang * Math.PI) / 180)} y2={100 + 62 * Math.sin((ang * Math.PI) / 180)} stroke={C.white} strokeWidth={4} strokeLinecap="round" />
            </svg>
          </Card>
          <Card style={{ opacity: fade(f, 16) }}>
            <div style={{ fontFamily: mono, fontSize: 11, color: C.muted }}>10Y TREASURY · RATES</div>
            <svg viewBox="0 0 300 80" width="100%" height={compact ? 64 : 70}>
              <path d={rate} fill="none" stroke={C.coral} strokeWidth={3} strokeDasharray={strokeDasharray} strokeDashoffset={strokeDashoffset} />
            </svg>
          </Card>
        </div>
      </div>
    </div>
  )
}

// ── 4. Backtest: rule builder, equity curve, Monte Carlo fan, label ─────────

export const BacktestUI: React.FC<{ compact: boolean }> = ({ compact }) => {
  const f = useCurrentFrame()
  const paths = Array.from({ length: 9 }, (_, k) => {
    let y = 130; const p: string[] = []
    for (let i = 0; i <= 50; i++) { y -= (random(`mc${k}-${i}`) - 0.46) * 8; p.push(`${i ? 'L' : 'M'} ${i * 8} ${Math.max(8, Math.min(150, y))}`) }
    return p.join(' ')
  })
  const prog = interpolate(f, [14, 70], [0, 1], { ...clamp, easing: Easing.inOut(Easing.quad) })
  return (
    <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column' }}>
      <AppBar compact={compact} title="Backtester" />
      <div style={{ flex: 1, display: 'flex' }}>
        {!compact && <Side active={4} />}
        <div style={{ flex: 1, padding: compact ? 14 : 18, display: 'grid', gap: 10, gridTemplateColumns: compact ? '1fr' : '0.9fr 1.4fr', alignContent: 'start' }}>
          <Card style={{ opacity: fade(f, 2) }}>
            <div style={{ fontFamily: mono, fontSize: 11, color: C.coral }}>STRATEGY RULES</div>
            {['BUY when price > 50-day avg', 'SELL when it crosses below', 'Test: 10 years of history'].map((t, i) => (
              <div key={t} style={{ fontFamily: body, fontSize: compact ? 14.5 : 13, color: C.white, marginTop: 8, padding: '7px 10px', borderRadius: 8,
                background: 'rgba(255,255,255,0.05)', opacity: fade(f, 4 + i * 6), transform: `translateX(${rise(f, 4 + i * 6, 10, -20)}px)` }}>{t}</div>
            ))}
          </Card>
          <Card style={{ opacity: fade(f, 10) }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', fontFamily: mono, fontSize: 11, color: C.muted }}>
              <span>MONTE CARLO · 1,000 PATHS</span><span style={{ color: C.coral }}>HYPOTHETICAL</span>
            </div>
            <svg viewBox="0 0 400 160" width="100%" height={compact ? 130 : 150}>
              {paths.map((d, k) => {
                const { strokeDasharray, strokeDashoffset } = evolvePath(prog, d)
                return <path key={k} d={d} fill="none" stroke={k === 4 ? C.coral : 'rgba(255,138,112,0.28)'} strokeWidth={k === 4 ? 3.5 : 1.6}
                  strokeDasharray={strokeDasharray} strokeDashoffset={strokeDashoffset} />
              })}
            </svg>
            <div style={{ fontFamily: body, fontSize: 11, color: C.muted }}>Illustrative. Past performance does not guarantee future results.</div>
          </Card>
        </div>
      </div>
    </div>
  )
}

export { Bar, Card }

// ── 5. Compare: two companies, bars grow side by side ───────────────────────
export const CompareUI: React.FC<{ compact: boolean }> = ({ compact }) => {
  const f = useCurrentFrame()
  const rows = [
    { k: 'Revenue growth', a: 0.72, b: 0.41 }, { k: 'Operating margin', a: 0.55, b: 0.66 },
    { k: 'Debt / equity', a: 0.28, b: 0.74, inv: true }, { k: 'Free cash flow', a: 0.6, b: 0.35 },
  ]
  return (
    <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column' }}>
      <AppBar compact={compact} title="Compare" />
      <div style={{ flex: 1, display: 'flex' }}>
        {!compact && <Side active={3} />}
        <div style={{ flex: 1, padding: compact ? 14 : 20 }}>
          <div style={{ display: 'flex', gap: 10, marginBottom: 12 }}>
            {[['NOVA', C.cyan], ['ORBT', C.coral]].map(([n, c]) => (
              <span key={n} style={{ fontFamily: display, fontWeight: 800, fontSize: compact ? 18 : 17, color: c, padding: '6px 12px', borderRadius: 10, border: `1.5px solid ${c}66` }}>{n}</span>
            ))}
            <span style={{ fontFamily: body, fontSize: 11, color: C.muted, alignSelf: 'center' }}>fictional companies</span>
          </div>
          {rows.map((r, i) => {
            const p = interpolate(f, [8 + i * 8, 30 + i * 8], [0, 1], { ...clamp, easing: ease })
            return (
              <div key={r.k} style={{ marginBottom: compact ? 12 : 10 }}>
                <div style={{ fontFamily: body, fontSize: compact ? 13.5 : 12.5, color: C.muted, marginBottom: 4 }}>{r.k}{r.inv ? ' (lower is safer)' : ''}</div>
                {[[r.a, C.cyan], [r.b, C.coral]].map(([v, c], j) => (
                  <div key={j} style={{ height: compact ? 11 : 10, borderRadius: 10, background: 'rgba(255,255,255,0.06)', marginTop: 4 }}>
                    <div style={{ width: `${(v as number) * 100 * p}%`, height: '100%', borderRadius: 10, background: c as string, boxShadow: `0 0 10px ${c}88` }} />
                  </div>
                ))}
              </div>
            )
          })}
        </div>
      </div>
    </div>
  )
}

// ── 6. Calendar: earnings + dividend days light up ──────────────────────────
export const CalendarUI: React.FC<{ compact: boolean }> = ({ compact }) => {
  const f = useCurrentFrame()
  const marks: Record<number, 'E' | 'D'> = { 4: 'E', 9: 'D', 12: 'E', 17: 'E', 20: 'D', 25: 'E' }
  return (
    <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column' }}>
      <AppBar compact={compact} title="Earnings & dividends" />
      <div style={{ flex: 1, display: 'flex' }}>
        {!compact && <Side active={0} />}
        <div style={{ flex: 1, padding: compact ? 14 : 20 }}>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(7, 1fr)', gap: compact ? 5 : 6 }}>
            {Array.from({ length: 28 }, (_, i) => {
              const m = marks[i]
              const on = m && f > 10 + i * 1.6
              const c = m === 'E' ? C.cyan : C.green
              return (
                <div key={i} style={{ aspectRatio: '1', borderRadius: 8, display: 'grid', placeItems: 'center', fontFamily: mono, fontSize: compact ? 12 : 11,
                  color: on ? C.ink : C.muted, background: on ? c : 'rgba(255,255,255,0.04)', boxShadow: on ? `0 0 16px ${c}88` : 'none',
                  transform: `scale(${on ? interpolate(f - (10 + i * 1.6), [0, 6], [1.3, 1], clamp) : 1})` }}>{i + 1}</div>
              )
            })}
          </div>
          <div style={{ display: 'flex', gap: 14, marginTop: 12, fontFamily: body, fontSize: compact ? 13 : 12, color: C.white }}>
            <span><span style={{ color: C.cyan }}>■</span> Earnings</span><span><span style={{ color: C.green }}>■</span> Ex-dividend</span>
          </div>
        </div>
      </div>
    </div>
  )
}

// ── 7. Alerts: notifications slide in ───────────────────────────────────────
export const AlertsUI: React.FC<{ compact: boolean }> = ({ compact }) => {
  const f = useCurrentFrame()
  const items = [
    { t: 'NOVA crossed your $120 alert', s: 'Price alert', c: C.cyan },
    { t: 'NOVA reports earnings tomorrow', s: 'Calendar', c: C.green },
    { t: 'New 10-Q filed for NOVA', s: 'SEC filing', c: C.coral },
  ]
  return (
    <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column' }}>
      <AppBar compact={compact} title="Alerts" />
      <div style={{ flex: 1, display: 'flex' }}>
        {!compact && <Side active={0} />}
        <div style={{ flex: 1, padding: compact ? 14 : 20, display: 'flex', flexDirection: 'column', gap: 10 }}>
          {items.map((it, i) => {
            const t = f - (8 + i * 14)
            return (
              <div key={it.t} style={{ display: 'flex', gap: 12, alignItems: 'center', padding: compact ? 12 : 12, borderRadius: 14,
                background: 'rgba(255,255,255,0.05)', border: `1px solid ${it.c}55`, opacity: interpolate(t, [0, 6], [0, 1], clamp),
                transform: `translateX(${interpolate(t, [0, 12], [60, 0], { ...clamp, easing: Easing.out(Easing.back(1.4)) })}px)` }}>
                <span style={{ width: 34, height: 34, borderRadius: 10, background: `${it.c}22`, display: 'grid', placeItems: 'center', color: it.c, fontSize: 18 }}>🔔</span>
                <div>
                  <div style={{ fontFamily: body, fontWeight: 700, fontSize: compact ? 14.5 : 13.5, color: C.white }}>{it.t}</div>
                  <div style={{ fontFamily: mono, fontSize: 11, color: C.muted }}>{it.s} · illustrative</div>
                </div>
              </div>
            )
          })}
        </div>
      </div>
    </div>
  )
}
