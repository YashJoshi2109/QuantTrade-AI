import type { Caption } from '@remotion/captions'
import captionsJson from '../../public/reel-01/captions.json'
import segmentsJson from '../../public/reel-01/segments.json'
import { msToFrame } from './theme'

export interface Segment { id: string; scene: string; text: string; startMs: number; endMs: number }

export const captions = captionsJson as Caption[]
export const segments = segmentsJson.segments as Segment[]
/** End card holds this long after the last word (matches make_score.py TAIL_S). */
export const TAIL_MS = 2200
export const durationInFrames = msToFrame(segmentsJson.durationMs + TAIL_MS)

export const seg = (id: string) => {
  const s = segments.find((x) => x.id === id)
  if (!s) throw new Error(`segment ${id} missing`)
  return s
}
/** Frame where a scene starts (a few frames before its narration) and how long it lasts. */
export function sceneWindow(id: string, preRollFrames = 6) {
  const i = segments.findIndex((x) => x.id === id)
  const from = Math.max(0, msToFrame(segments[i].startMs) - preRollFrames)
  const next = segments[i + 1]
  const to = next ? msToFrame(next.startMs) - preRollFrames : durationInFrames
  return { from, durationInFrames: to - from }
}
