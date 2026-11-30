/** Vector story illustrations for Reel 02 (all drawn in code, all owned). */
import React from 'react'
import { evolvePath } from '@remotion/paths'
import { AbsoluteFill, Easing, interpolate, random, useCurrentFrame, useVideoConfig } from 'remotion'
import { C, body, display, mono } from '../reel/theme'

const clamp = { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' } as const
const ease = Easing.out(Easing.cubic)
export const useWide = () => { const { width, height } = useVideoConfig(); return width > height }

// ── Sam ──────────────────────────────────────────────────────────────────────
export type Mood = 'neutral' | 'worried' | 'curious' | 'calm'

export const Sam: React.FC<{ size: number; mood?: Mood; phoneGlow?: string; lookUp?: boolean }> = ({ size, mood = 'neutral', phoneGlow, lookUp }) => {
  const f = useCurrentFrame()
  const breathe = 1 + Math.sin(f / 18) * 0.012
  const blink = f % 96 > 92 ? 0.15 : 1
  const eyeY = lookUp ? 112 : 120
  const brow = mood === 'worried' ? 'M 112 100 L 132 104 M 168 104 L 188 100' : mood === 'curious' ? 'M 112 102 L 132 98 M 168 100 L 188 100' : 'M 112 101 L 132 100 M 168 100 L 188 101'
  const mouth = mood === 'worried' ? 'M 134 156 Q 150 146 166 156' : mood === 'calm' ? 'M 132 150 Q 150 164 168 150' : mood === 'curious' ? 'M 140 154 Q 150 158 160 152' : 'M 136 153 Q 150 157 164 153'
  return (
    <svg viewBox="0 0 300 420" width={size} height={size * 1.4} style={{ overflow: 'visible' }}>
      <defs>
        <linearGradient id="hood" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stopColor="#1E3A5F" /><stop offset="1" stopColor="#0E1E33" /></linearGradient>
        <radialGradient id="pglow"><stop offset="0" stopColor={phoneGlow ?? 'transparent'} stopOpacity="0.55" /><stop offset="1" stopColor={phoneGlow ?? 'transparent'} stopOpacity="0" /></radialGradient>
      </defs>
      <g transform={`translate(150 420) scale(1 ${breathe}) translate(-150 -420)`}>
        {/* body / hoodie */}
        <path d="M 40 420 C 40 300, 80 240, 150 236 C 220 240, 260 300, 260 420 Z" fill="url(#hood)" stroke="rgba(255,255,255,0.08)" strokeWidth={2} />
        <path d="M 112 244 Q 150 290 188 244" fill="none" stroke="#2C5282" strokeWidth={6} strokeLinecap="round" />
        {/* neck + head */}
        <rect x={132} y={196} width={36} height={50} rx={14} fill="#C98E6B" />
        <ellipse cx={150} cy={130} rx={62} ry={72} fill="#E0A47E" />
        <path d="M 88 122 C 86 60, 130 46, 160 52 C 200 56, 218 86, 212 124 C 200 96, 170 84, 130 92 C 108 96, 96 108, 88 122 Z" fill="#1B1B22" />
        {/* eyes, brows, mouth */}
        <ellipse cx={128} cy={eyeY} rx={6} ry={7 * blink} fill="#14161C" />
        <ellipse cx={172} cy={eyeY} rx={6} ry={7 * blink} fill="#14161C" />
        <path d={brow} stroke="#1B1B22" strokeWidth={5} strokeLinecap="round" fill="none" />
        <path d={mouth} stroke="#7A3E2C" strokeWidth={4.5} strokeLinecap="round" fill="none" />
        {/* phone in hands */}
        {phoneGlow && <ellipse cx={150} cy={330} rx={120} ry={70} fill="url(#pglow)" />}
        <rect x={118} y={300} width={64} height={104} rx={12} fill="#0A0F18" stroke={phoneGlow ?? 'rgba(255,255,255,0.25)'} strokeWidth={3} />
        <path d="M 96 380 Q 112 336 124 330 M 204 380 Q 188 336 176 330" stroke="#E0A47E" strokeWidth={18} strokeLinecap="round" fill="none" />
      </g>
    </svg>
  )
}

// ── Night city skyline (windows flicker) ─────────────────────────────────────
export const Skyline: React.FC<{ width: number; height: number; opacity?: number }> = ({ width, height, opacity = 0.55 }) => {
  const f = useCurrentFrame()
  const blds = Array.from({ length: 16 }, (_, i) => ({ x: i * (width / 16), w: width / 16 - 6, h: height * (0.35 + random(`b${i}`) * 0.6) }))
  return (
    <svg width={width} height={height} style={{ position: 'absolute', bottom: 0, left: 0, opacity }}>
      {blds.map((b, i) => (
        <g key={i}>
          <rect x={b.x} y={height - b.h} width={b.w} height={b.h} fill="#0B1626" />
          {Array.from({ length: Math.floor(b.h / 26) * 3 }, (_, k) => {
            const on = random(`w${i}-${k}-${Math.floor(f / 45)}`) > 0.62
            return <rect key={k} x={b.x + 8 + (k % 3) * (b.w / 3.4)} y={height - b.h + 12 + Math.floor(k / 3) * 26} width={8} height={12}
              fill={on ? '#F5C451' : '#132238'} opacity={on ? 0.7 : 1} />
          })}
        </g>
      ))}
    </svg>
  )
}

// ── Savings counter card ─────────────────────────────────────────────────────
export const SavingsCard: React.FC<{ at: number }> = ({ at }) => {
  const f = useCurrentFrame() - at
  const v = Math.round(interpolate(f, [0, 34], [0, 10000], { ...clamp, easing: Easing.out(Easing.quad) }))
  return (
    <div style={{ padding: '20px 30px', borderRadius: 24, background: 'rgba(13,24,40,0.8)', border: `1.5px solid ${C.green}55`,
      boxShadow: `0 20px 60px -20px ${C.green}55`, opacity: interpolate(f, [0, 8], [0, 1], clamp),
      transform: `translateY(${interpolate(f, [0, 14], [30, 0], { ...clamp, easing: ease })}px)` }}>
      <div style={{ fontFamily: mono, fontSize: 22, letterSpacing: '0.18em', color: C.green }}>SAVINGS</div>
      <div style={{ fontFamily: display, fontWeight: 800, fontSize: 84, color: C.white, lineHeight: 1 }}>${v.toLocaleString('en-US')}</div>
    </div>
  )
}

// ── The big question mark ───────────────────────────────────────────────────
export const QuestionMarks: React.FC = () => {
  const f = useCurrentFrame()
  return (
    <>
      {[0, 1, 2].map((i) => {
        const at = i * 6
        const s = interpolate(f - at, [0, 10, 16], [0, 1.15, 1], { ...clamp, easing: ease })
        const bob = Math.sin((f + i * 20) / 14) * 10
        return (
          <div key={i} style={{ position: 'absolute', left: `${[50, 26, 74][i]}%`, top: `${[14, 24, 22][i]}%`, transform: `translate(-50%, ${bob}px) scale(${s}) rotate(${[0, -14, 12][i]}deg)`,
            fontFamily: display, fontWeight: 800, fontSize: [200, 110, 120][i], color: i ? `${C.cyan}88` : C.cyan, textShadow: `0 0 40px ${C.cyan}66` }}>?</div>
        )
      })}
    </>
  )
}

// ── Notification storm (the noise) ───────────────────────────────────────────
const POSTS = [
  { t: '🚀 $XYZ to the moon!!', c: C.green }, { t: 'SELL EVERYTHING NOW', c: C.red }, { t: 'Trust me, this will 10x', c: C.green },
  { t: 'It’s a bubble. Get out.', c: C.red }, { t: 'Last chance to buy 📈', c: C.green }, { t: 'Crash incoming 📉', c: C.red },
  { t: 'My cousin says buy', c: C.green }, { t: '“Guaranteed” returns', c: C.coral }, { t: 'Don’t miss out!!!', c: C.green },
]
export const NoiseStorm: React.FC<{ w: number; h: number }> = ({ w, h }) => {
  const f = useCurrentFrame()
  return (
    <>
      {POSTS.map((p, i) => {
        const at = 4 + i * 9
        const t = f - at
        if (t < 0) return null
        const x = (random(`nx${i}`) * 0.8 + 0.1) * w - 180
        const y = (random(`ny${i}`) * 0.7 + 0.08) * h
        const s = interpolate(t, [0, 6, 10], [0.5, 1.08, 1], { ...clamp, easing: ease })
        const jitter = Math.sin((f + i * 7) * 1.3) * 3
        return (
          <div key={i} style={{ position: 'absolute', left: x + jitter, top: y, transform: `scale(${s}) rotate(${(random(`nr${i}`) - 0.5) * 10}deg)`,
            display: 'flex', alignItems: 'center', gap: 12, padding: '14px 20px', borderRadius: 18, background: 'rgba(22,26,36,0.92)',
            border: `2px solid ${p.c}88`, boxShadow: '0 14px 30px -8px rgba(0,0,0,0.8)', fontFamily: body, fontWeight: 800, fontSize: 30, color: C.white,
            whiteSpace: 'nowrap' }}>
            <span style={{ width: 34, height: 34, borderRadius: 34, background: `linear-gradient(135deg, ${p.c}, #333)` }} />
            <span>{p.t}<div style={{ fontFamily: mono, fontSize: 16, fontWeight: 500, color: C.muted }}>source: ???</div></span>
          </div>
        )
      })}
    </>
  )
}

// ── The pro's desk: monitors + checklist synced to the narration ───────────
export const ProDesk: React.FC<{ w: number }> = ({ w }) => {
  const f = useCurrentFrame()
  const mon = (i: number) => {
    const d = Array.from({ length: 30 }, (_, k) => `${k ? 'L' : 'M'} ${k * 7} ${60 - Math.sin(k / 3 + i) * 18 - k * (i - 1) * 0.6}`).join(' ')
    const { strokeDasharray, strokeDashoffset } = evolvePath(interpolate(f, [4 + i * 5, 40 + i * 5], [0, 1], clamp), d)
    return (
      <div key={i} style={{ width: w * 0.28, aspectRatio: '1.5', borderRadius: 10, background: '#081120', border: '3px solid #22324A', padding: 8,
        transform: `perspective(800px) rotateY(${[18, 0, -18][i]}deg)`, boxShadow: `0 0 40px ${C.cyan}22` }}>
        <svg viewBox="0 0 210 100" width="100%" height="100%">
          <path d={d} fill="none" stroke={[C.cyan, C.green, C.coral][i]} strokeWidth={3} strokeDasharray={strokeDasharray} strokeDashoffset={strokeDashoffset} />
        </svg>
      </div>
    )
  }
  return <div style={{ display: 'flex', gap: w * 0.02, justifyContent: 'center', alignItems: 'flex-end' }}>{[0, 1, 2].map(mon)}</div>
}

export const Checklist: React.FC<{ items: { t: string; at: number }[]; size?: number; color?: string }> = ({ items, size = 44, color = C.green }) => {
  const f = useCurrentFrame()
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: size * 0.42 }}>
      {items.map((it) => {
        const t = f - it.at
        const tick = evolvePath(interpolate(t, [4, 12], [0, 1], clamp), 'M 6 18 L 15 27 L 32 8')
        return (
          <div key={it.t} style={{ display: 'flex', alignItems: 'center', gap: size * 0.4, opacity: interpolate(t, [0, 6], [0, 1], clamp),
            transform: `translateX(${interpolate(t, [0, 12], [-30, 0], { ...clamp, easing: ease })}px)` }}>
            <svg viewBox="0 0 38 36" width={size} height={size}>
              <rect x={1} y={1} width={36} height={34} rx={10} fill={`${color}22`} stroke={color} strokeWidth={2} />
              <path d="M 6 18 L 15 27 L 32 8" fill="none" stroke={color} strokeWidth={4} strokeLinecap="round" strokeLinejoin="round"
                strokeDasharray={tick.strokeDasharray} strokeDashoffset={tick.strokeDashoffset} />
            </svg>
            <span style={{ fontFamily: display, fontWeight: 800, fontSize: size * 1.05, color: C.white, letterSpacing: '-0.02em' }}>{it.t}</span>
          </div>
        )
      })}
    </div>
  )
}

