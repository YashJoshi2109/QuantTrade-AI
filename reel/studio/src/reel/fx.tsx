import React from 'react'
import { AbsoluteFill, Easing, Img, interpolate, random, staticFile, useCurrentFrame, useVideoConfig } from 'remotion'
import { C, body } from './theme'

/** Deep navy stage: slow-drifting perspective grid + two soft light pools. */
export const Stage: React.FC<{ tint?: string }> = ({ tint = C.cyan }) => {
  const frame = useCurrentFrame()
  const drift = (frame * 0.6) % 80
  return (
    <AbsoluteFill style={{ background: `radial-gradient(120% 70% at 50% 8%, #0E1E33 0%, ${C.navy} 45%, ${C.ink} 100%)` }}>
      <AbsoluteFill style={{ perspective: 900, overflow: 'hidden' }}>
        <div
          style={{
            position: 'absolute', left: '-50%', right: '-50%', top: '52%', height: '120%',
            transform: `rotateX(72deg) translateY(${drift}px)`,
            transformOrigin: 'top',
            backgroundImage: `linear-gradient(${tint}22 1px, transparent 1px), linear-gradient(90deg, ${tint}22 1px, transparent 1px)`,
            backgroundSize: '80px 80px',
            maskImage: 'linear-gradient(to bottom, black 0%, transparent 70%)',
          }}
        />
      </AbsoluteFill>
      <AbsoluteFill
        style={{
          background: `radial-gradient(40% 30% at ${30 + 10 * Math.sin(frame / 90)}% 30%, ${tint}26, transparent 70%),
                       radial-gradient(35% 25% at ${70 - 8 * Math.cos(frame / 110)}% 75%, ${C.coral}18, transparent 70%)`,
        }}
      />
    </AbsoluteFill>
  )
}

/** Film grain (per-frame noise texture) + vignette: the "cinematic" layer on top of everything. */
export const FilmLook: React.FC = () => {
  const frame = useCurrentFrame()
  const ox = Math.floor(random(`gx${frame}`) * 200)
  const oy = Math.floor(random(`gy${frame}`) * 200)
  return (
    <AbsoluteFill style={{ pointerEvents: 'none' }}>
      <svg width="100%" height="100%" style={{ position: 'absolute', inset: 0, opacity: 0.09, mixBlendMode: 'overlay' }}>
        <filter id="grain" x="0" y="0">
          <feTurbulence type="fractalNoise" baseFrequency="0.9" numOctaves="2" seed={frame % 60} stitchTiles="stitch" />
          <feColorMatrix type="saturate" values="0" />
        </filter>
        <rect x={-ox} y={-oy} width="130%" height="130%" filter="url(#grain)" />
      </svg>
      <AbsoluteFill style={{ background: 'radial-gradient(ellipse 85% 70% at 50% 45%, transparent 55%, rgba(0,0,0,0.62) 100%)' }} />
    </AbsoluteFill>
  )
}

/** Diagonal light sweep across the frame between `from` and `from + dur` frames. */
export const LightSweep: React.FC<{ from: number; dur?: number; color?: string }> = ({ from, dur = 18, color = '#ffffff' }) => {
  const frame = useCurrentFrame()
  const p = interpolate(frame, [from, from + dur], [-0.4, 1.4], { extrapolateLeft: 'clamp', extrapolateRight: 'clamp', easing: Easing.inOut(Easing.cubic) })
  const visible = frame >= from && frame <= from + dur
  if (!visible) return null
  return (
    <AbsoluteFill style={{ pointerEvents: 'none', mixBlendMode: 'screen' }}>
      <div
        style={{
          position: 'absolute', top: '-20%', bottom: '-20%', width: 260, left: `${p * 100}%`,
          transform: 'rotate(18deg)', filter: 'blur(28px)',
          background: `linear-gradient(90deg, transparent, ${color}55, transparent)`,
        }}
      />
    </AbsoluteFill>
  )
}

