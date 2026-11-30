/**
 * Reel 02 · "Sam's first move" — a story reel, fully illustrated (no screenshots).
 * One component renders both formats: 1080x1920 (Reels/TikTok/Shorts) and
 * 1920x1080 (YouTube/LinkedIn/site). Scene timing comes from the voiceover.
 */
import React, { useMemo } from 'react'
import { Audio } from '@remotion/media'
import { createTikTokStyleCaptions, type Caption } from '@remotion/captions'
import { AbsoluteFill, Easing, Img, Sequence, interpolate, staticFile, useCurrentFrame, useVideoConfig } from 'remotion'
import captionsJson from '../../public/reel-02/captions.json'
import segmentsJson from '../../public/reel-02/segments.json'
import { Flash, FilmLook, LightSweep, Stage } from '../reel/fx'
import { C, body, display, mono, msToFrame } from '../reel/theme'
import { AlertsUI, BacktestUI, CalendarUI, CompareUI, CopilotUI, Laptop, MarketsUI, PhoneFrame, ResearchUI } from './ui'
import { Checklist, Clock, FallingChart, MonthsFlip, NoiseStorm, ProDesk, QuestionMarks, SavingsCard, Sam, Skyline, Wash, useWide } from './story'

const captions = captionsJson as Caption[]
const segs = segmentsJson.segments as { id: string; scene: string; startMs: number; endMs: number }[]
export const TAIL_MS = 2200
export const reel02Duration = msToFrame(segmentsJson.durationMs + TAIL_MS)
const clamp = { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' } as const
const ease = Easing.out(Easing.cubic)

function win(scene: string, pre = 6) {
  const i = segs.findIndex((s) => s.scene === scene)
  const from = Math.max(0, msToFrame(segs[i].startMs) - (i === 0 ? 0 : pre))
  const to = segs[i + 1] ? msToFrame(segs[i + 1].startMs) - pre : reel02Duration
  return { from, durationInFrames: to - from }
}
const at = (scene: string) => msToFrame(segs.find((s) => s.scene === scene)!.startMs)

/** Safe boxes: vertical = social UI-safe; wide = 5% title-safe. */
const useBox = () => {
  const wide = useWide()
  return wide ? { wide, W: 1920, H: 1080, top: 70, bottom: 1010, left: 96, right: 1824 } : { wide, W: 1080, H: 1920, top: 250, bottom: 1440, left: 90, right: 920 }
}

// ── captions ─────────────────────────────────────────────────────────────────
const Captions2: React.FC = () => {
  const frame = useCurrentFrame()
  const { fps } = useVideoConfig()
  const b = useBox()
  const ms = (frame / fps) * 1000
  const { pages } = useMemo(() => createTikTokStyleCaptions({ captions, combineTokensWithinMilliseconds: 800 }), [])
  if (ms >= segs[segs.length - 1].startMs - 150) return null          // end card shows the line as type
  const page = pages.find((p) => ms >= p.startMs && ms < p.startMs + p.durationMs + 120)
  if (!page) return null
  const pop = interpolate(ms - page.startMs, [0, 90, 160], [0.86, 1.04, 1], { extrapolateRight: 'clamp', easing: ease })
  const box = b.wide ? { left: 130, right: 680, top: 870, height: 140, size: 54 } : { left: b.left, right: 1080 - b.right, top: b.bottom - 210, height: 190, size: 64 }
  return (
    <div style={{ position: 'absolute', left: box.left, right: box.right, top: box.top, height: box.height, display: 'flex', alignItems: 'center', justifyContent: 'center', textAlign: 'center' }}>
      <div style={{ transform: `scale(${pop})`, fontFamily: body, fontWeight: 900, fontSize: box.size, lineHeight: 1.1, textTransform: 'uppercase',
        letterSpacing: '-0.02em', color: C.white, textShadow: '0 6px 24px rgba(0,0,0,0.85), 0 2px 4px rgba(0,0,0,0.9)' }}>
        {page.tokens.map((tk) => (
          <span key={tk.fromMs} style={{ whiteSpace: 'pre-wrap', color: ms >= tk.fromMs && ms < tk.toMs ? C.cyan : ms >= tk.fromMs ? C.white : 'rgba(245,248,252,0.55)' }}>{tk.text}</span>
        ))}
      </div>
    </div>
  )
}

const Kicker: React.FC<{ children: React.ReactNode; color?: string }> = ({ children, color = C.cyan }) => {
  const f = useCurrentFrame()
  const b = useBox()
  const w = interpolate(f, [4, 20], [0, 1], { ...clamp, easing: ease })
  return (
    <div style={{ position: 'absolute', top: b.top + 4, left: 0, right: 0, display: 'flex', justifyContent: 'center' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 16, fontFamily: mono, fontWeight: 700, fontSize: 30, letterSpacing: '0.24em', color, opacity: w }}>
        <span style={{ height: 2, width: 70 * w, background: color }} />{children}<span style={{ height: 2, width: 70 * w, background: color }} />
      </div>
    </div>
  )
}

const Enter: React.FC<{ delay?: number; children: React.ReactNode; style?: React.CSSProperties; from?: number }> = ({ delay = 0, children, style, from = 60 }) => {
  const f = useCurrentFrame() - delay
  return (
    <div style={{ ...style, opacity: interpolate(f, [0, 10], [0, 1], clamp), transform: `translateY(${interpolate(f, [0, 16], [from, 0], { ...clamp, easing: ease })}px)` }}>
      {children}
    </div>
  )
}

// ── Act 1 ────────────────────────────────────────────────────────────────────
const Intro: React.FC = () => {
  const b = useBox()
  const f = useCurrentFrame()
  return (
    <AbsoluteFill>
      <Skyline width={b.W} height={b.wide ? 420 : 640} />
      <div style={{ position: 'absolute', left: b.wide ? 1340 : 340, bottom: b.wide ? 40 : 700, transform: `scale(${interpolate(f, [0, 120], [1.04, 1], clamp)})` }}>
        <Enter from={120}><Sam size={b.wide ? 420 : 400} mood="neutral" /></Enter>
      </div>
      <div style={{ position: 'absolute', left: b.wide ? 160 : b.left + 20, top: b.wide ? 200 : 290 }}>
        <Enter delay={4}><div style={{ fontFamily: display, fontWeight: 800, fontSize: b.wide ? 150 : 110, color: C.white, letterSpacing: '-0.04em' }}>This is <span style={{ color: C.cyan }}>Sam.</span></div></Enter>
        <div style={{ marginTop: 24 }}><SavingsCard at={30} /></div>
      </div>
    </AbsoluteFill>
  )
}

const Question: React.FC = () => {
  const b = useBox()
  return (
    <AbsoluteFill>
      <Skyline width={b.W} height={b.wide ? 420 : 640} opacity={0.35} />
      <QuestionMarks />
      <div style={{ position: 'absolute', left: b.wide ? 1340 : '50%', bottom: b.wide ? 40 : 700, transform: b.wide ? undefined : 'translateX(-50%)' }}>
        <Sam size={b.wide ? 400 : 420} mood="worried" lookUp />
      </div>
    </AbsoluteFill>
  )
}

const Noise: React.FC = () => {
  const b = useBox()
  const f = useCurrentFrame()
  const shake = Math.sin(f * 1.9) * Math.min(6, f / 20)
  return (
    <AbsoluteFill style={{ transform: `translateX(${shake}px)` }}>
      <Wash color={C.red} strength={0.25} />
      <div style={{ position: 'absolute', left: b.wide ? 1380 : '50%', bottom: b.wide ? 30 : 640, transform: b.wide ? undefined : 'translateX(-50%)' }}>
        <Sam size={b.wide ? 360 : 380} mood="worried" phoneGlow={C.red} />
      </div>
      <div style={{ position: 'absolute', left: b.left, top: b.top, width: (b.wide ? 1200 : b.right - b.left), height: (b.wide ? 700 : 760) }}>
        <NoiseStorm w={b.wide ? 1200 : b.right - b.left} h={b.wide ? 700 : 760} />
      </div>
    </AbsoluteFill>
  )
}

const Pros: React.FC = () => {
  const b = useBox()
  const s4 = segs.find((s) => s.scene === 'pros')!
  const words = captions.filter((c) => c.startMs >= s4.startMs && c.endMs <= s4.endMs + 50)
  const cue = (w: string) => { const c = words.find((x) => x.text.trim().toLowerCase().startsWith(w)); return c ? msToFrame(c.startMs - s4.startMs) + 6 : 30 }
  return (
    <AbsoluteFill>
      <Wash color={C.cyan} strength={0.12} />
      <Kicker>HOW THE PROS DO IT</Kicker>
      <Enter delay={2} style={{ position: 'absolute', left: 0, right: 0, top: b.wide ? 130 : 330, textAlign: 'center', fontFamily: display, fontWeight: 800,
        fontSize: b.wide ? 84 : 66, color: C.white, letterSpacing: '-0.03em' }}>The pros don&apos;t <span style={{ color: C.coral }}>guess.</span></Enter>
      <div style={{ position: 'absolute', left: b.wide ? 210 : 20, width: b.wide ? 1500 : 1040, top: b.wide ? 270 : 470 }}>
        <ProDesk w={b.wide ? 1500 : 1040} />
      </div>
      <div style={{ position: 'absolute', left: b.wide ? 1160 : b.left + 40, top: b.wide ? 640 : 860 }}>
        <Checklist size={b.wide ? 44 : 52} items={[{ t: 'Read the filings', at: cue('filings') }, { t: 'Check the numbers', at: cue('numbers') }, { t: 'Test every idea', at: cue('idea') }]} />
      </div>
    </AbsoluteFill>
  )
}

const Turn: React.FC = () => {
  const b = useBox()
  const f = useCurrentFrame()
  return (
    <AbsoluteFill>
      <Flash at={6} dur={12} />
      <LightSweep from={8} dur={20} color={C.cyan} />
      <Wash color={C.cyan} strength={0.3} />
      <div style={{ position: 'absolute', left: 0, right: 0, top: b.wide ? 130 : 330, display: 'flex', justifyContent: 'center' }}>
        <Img src={staticFile('reel-01/logo.png')} style={{ width: b.wide ? 520 : 560, transform: `scale(${interpolate(f, [4, 26], [0.6, 1], { ...clamp, easing: Easing.out(Easing.back(1.4)) })})`,
          filter: `drop-shadow(0 0 50px ${C.cyan})` }} />
      </div>
      <Enter delay={14} style={{ position: 'absolute', left: 0, right: 0, top: b.wide ? 500 : 740, textAlign: 'center' }}>
        <span style={{ fontFamily: display, fontWeight: 800, fontSize: b.wide ? 110 : 76, color: C.white, whiteSpace: 'nowrap' }}>QuantTrade<span style={{ color: C.cyan }}> AI</span></span>
      </Enter>
      <div style={{ position: 'absolute', right: b.wide ? 140 : 380, bottom: b.wide ? 20 : 700, transform: `scale(${b.wide ? 0.8 : 0.7})`, transformOrigin: 'bottom center' }}>
        <Sam size={360} mood="curious" phoneGlow={C.cyan} />
      </div>
    </AbsoluteFill>
  )
}

const Grind: React.FC = () => {
  const b = useBox()
  return (
    <AbsoluteFill>
      <Skyline width={b.W} height={b.wide ? 420 : 640} opacity={0.5} />
      <Enter style={{ position: 'absolute', left: b.wide ? 300 : 560, top: b.wide ? 160 : 300 }}><MonthsFlip size={b.wide ? 320 : 260} /></Enter>
      <Enter delay={6} style={{ position: 'absolute', left: b.wide ? 720 : 200, top: b.wide ? 230 : 340 }}><Clock size={b.wide ? 220 : 200} hour={11} /></Enter>
      <div style={{ position: 'absolute', left: b.wide ? 1340 : '50%', bottom: b.wide ? 40 : 700, transform: b.wide ? undefined : 'translateX(-50%)' }}>
        <Sam size={b.wide ? 400 : 380} mood="neutral" />
      </div>
    </AbsoluteFill>
  )
}

const Tip: React.FC = () => {
  const b = useBox()
  const f = useCurrentFrame()
  return (
    <AbsoluteFill>
      <Wash color={C.red} strength={interpolate(f, [30, 70], [0.1, 0.32], clamp)} />
      <Enter style={{ position: 'absolute', left: b.wide ? 140 : b.left + 10, top: b.wide ? 120 : 300 }}><Clock size={b.wide ? 220 : 220} hour={2} /></Enter>
      <Enter delay={4} style={{ position: 'absolute', left: b.wide ? 400 : b.left + 250, top: b.wide ? 150 : 340, fontFamily: mono, fontWeight: 700,
        fontSize: b.wide ? 64 : 58, color: C.coral }}>2:00 AM</Enter>
      <div style={{ position: 'absolute', left: b.wide ? 140 : b.left, top: b.wide ? 380 : 520 }}>
        <FallingChart w={b.wide ? 1160 : b.right - b.left} h={b.wide ? 380 : 300} at={40} />
      </div>
      <Enter delay={60} style={{ position: 'absolute', left: b.wide ? 860 : 560, top: b.wide ? 220 : 470, fontFamily: display, fontWeight: 800,
        fontSize: b.wide ? 80 : 70, color: C.red, transform: 'rotate(-6deg)' }}>FRIDAY.</Enter>
      <div style={{ position: 'absolute', left: b.wide ? 1480 : '50%', bottom: b.wide ? 30 : 640, transform: b.wide ? undefined : 'translateX(-50%)' }}>
        <Sam size={b.wide ? 300 : 340} mood="worried" phoneGlow={C.red} />
      </div>
    </AbsoluteFill>
  )
}

const Calm: React.FC = () => {
  const b = useBox()
  const f = useCurrentFrame()
  const word = (t: string, d: number, c: string, strike = false) => (
    <Enter delay={d} from={40}>
      <span style={{ fontFamily: display, fontWeight: 800, fontSize: b.wide ? 110 : 92, letterSpacing: '-0.03em', color: c, position: 'relative' }}>
        {t}
        {strike && <span style={{ position: 'absolute', left: -6, right: -6, top: '52%', height: 8, background: C.red, transformOrigin: 'left',
          transform: `scaleX(${interpolate(f, [d + 10, d + 20], [0, 1], clamp)})` }} />}
      </span>
    </Enter>
  )
  return (
    <AbsoluteFill style={{ justifyContent: 'center', alignItems: 'center' }}>
      <Wash color={C.cyan} strength={0.16} />
      <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: b.wide ? 10 : 18, marginTop: b.wide ? -80 : -260 }}>
        {word('No hype.', 2, C.muted, true)}
        {word('No hot tips.', 16, C.muted, true)}
        {word('Just research.', 32, C.cyan)}
      </div>
    </AbsoluteFill>
  )
}