// ── Act tint wash (red tension, cyan product) ────────────────────────────────
export const Wash: React.FC<{ color: string; strength?: number }> = ({ color, strength = 0.22 }) => (
  <AbsoluteFill style={{ background: `radial-gradient(70% 55% at 50% 45%, ${color}${Math.round(strength * 255).toString(16).padStart(2, '0')}, transparent 75%)` }} />
)

// ── Clock (2 AM) + falling chart for the hot-tip beat ───────────────────────
export const Clock: React.FC<{ size: number; hour?: number }> = ({ size, hour = 2 }) => {
  const f = useCurrentFrame()
  const m = (f * 4) % 360
  return (
    <svg viewBox="0 0 100 100" width={size} height={size}>
      <circle cx={50} cy={50} r={46} fill="#0B1626" stroke={C.coral} strokeWidth={3} />
      {Array.from({ length: 12 }, (_, i) => <line key={i} x1={50} y1={8} x2={50} y2={14} stroke="rgba(255,255,255,0.4)" strokeWidth={2} transform={`rotate(${i * 30} 50 50)`} />)}
      <line x1={50} y1={50} x2={50} y2={28} stroke={C.white} strokeWidth={4} strokeLinecap="round" transform={`rotate(${hour * 30 + m / 12} 50 50)`} />
      <line x1={50} y1={50} x2={50} y2={16} stroke={C.coral} strokeWidth={2.5} strokeLinecap="round" transform={`rotate(${m} 50 50)`} />
    </svg>
  )
}

