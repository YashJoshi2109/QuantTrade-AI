import { loadFont as loadSyne } from '@remotion/google-fonts/Syne'
import { loadFont as loadInter } from '@remotion/google-fonts/Inter'
import { loadFont as loadMono } from '@remotion/google-fonts/JetBrainsMono'

// Brand fonts (SIL OFL): Syne for display (same as the app's auth headings),
// Inter for captions/body, JetBrains Mono for numbers.
export const display = loadSyne('normal', { weights: ['700', '800'], subsets: ['latin'] }).fontFamily
export const body = loadInter('normal', { weights: ['500', '600', '800', '900'], subsets: ['latin'] }).fontFamily
export const mono = loadMono('normal', { weights: ['500', '700'], subsets: ['latin'] }).fontFamily

export const C = {
  ink: '#04070D',
  navy: '#060B12',
  panel: '#0D1828',
  cyan: '#00D4FF',
  cyanSoft: 'rgba(0, 212, 255, 0.16)',
  coral: '#FF8A70',
  green: '#22E39A',
  red: '#FF5D6C',
  white: '#F5F8FC',
  muted: '#8A9BB3',
}

export const FPS = 30
export const W = 1080
export const H = 1920
/** Safe box for 9:16 social UIs (conservative union of Reels / TikTok / Shorts). */
export const SAFE = { top: 250, bottom: 1440, left: 90, right: 920 }

export const msToFrame = (ms: number) => Math.round((ms / 1000) * FPS)