// ── Act 2: product (laptop + phone, illustrated UI) ─────────────────────────
const Product: React.FC<{ kicker: string; ui: React.FC<{ compact: boolean }>; accent?: string; chips: string[] }> = ({ kicker, ui: UI, accent = C.cyan, chips }) => {
  const b = useBox()
  const f = useCurrentFrame()
  const chipEl = (t: string, i: number) => (
    <Enter key={t} delay={18 + i * 9} from={30}>
      <div style={{ display: 'inline-flex', alignItems: 'center', gap: 12, padding: '14px 22px', borderRadius: 20, background: 'rgba(13,24,40,0.8)',
        border: `1.5px solid ${accent}66`, fontFamily: body, fontWeight: 700, fontSize: b.wide ? 30 : 28, color: C.white,
        transform: `translateY(${Math.sin((f + i * 30) / 22) * 5}px)` }}>
        <span style={{ width: 11, height: 11, borderRadius: 11, background: accent, boxShadow: `0 0 14px ${accent}` }} />{t}
      </div>
    </Enter>
  )
  if (b.wide) {
    return (
      <AbsoluteFill>
        <Kicker color={accent}>{kicker}</Kicker>
        <Enter style={{ position: 'absolute', left: 130, top: 170 }}><Laptop width={1080} glow={accent}><UI compact={false} /></Laptop></Enter>
        <Enter delay={8} style={{ position: 'absolute', left: 1340, top: 190 }}><PhoneFrame width={300} glow={accent}><UI compact /></PhoneFrame></Enter>
        <div style={{ position: 'absolute', left: 1340, top: 880, display: 'flex', flexDirection: 'column', gap: 12 }}>{chips.map(chipEl)}</div>
      </AbsoluteFill>
    )
  }
  return (
    <AbsoluteFill>
      <Kicker color={accent}>{kicker}</Kicker>
      <Enter style={{ position: 'absolute', left: 60, top: 330 }}><Laptop width={700} glow={accent}><UI compact={false} /></Laptop></Enter>
      <Enter delay={8} style={{ position: 'absolute', left: 640, top: 560 }}><PhoneFrame width={260} glow={accent}><UI compact /></PhoneFrame></Enter>
      <div style={{ position: 'absolute', left: b.left, top: 860, display: 'flex', flexDirection: 'column', gap: 14, alignItems: 'flex-start' }}>
        {chips.map(chipEl)}
      </div>
    </AbsoluteFill>
  )
}

