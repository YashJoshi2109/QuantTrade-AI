/**
 * Semantic text tones that read on both themes. The *-400 shades used to be
 * applied unconditionally; they are designed for dark surfaces and drop to
 * 1.7-1.9:1 on white. Light mode uses the 700 shade (>= 4.5:1 on white),
 * dark mode keeps the original 400 shade. Shared by desktop and mobile.
 */
export const TONE_TEXT = {
  positive: 'text-emerald-700 dark:text-emerald-400',
  negative: 'text-red-600 dark:text-red-400',
  caution: 'text-amber-700 dark:text-amber-400',
  info: 'text-cyan-700 dark:text-cyan-400',
  accent: 'text-violet-700 dark:text-violet-300',
} as const

export type Tone = keyof typeof TONE_TEXT
