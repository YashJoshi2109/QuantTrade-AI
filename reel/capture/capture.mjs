// Capture real product screens for a reel (dark theme, phone viewport, 3x DPR).
// Uses the frontend's Playwright install:  node reel/capture/capture.mjs [baseUrl] [outDir]
// Default base URL is production; screens are public pages (no sign-in, no user data).
import { createRequire } from 'node:module'
import { mkdirSync } from 'node:fs'
import { execFileSync } from 'node:child_process'
const require = createRequire(new URL('../../frontend/package.json', import.meta.url))
const { chromium } = require('playwright')

const base = process.argv[2] ?? 'https://www.quanttrade.us'
const out = process.argv[3] ?? new URL('../studio/public/reel-01/shots/', import.meta.url).pathname
const SHOTS = [
  ['home', '/'], ['markets', '/markets'], ['research-nvda', '/research?symbol=NVDA'],
  ['backtest', '/backtest'], ['earnings', '/earnings'], ['copilot', '/copilot'],
]
const TALL = 4400                     // tall crops for in-phone scrolling (see fx.tsx maxPan)
const TOP_CROP = { 'research-nvda': 132 } // px removed from the top (status banner)

mkdirSync(out, { recursive: true })
const browser = await chromium.launch()
const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 3, isMobile: true, hasTouch: true, colorScheme: 'dark' })
const page = await ctx.newPage()
for (const [name, path] of SHOTS) {
  await page.goto(base + path, { waitUntil: 'domcontentloaded', timeout: 90_000 })
  await page.waitForTimeout(9_000)    // live data + entrance animations settle
  await page.addStyleTag({ content: 'nextjs-portal{display:none!important}' })
  const full = `${out}/${name}-full.png`
  await page.screenshot({ path: `${out}/${name}.png` })
  await page.screenshot({ path: full, fullPage: true })
  const y = TOP_CROP[name] ?? 0
  execFileSync('ffmpeg', ['-v', 'error', '-y', '-i', full, '-vf', `crop=1170:${TALL}:0:${y}`, `${out}/${name}-tall.png`])
  console.log('captured', name)
}
await browser.close()