// ── Act 3 ────────────────────────────────────────────────────────────────────
const Resolve: React.FC = () => {
  const b = useBox()
  return (
    <AbsoluteFill>
      <Wash color={C.green} strength={0.14} />
      <Skyline width={b.W} height={b.wide ? 360 : 560} opacity={0.4} />
      <div style={{ position: 'absolute', left: b.wide ? 1340 : '50%', bottom: b.wide ? 30 : 700, transform: b.wide ? undefined : 'translateX(-50%)' }}>
        <Sam size={b.wide ? 400 : 400} mood="calm" phoneGlow={C.cyan} />
      </div>
      <div style={{ position: 'absolute', left: b.wide ? 200 : b.left + 30, top: b.wide ? 260 : 300 }}>
        <Checklist size={b.wide ? 56 : 50} color={C.cyan} items={[{ t: 'His research', at: 8 }, { t: 'His numbers', at: 20 }, { t: 'His decision', at: 32 }]} />
      </div>
    </AbsoluteFill>
  )
}

const EndCard: React.FC = () => {
  const b = useBox()
  const f = useCurrentFrame()
  const line = (d: number) => ({ opacity: interpolate(f, [d, d + 10], [0, 1], clamp), transform: `translateY(${interpolate(f, [d, d + 14], [30, 0], { ...clamp, easing: ease })}px)` })
  return (
    <AbsoluteFill style={{ alignItems: 'center' }}>
      <Flash at={2} dur={10} strength={0.5} />
      <Img src={staticFile('reel-01/logo.png')} style={{ position: 'absolute', top: b.wide ? 70 : 300, width: b.wide ? 380 : 460, filter: `drop-shadow(0 0 40px ${C.cyan})`, ...line(2) }} />
      <div style={{ position: 'absolute', top: b.wide ? 330 : 590, left: b.left, right: b.W - b.right, textAlign: 'center', fontFamily: display, fontWeight: 800,
        fontSize: b.wide ? 86 : 68, lineHeight: 1.04, letterSpacing: '-0.03em' }}>
        <div style={{ color: C.white, ...line(8) }}>Hedge-fund-grade research.</div>
        <div style={{ color: C.cyan, marginTop: 14, textShadow: `0 0 40px ${C.cyan}55`, ...line(20) }}>In your pocket.</div>
      </div>
      <div style={{ position: 'absolute', top: b.wide ? 620 : 900, display: 'flex', gap: 18, ...line(32) }}>
        <span style={{ fontFamily: mono, fontWeight: 700, fontSize: 40, color: C.ink, background: C.cyan, padding: '16px 34px', borderRadius: 999, boxShadow: `0 0 50px ${C.cyan}77` }}>quanttrade.us</span>
        <span style={{ fontFamily: body, fontWeight: 700, fontSize: 32, color: C.white, border: '2px solid rgba(255,255,255,0.25)', padding: '18px 28px', borderRadius: 999 }}>Free to start</span>
      </div>
      <div style={{ position: 'absolute', top: b.wide ? 980 : b.bottom - 70, left: b.left, right: b.W - b.right, textAlign: 'center', fontFamily: body, fontWeight: 500,
        fontSize: 24, color: C.muted, ...line(38) }}>
        Sam is a fictional character. Not investment advice. For research and education only.
      </div>
    </AbsoluteFill>
  )
}

