import React, { useMemo } from 'react'
import { createTikTokStyleCaptions } from '@remotion/captions'
import { AbsoluteFill, Easing, interpolate, useCurrentFrame, useVideoConfig } from 'remotion'
import { captions, seg } from './data'
import { C, SAFE, body } from './theme'

/**
 * Word-by-word captions synced to the voiceover (timestamps from the TTS).
 * Short pages (≈3–4 words), active word in cyan, sitting low inside the safe box.
 */
export const Captions: React.FC = () => {
  const frame = useCurrentFrame()
  const { fps } = useVideoConfig()
  const ms = (frame / fps) * 1000
  const { pages } = useMemo(
    () => createTikTokStyleCaptions({ captions, combineTokensWithinMilliseconds: 820 }),
    [],
  )
  // The end card shows the closing line as type, so captions stop there.
  if (ms >= seg('close').startMs - 150) return null
  const page = pages.find((p) => ms >= p.startMs && ms < p.startMs + p.durationMs + 120)
  if (!page) return null
  const inT = ms - page.startMs
  const pop = interpolate(inT, [0, 90, 160], [0.86, 1.04, 1], { extrapolateRight: 'clamp', easing: Easing.out(Easing.cubic) })
  return (
    <AbsoluteFill style={{ pointerEvents: 'none' }}>
      <div
        style={{
          position: 'absolute', left: SAFE.left, right: 1080 - SAFE.right, top: SAFE.bottom - 210, height: 190,
          display: 'flex', alignItems: 'center', justifyContent: 'center', textAlign: 'center',
        }}
      >
        <div
          style={{
            transform: `scale(${pop})`, fontFamily: body, fontWeight: 900, fontSize: 64, lineHeight: 1.1, maxWidth: SAFE.right - SAFE.left,
            letterSpacing: '-0.02em', color: C.white, textTransform: 'uppercase',
            textShadow: '0 6px 24px rgba(0,0,0,0.85), 0 2px 4px rgba(0,0,0,0.9)',
          }}
        >
          {page.tokens.map((tk) => {
            const active = ms >= tk.fromMs && ms < tk.toMs
            const said = ms >= tk.fromMs
            return (
              <span key={tk.fromMs} style={{ color: active ? C.cyan : said ? C.white : 'rgba(245,248,252,0.55)', whiteSpace: 'pre-wrap' }}>
                {tk.text}
              </span>
            )
          })}
        </div>
      </div>
    </AbsoluteFill>
  )
}