/** White flash that decays (used on hard cuts / impacts). */
export const Flash: React.FC<{ at: number; dur?: number; strength?: number }> = ({ at, dur = 10, strength = 0.85 }) => {
  const frame = useCurrentFrame()
  const o = interpolate(frame, [at, at + 1, at + dur], [0, strength, 0], { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' })
  return o > 0 ? <AbsoluteFill style={{ background: '#fff', opacity: o, pointerEvents: 'none' }} /> : null
}

/** iPhone-style frame with a screenshot that slowly scrolls (Ken Burns). */
export const Phone: React.FC<{
  src: string; width?: number; scroll?: number; enterFrame?: number; glow?: string
}> = ({ src, width = 460, scroll = 0, enterFrame = 0, glow = C.cyan }) => {
  const frame = useCurrentFrame()
  const { fps } = useVideoConfig()
  const t = Math.max(0, frame - enterFrame)
  const rise = interpolate(t, [0, 0.7 * fps], [140, 0], { extrapolateRight: 'clamp', easing: Easing.out(Easing.cubic) })
  const tilt = interpolate(t, [0, 0.9 * fps], [14, 0], { extrapolateRight: 'clamp', easing: Easing.out(Easing.cubic) })
  const appear = interpolate(t, [0, 0.35 * fps], [0, 1], { extrapolateRight: 'clamp' })
  const height = Math.round(width * (2532 / 1170))
  const bezel = 14
  // never scroll past the screenshot: tall shots are 1170x4400, i.e. 4400/1170 of the width
  const maxPan = Math.max(0, Math.round(width * (4400 / 1170)) - height)
  const pan = interpolate(t, [0.6 * fps, 6 * fps], [0, Math.min(scroll, maxPan)], { extrapolateLeft: 'clamp', extrapolateRight: 'clamp', easing: Easing.inOut(Easing.quad) })
  return (
    <div
      style={{
        width: width + bezel * 2, height: height + bezel * 2, borderRadius: 64, padding: bezel,
        background: 'linear-gradient(145deg, #2A3445, #0B1018 45%, #1C2533)',
        boxShadow: `0 0 0 1.5px rgba(255,255,255,0.10), 0 40px 120px -30px ${glow}66, 0 60px 160px -40px rgba(0,0,0,0.9)`,
        transform: `perspective(1600px) translateY(${rise}px) rotateX(${tilt}deg)`,
        opacity: appear,
      }}
    >
      <div style={{ width, height, borderRadius: 50, overflow: 'hidden', position: 'relative', background: '#000' }}>
        <Img src={staticFile(src)} style={{ width, position: 'absolute', top: -pan }} />
        <div style={{ position: 'absolute', top: 14, left: '50%', width: 118, height: 34, marginLeft: -59, borderRadius: 20, background: '#000' }} />
        <div style={{ position: 'absolute', inset: 0, background: 'linear-gradient(160deg, rgba(255,255,255,0.10), transparent 35%)', pointerEvents: 'none' }} />
      </div>
    </div>
  )
}

/** Floating glass chip that pops in at `at` (frames, relative to the scene). */
export const Chip: React.FC<{ at: number; x: number; y: number; children: React.ReactNode; accent?: string; dot?: boolean }> = ({
  at, x, y, children, accent = C.cyan, dot,
}) => {
  const frame = useCurrentFrame()
  const t = frame - at
  const s = interpolate(t, [0, 7, 12], [0.6, 1.06, 1], { extrapolateLeft: 'clamp', extrapolateRight: 'clamp', easing: Easing.out(Easing.back(1.6)) })
  const o = interpolate(t, [0, 6], [0, 1], { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' })
  const bob = Math.sin((frame + at * 7) / 22) * 6
  if (t < 0) return null
  return (
    <div
      style={{
        position: 'absolute', left: x, top: y + bob, transform: `scale(${s})`, opacity: o, transformOrigin: 'left center',
        display: 'flex', alignItems: 'center', gap: 12, padding: '16px 24px', borderRadius: 22,
        background: 'rgba(13, 24, 40, 0.72)', backdropFilter: 'blur(18px)',
        border: `1.5px solid ${accent}55`, boxShadow: `0 16px 40px -12px rgba(0,0,0,0.8), inset 0 1px 0 rgba(255,255,255,0.08)`,
        fontFamily: body, fontWeight: 700, fontSize: 30, color: C.white, whiteSpace: 'nowrap',
      }}
    >
      {dot && <span style={{ width: 12, height: 12, borderRadius: 12, background: accent, boxShadow: `0 0 16px ${accent}` }} />}
      {children}
    </div>
  )
}