export const Reel02: React.FC = () => (
  <AbsoluteFill style={{ background: C.ink }}>
    <Stage />
    <Sequence {...win('intro')} name="Intro"><Intro /></Sequence>
    <Sequence {...win('question')} name="Question"><Question /></Sequence>
    <Sequence {...win('grind')} name="Grind"><Grind /></Sequence>
    <Sequence {...win('noise')} name="Noise"><Noise /></Sequence>
    <Sequence {...win('tip')} name="Hot tip"><Tip /></Sequence>
    <Sequence {...win('pros')} name="Pros"><Pros /></Sequence>
    <Sequence {...win('turn')} name="Turn"><Turn /></Sequence>
    <Sequence {...win('copilot')} name="Copilot"><Product kicker="AI COPILOT" ui={CopilotUI} chips={['Answers with sources', 'Any US stock']} /></Sequence>
    <Sequence {...win('research')} name="Research"><Product kicker="RESEARCH" ui={ResearchUI} chips={['Filings & earnings', 'Plain English']} /></Sequence>
    <Sequence {...win('compare')} name="Compare"><Product kicker="COMPARE" ui={CompareUI} chips={['Side by side', 'Growth · margins · debt']} /></Sequence>
    <Sequence {...win('markets')} name="Markets"><Product kicker="MARKET INTELLIGENCE" ui={MarketsUI} accent={C.green} chips={['Rates · risk · sectors', 'Live']} /></Sequence>
    <Sequence {...win('calendar')} name="Calendar"><Product kicker="EARNINGS & DIVIDENDS" ui={CalendarUI} accent={C.green} chips={['Earnings dates', 'Ex-dividend dates']} /></Sequence>
    <Sequence {...win('alerts')} name="Alerts"><Product kicker="ALERTS" ui={AlertsUI} chips={['Price alerts', 'Filings & earnings']} /></Sequence>
    <Sequence {...win('backtest')} name="Backtest"><Product kicker="BACKTESTER" ui={BacktestUI} accent={C.coral} chips={['Years of history', 'Hypothetical results']} /></Sequence>
    <Sequence {...win('calm')} name="Calm"><Calm /></Sequence>
    <Sequence {...win('resolve')} name="Resolve"><Resolve /></Sequence>
    <Sequence {...win('endcard')} name="End card"><EndCard /></Sequence>
    <Captions2 />
    <FilmLook />
    <Audio src={staticFile('reel-02/music.wav')} volume={0.55} />
    <Audio src={staticFile('reel-02/sfx.wav')} volume={0.7} />
    <Audio src={staticFile('reel-02/voice.wav')} volume={1} />
  </AbsoluteFill>
)
export { at }
