import React from 'react'
import { evolvePath } from '@remotion/paths'
import { AbsoluteFill, Easing, Img, interpolate, random, staticFile, useCurrentFrame, useVideoConfig } from 'remotion'
import { Chip, Flash, LightSweep, Phone } from './fx'
import { C, SAFE, body, display, mono } from './theme'

const clamp = { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' } as const
const ease = Easing.out(Easing.cubic)

/** Big display word that slides up and un-blurs. */
const Title: React.FC<{ at: number; size?: number; color?: string; children: React.ReactNode; y: number; weight?: number }> = ({
  at, size = 120, color = C.white, children, y, weight = 800,
}) => {
  const f = useCurrentFrame() - at
  if (f < 0) return null
  const o = interpolate(f, [0, 8], [0, 1], clamp)
  const ty = interpolate(f, [0, 12], [40, 0], { ...clamp, easing: ease })
  const blur = interpolate(f, [0, 10], [14, 0], clamp)
  return (
    <div style={{ position: 'absolute', left: SAFE.left, right: 1080 - SAFE.right, top: y, textAlign: 'center',
      fontFamily: display, fontWeight: weight, fontSize: size, lineHeight: 0.95, letterSpacing: '-0.03em', color,
      opacity: o, transform: `translateY(${ty}px)`, filter: `blur(${blur}px)`, textShadow: '0 10px 40px rgba(0,0,0,0.7)' }}>
      {children}
    </div>
  )
}

/** Small uppercase kicker above a product scene. */
const Kicker: React.FC<{ children: React.ReactNode; color?: string }> = ({ children, color = C.cyan }) => {
  const f = useCurrentFrame()
  const w = interpolate(f, [4, 20], [0, 1], { ...clamp, easing: ease })
  return (
    <div style={{ position: 'absolute', top: SAFE.top + 4, left: 0, right: 0, display: 'flex', justifyContent: 'center' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 16, fontFamily: mono, fontWeight: 700, fontSize: 30,
        letterSpacing: '0.24em', color, opacity: w }}>
        <span style={{ height: 2, width: 70 * w, background: color }} />
        {children}
        <span style={{ height: 2, width: 70 * w, background: color }} />
      </div>
    </div>
  )
}

// ── 1. Hook: the terminal world ──────────────────────────────────────────────
const TAPE = ['SPX', 'NDX', 'DJI', 'VIX', 'UST10Y', 'GOLD', 'WTI', 'EURUSD', 'DXY', 'BTC', 'HYG', 'TLT']
const TapeRow: React.FC<{ y: number; speed: number; seed: string; size: number; opacity: number }> = ({ y, speed, seed, size, opacity }) => {
  const f = useCurrentFrame()
  const items = Array.from({ length: 24 }, (_, i) => {
    const sym = TAPE[Math.floor(random(`${seed}s${i}`) * TAPE.length)]
    const up = random(`${seed}u${i}`) > 0.42
    const v = (random(`${seed}v${i}`) * 3).toFixed(2)
    return { sym, up, v }
  })
  return (
    <div style={{ position: 'absolute', top: y, left: -(f * speed) % 2400, whiteSpace: 'nowrap', fontFamily: mono, fontWeight: 700,
      fontSize: size, opacity }}>
      {[...items, ...items].map((it, i) => (
        <span key={i} style={{ marginRight: 48 }}>
          <span style={{ color: C.white }}>{it.sym}</span>{' '}
          <span style={{ color: it.up ? C.green : C.red }}>{it.up ? '▲' : '▼'} {it.v}%</span>
        </span>
      ))}
    </div>
  )
}

export const TerminalScene: React.FC = () => {
  const f = useCurrentFrame()
  const push = interpolate(f, [0, 160], [1.12, 1.0], { ...clamp, easing: Easing.out(Easing.quad) })
  // slot-machine digits for "tens of thousands"
  // settles on ~$30,000 (widely reported per-seat price of institutional terminals)
  const spin = (i: number) => (f < 70 + i * 4 ? Math.floor(random(`d${i}${Math.floor(f / 2)}`) * 10) : [3, 0, 0][i])
  return (
    <AbsoluteFill style={{ transform: `scale(${push})` }}>
      {[260, 330, 1500, 1570, 1640].map((y, i) => (
        <TapeRow key={y} y={y} speed={3 + i} seed={`r${i}`} size={i % 2 ? 30 : 38} opacity={i < 2 ? 0.55 : 0.35} />
      ))}
      <Title at={2} y={520} size={150}>WALL<br />STREET</Title>
      <div style={{ position: 'absolute', top: 900, left: 0, right: 0, textAlign: 'center', fontFamily: mono, fontWeight: 700,
        fontSize: 96, color: C.coral, opacity: interpolate(f, [40, 52], [0, 1], clamp), letterSpacing: '0.02em',
        textShadow: `0 0 40px ${C.coral}66` }}>
        ~${spin(0)}{spin(1)},{spin(2)}00<span style={{ fontSize: 46, color: C.muted }}> / yr</span>
      </div>
      <div style={{ position: 'absolute', top: 1030, left: 0, right: 0, textAlign: 'center', fontFamily: body, fontWeight: 600,
        fontSize: 30, letterSpacing: '0.18em', color: C.muted, opacity: interpolate(f, [70, 84], [0, 1], clamp) }}>
        PER TERMINAL SEAT
      </div>
    </AbsoluteFill>
  )
}

// ── 2. Gate: locked out ──────────────────────────────────────────────────────
const LOCK = 'M 60 120 L 60 80 A 60 60 0 0 1 180 80 L 180 120 M 30 120 L 210 120 L 210 280 L 30 280 Z M 120 180 L 120 225'
export const LockedScene: React.FC = () => {
  const f = useCurrentFrame()
  const p = interpolate(f, [0, 22], [0, 1], { ...clamp, easing: Easing.inOut(Easing.cubic) })
  const { strokeDasharray, strokeDashoffset } = evolvePath(p, LOCK)
  const shake = f > 22 && f < 30 ? Math.sin(f * 3) * 8 : 0
  return (
    <AbsoluteFill style={{ background: `radial-gradient(60% 40% at 50% 40%, ${C.red}22, transparent 70%)` }}>
      <svg viewBox="0 0 240 300" width={300} style={{ position: 'absolute', left: 390 + shake, top: 420 }}>
        <path d={LOCK} fill="none" stroke={C.red} strokeWidth={10} strokeLinecap="round" strokeLinejoin="round"
          strokeDasharray={strokeDasharray} strokeDashoffset={strokeDashoffset} style={{ filter: `drop-shadow(0 0 18px ${C.red})` }} />
      </svg>
      <div style={{ position: 'absolute', top: 860, left: 0, right: 0, display: 'flex', justifyContent: 'center' }}>
        <div style={{ fontFamily: mono, fontWeight: 700, fontSize: 34, letterSpacing: '0.2em', color: C.red,
          border: `3px solid ${C.red}`, padding: '14px 28px', borderRadius: 12,
          transform: `rotate(-4deg) scale(${interpolate(f, [24, 30], [1.6, 1], { ...clamp, easing: Easing.out(Easing.back(2)) })})`,
          opacity: interpolate(f, [24, 27], [0, 1], clamp) }}>
          INSTITUTIONS ONLY
        </div>
      </div>
    </AbsoluteFill>
  )
}

// ── 3. Reveal: "Until now." ──────────────────────────────────────────────────
export const RevealScene: React.FC = () => {
  const f = useCurrentFrame()
  const { fps } = useVideoConfig()
  const logo = interpolate(f, [4, 26], [0.6, 1], { ...clamp, easing: Easing.out(Easing.back(1.4)) })
  const glow = interpolate(f, [4, 30, 70], [0, 1, 0.6], clamp)
  return (
    <AbsoluteFill>
      <Flash at={6} dur={12} />
      <LightSweep from={8} dur={20} color={C.cyan} />
      <div style={{ position: 'absolute', top: 360, left: 0, right: 0, display: 'flex', justifyContent: 'center' }}>
        <Img src={staticFile('reel-01/logo.png')} style={{ width: 620, transform: `scale(${logo})`,
          filter: `drop-shadow(0 0 ${30 + 40 * glow}px ${C.cyan})` }} />
      </div>
      <Title at={14} y={800} size={76}><span style={{ whiteSpace: 'nowrap' }}>QuantTrade<span style={{ color: C.cyan }}> AI</span></span></Title>
      <div style={{ position: 'absolute', top: 920, left: 0, right: 0, textAlign: 'center', fontFamily: mono, fontSize: 30,
        letterSpacing: '0.3em', color: C.muted, opacity: interpolate(f, [24, 36], [0, 1], clamp) }}>
        RESEARCH · SCREENING · BACKTESTING
      </div>
      <div style={{ position: 'absolute', top: 1010 + interpolate(f, [0, fps], [80, 0], { ...clamp, easing: ease }), left: 0, right: 0,
        height: 2, background: `linear-gradient(90deg, transparent, ${C.cyan}, transparent)`, opacity: glow }} />
    </AbsoluteFill>
  )
}

// ── 4–7. Product scenes: phone + floating proof chips ────────────────────────
const PHONE_W = 430
const PHONE_LEFT = (1080 - (PHONE_W + 28)) / 2
const PHONE_TOP = 330

export const ProductScene: React.FC<{
  kicker: string; shot: string; scroll?: number; chips: { t: React.ReactNode; at: number; side: 'l' | 'r'; y: number; dot?: boolean; accent?: string }[]
  accent?: string; children?: React.ReactNode
}> = ({ kicker, shot, scroll = 0, chips, accent = C.cyan, children }) => (
  <AbsoluteFill>
    <Kicker color={accent}>{kicker}</Kicker>
    <div style={{ position: 'absolute', left: PHONE_LEFT, top: PHONE_TOP }}>
      <Phone src={shot} width={PHONE_W} scroll={scroll} glow={accent} />
    </div>
    {chips.map((c, i) => (
      <Chip key={i} at={c.at} x={c.side === 'l' ? SAFE.left - 10 : 600} y={c.y} dot={c.dot} accent={c.accent ?? accent}>{c.t}</Chip>
    ))}
    {children}
  </AbsoluteFill>
)

/** Hypothetical equity curve drawn on during the backtest scene (illustrative only, clearly labelled). */
const CURVE = (() => {
  const pts: string[] = []
  let y = 150
  for (let i = 0; i <= 60; i++) {
    y -= (random(`eq${i}`) - 0.42) * 12   // SVG y points down: subtract to rise (with dips)
    pts.push(`${i === 0 ? 'M' : 'L'} ${i * 8} ${Math.max(20, Math.min(170, y))}`)
  }
  return pts.join(' ')
})()
export const BacktestOverlay: React.FC = () => {
  const f = useCurrentFrame()
  const p = interpolate(f, [16, 70], [0, 1], { ...clamp, easing: Easing.inOut(Easing.quad) })
  const { strokeDasharray, strokeDashoffset } = evolvePath(p, CURVE)
  const o = interpolate(f, [10, 20], [0, 1], clamp)
  return (
    <div style={{ position: 'absolute', left: SAFE.left + 10, top: 1000, width: 540, padding: '22px 26px', borderRadius: 24, opacity: o,
      background: 'rgba(13, 24, 40, 0.78)', backdropFilter: 'blur(18px)', border: `1.5px solid ${C.coral}55`,
      boxShadow: '0 20px 50px -12px rgba(0,0,0,0.85)' }}>
      <div style={{ fontFamily: mono, fontSize: 22, letterSpacing: '0.16em', color: C.coral }}>HYPOTHETICAL BACKTEST</div>
      <svg viewBox="0 0 480 190" width={488} height={150} style={{ marginTop: 8 }}>
        <path d={CURVE} fill="none" stroke={C.coral} strokeWidth={4} strokeLinejoin="round" strokeDasharray={strokeDasharray}
          strokeDashoffset={strokeDashoffset} style={{ filter: `drop-shadow(0 0 10px ${C.coral}88)` }} />
      </svg>
      <div style={{ fontFamily: body, fontSize: 19, color: C.muted, lineHeight: 1.3 }}>
        Illustrative. Past performance does not guarantee future results.
      </div>
    </div>
  )
}

// ── 8. End card ──────────────────────────────────────────────────────────────
export const EndCard: React.FC = () => {
  const f = useCurrentFrame()
  const line = (at: number) => ({ opacity: interpolate(f, [at, at + 10], [0, 1], clamp),
    transform: `translateY(${interpolate(f, [at, at + 14], [30, 0], { ...clamp, easing: ease })}px)` })
  return (
    <AbsoluteFill>
      <Flash at={2} dur={10} strength={0.5} />
      <div style={{ position: 'absolute', top: 300, left: 0, right: 0, display: 'flex', justifyContent: 'center', ...line(2) }}>
        <Img src={staticFile('reel-01/logo.png')} style={{ width: 460, filter: `drop-shadow(0 0 40px ${C.cyan})` }} />
      </div>
      <div style={{ position: 'absolute', top: 590, left: SAFE.left - 20, right: 1080 - SAFE.right - 20, textAlign: 'center',
        fontFamily: display, fontWeight: 800, fontSize: 68, lineHeight: 1.04, letterSpacing: '-0.03em' }}>
        <div style={{ color: C.white, ...line(8) }}>Institutional-grade</div>
        <div style={{ color: C.white, ...line(14) }}>research.</div>
        <div style={{ color: C.cyan, marginTop: 18, textShadow: `0 0 40px ${C.cyan}55`, ...line(24) }}>AI in your pocket.</div>
      </div>
      <div style={{ position: 'absolute', top: 1000, left: 0, right: 0, display: 'flex', justifyContent: 'center', gap: 18, ...line(36) }}>
        <span style={{ fontFamily: mono, fontWeight: 700, fontSize: 40, color: C.ink, background: C.cyan, padding: '16px 34px',
          borderRadius: 999, boxShadow: `0 0 50px ${C.cyan}77` }}>quanttrade.us</span>
        <span style={{ fontFamily: body, fontWeight: 700, fontSize: 32, color: C.white, border: '2px solid rgba(255,255,255,0.25)',
          padding: '18px 28px', borderRadius: 999 }}>Free to start</span>
      </div>
      <div style={{ position: 'absolute', top: SAFE.bottom - 70, left: SAFE.left, right: 1080 - SAFE.right, textAlign: 'center',
        fontFamily: body, fontWeight: 500, fontSize: 24, color: C.muted, ...line(40) }}>
        Not investment advice. For research and education only.
      </div>
    </AbsoluteFill>
  )
}