export const FallingChart: React.FC<{ w: number; h: number; at?: number }> = ({ w, h, at = 30 }) => {
  const f = useCurrentFrame()
  const d = Array.from({ length: 40 }, (_, k) => {
    const y = k < 16 ? 70 - k * 2.2 + Math.sin(k) * 4 : 35 + (k - 16) * 4.2 + Math.sin(k * 1.7) * 5
    return `${k ? 'L' : 'M'} ${k * 10} ${y}`
  }).join(' ')
  const { strokeDasharray, strokeDashoffset } = evolvePath(interpolate(f, [at, at + 50], [0, 1], clamp), d)
  return (
    <svg viewBox="0 0 400 140" width={w} height={h}>
      <path d={d} fill="none" stroke={C.red} strokeWidth={5} strokeLinejoin="round" strokeDasharray={strokeDasharray} strokeDashoffset={strokeDashoffset}
        style={{ filter: `drop-shadow(0 0 10px ${C.red})` }} />
    </svg>
  )
}

// ── Calendar pages flipping (the grind) ─────────────────────────────────────
export const MonthsFlip: React.FC<{ size: number }> = ({ size }) => {
  const f = useCurrentFrame()
  const months = ['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC']
  const i = Math.min(months.length - 1, Math.floor(f / 7))
  return (
    <div style={{ width: size, height: size * 1.1, borderRadius: 22, background: '#F5F8FC', boxShadow: '0 30px 60px -20px rgba(0,0,0,0.8)', overflow: 'hidden' }}>
      <div style={{ height: size * 0.28, background: C.coral, display: 'grid', placeItems: 'center', fontFamily: mono, fontWeight: 700, fontSize: size * 0.16, color: C.white }}>{months[i]}</div>
      <div style={{ display: 'grid', placeItems: 'center', height: size * 0.82, fontFamily: display, fontWeight: 800, fontSize: size * 0.4, color: C.ink }}>{(i * 7 + 3) % 28 + 1}</div>
    </div>
  )
}
