# Live site audit: https://www.quanttrade.us (as seen 2 Dec 2026)

Method: curl of raw HTML (meta/JSON-LD/SSR text), Playwright headless Chromium crawl of 58 routes at 1440x900 and iPhone 14 emulation (first pass 10:17-10:27 UTC) plus a 35-route desktop re-crawl and recovered-state screenshots (13:23-13:30 UTC), direct API probes, WebSearch for indexing/mentions, and a comparison with `/home/user/QuantTrade-AI/README.md` (lines 1-150). No accounts were created and no forms were submitted. Screenshot folders (absolute):
- `/tmp/claude-0/-home-user-QuantTrade-AI/8554260d-30d6-598d-94e4-2b700f0a50ee/scratchpad/shots/` (58 routes, `<slug>__desktop.png`, `<slug>__desktop_full.png`, `<slug>__mobile.png`; captured during the outage window)
- `/tmp/claude-0/-home-user-QuantTrade-AI/8554260d-30d6-598d-94e4-2b700f0a50ee/scratchpad/shots_flows/` (auth, pricing, guest-gating, 502 pages, mobile scroll)
- `/tmp/claude-0/-home-user-QuantTrade-AI/8554260d-30d6-598d-94e4-2b700f0a50ee/scratchpad/shots_recovered/` (same pages after the backend was redeployed)
- Logs: `.../scratchpad/flows.log`, `.../scratchpad/crawl2_results.jsonl`, raw HTML in `.../scratchpad/fetched/`

Important context: the site was observed in two states. **Window A (10:17-10:27 UTC):** backend build `7cb55a82ac66` reported `PostgreSQL: not_configured — DATABASE_URL is not set`; every database-backed API call returned 503, all 747 stock pages returned a bare 500, and Cloudflare served 502 "Host Error" pages for `/pricing` and `/copilot`. **Window B (13:23 UTC):** build `ff5b18c11f97`, "Up 2h 43m" (i.e. redeployed ~10:40 UTC), Postgres OK, all routes 200. Both states are reported below because a first-time visitor during a window like A sees a broken product.

## Q1. In 5 seconds on the homepage, can a visitor tell who this is for, what it does, and why it beats TradingView/Koyfin/ChatGPT?

### Takeaway
No. The homepage is a logged-out copy of the app dashboard, not a landing page: the only positioning copy is a 12px blue eyebrow reading "AI STOCK RESEARCH, SCREENING AND BACKTESTING" above the word "Dashboard"; there is no hero, no benefit statement, no competitor contrast and no primary CTA other than the sidebar "Sign In — Access all features". The best positioning copy on the site lives on `/auth` and `/about`, where first-time visitors rarely land.

### Cited Findings
- `<title>` is "AI Stock Research, Screener & Backtesting | QuantTrade AI"; meta description "Research US stocks with AI: SEC filing analysis, earnings and dividend calendars, a stock screener and strategy backtests, with dated, cited sources."; the SSR `<h1>` is "AI stock research, screening and backtesting" — [quanttrade.us](https://www.quanttrade.us/)
- Rendered desktop above-the-fold (screenshot `shots_recovered/home__desktop.png`): index ticker tape, world-indices strip, region tabs, the eyebrow + "Dashboard · Wednesday, Dec 2 · Risk-On", ten index/macro tiles, then Live News / Top Gainers / Top Losers. No headline sentence, no product screenshot, no "start free" button — [quanttrade.us](https://www.quanttrade.us/)
- Mobile above-the-fold shows "Good morning, Trader" / "Good afternoon, Trader" and "Live market overview" (screenshot `shots_recovered/home__mobile.png`); the prerendered HTML contains "Welcome, Trader" and "Markets are closed. NYSE · NASDAQ weekend" even on a Wednesday (stale static shell, `x-nextjs-prerender: 1`, `cache-control: s-maxage=31536000`) — [quanttrade.us](https://www.quanttrade.us/)
- The only persistent CTA is the sidebar card "Sign In — Access all features" → `/auth`; the footer newsletter reads "Stay in the order book. Subscribe for macro briefs and product drops. Only high-signal updates from QuantTrade AI – no spam, just edge." with placeholder "Enter your work email" and button "Join the tape" — [quanttrade.us](https://www.quanttrade.us/)
- Footer tagline: "An AI focused stock radar for discretionary traders and systematic desks. Built for fast reads, not dashboards that fight you." — [quanttrade.us](https://www.quanttrade.us/)
- `/auth` left panel is the real hero: "INSTITUTIONAL INTELLIGENCE / Trade Smarter. Think Faster. / AI research on US stocks and ETFs: cited answers, filings, rule backtests and price alerts. Research only, never trade execution." with trust chips "Encrypted in transit (TLS)", "Passkey sign-in", "Cited sources & filings", "Research only, no trading" (screenshot `shots_flows/auth__desktop.png`) — [quanttrade.us/auth](https://www.quanttrade.us/auth)
- `/about` headline: "Institutional-grade intelligence at retail price." Mission: "Close the information gap between institutional and retail traders"; "Built end-to-end by a single engineer who found the existing retail tooling insufficient for serious research"; stat tiles "14+ Data Sources · 12K+ Assets Tracked · 200 Pro AI requests / day · 60+ Markets" — [quanttrade.us/about](https://www.quanttrade.us/about)
- `/copilot` H1: "Ask about any US stock." with "Answers cite their sources, with dates you can check: filings, financial statements, quotes and news. Forecasts are experimental ranges, and nothing here is financial advice." — [quanttrade.us/copilot](https://www.quanttrade.us/copilot)
- No public page mentions TradingView, Koyfin, ChatGPT, Bloomberg alternatives by name except About's "no Bloomberg terminal required" and "Bloomberg-inspired interface" — [quanttrade.us/about](https://www.quanttrade.us/about)
- Google's cached title for the homepage is "QuantTrade AI — AI-Powered Stock Research & Trading Platform" with a snippet mentioning "geopolitical risk monitoring" and "12,000+ US stocks" — older copy than what is live today — [WebSearch result for "QuantTrade AI" quanttrade.us](https://www.quanttrade.us/)

### Inferences
- The site was repositioned in late November 2026 (sitemap `lastmod` 2026-11-26/27/28, privacy "Last updated November 30, 2026", methodology "Last reviewed November 28, 2026") from "AI-powered trading platform / global / geopolitical" to "US stock research with cited sources", but the homepage was never given a marketing layer, so the new positioning is invisible at the entry point.
- "Work email" and "systematic desks" phrasing signals B2B/pro, while pricing ($29.99) and the CoinRealm financial-literacy game signal retail; the audience is not clearly chosen.
- Differentiation that exists (dated citations, SEC XBRL grounding, methodology transparency, "research only, no execution") is strong versus ChatGPT and is never stated on the homepage.

### Gaps
- No analytics access, so bounce rate and where visitors actually land (homepage vs glossary vs stock pages) are unknown.

## Q2. Is there a pricing page? What tiers/prices? Free tier, trial, paywall? Can a visitor pay today?

### Takeaway
Yes: Free ($0) and Pro ($29.99/month or $299/year ≈ $24.92/month with a 10-day trial on yearly only), billed by Stripe. Every feature is in both plans; Pro only raises AI request quotas (20 → 200/day) and adds email alerts. A visitor cannot pay as a guest: "Create a free account" goes to `/auth`, and the "Upgrade" button is a non-link `<button>` that did nothing for a logged-out session, so checkout requires creating an account first.

### Cited Findings
- H1 "Every tool is free. Pro gives you 10× the AI." Sub: "Research, backtests, SEC filings and the CoinRealm game are in both plans. Pro raises your AI allowance from 20 to 200 requests a day and adds email alerts." — [quanttrade.us/pricing](https://www.quanttrade.us/pricing)
- Free: "$0 forever · 20 AI requests per day · Markets dashboard, research and SEC filings · Strategy backtester with Monte Carlo · 10 watchlists of 100 symbols, 50 price alerts · Full CoinRealm game"; Pro: "$29.99 / month · 200 AI requests per day (10× Free) · 50 AI images and 30,000 voice characters per day · Email alerts for price alerts and your watchlist"; comparison table adds "Requests per minute 5 / 15", "AI images 5 / 50 per day", "Voice mentor (CoinRealm) 3,000 / 30,000 chars/day", "Monte Carlo up to 2,000 runs", "10 portfolios" — [quanttrade.us/pricing](https://www.quanttrade.us/pricing)
- Yearly toggle: "$24.92 … Billed $299 yearly, save $61. 10-day free trial." with CTA "Start the 10-day free trial" (screenshot `shots_flows/pricing_yearly__desktop.png`); monthly has no trial — [quanttrade.us/pricing](https://www.quanttrade.us/pricing)
- "Code QUANTTRADE takes $15 off at checkout. Secure checkout by Stripe. Cancel anytime." / "Payments by Stripe · Cancel anytime in Settings · Encrypted in transit · Research only, no trading" — [quanttrade.us/pricing](https://www.quanttrade.us/pricing)
- CTAs found after hydration: `A: Create a free account -> /auth`; `BUTTON: Upgrade for $29.99/month -> null` (no href); Playwright could not click it as a guest (locator timed out) and no Stripe redirect or popup occurred — measured via `scratchpad/pricing_cta.js` against [quanttrade.us/pricing](https://www.quanttrade.us/pricing)
- FAQ: "When do the daily limits reset? Every day at midnight UTC. Free allows 5 requests a minute and Pro 15"; billing contact "quanttrade.us@icloud.com · Terms" — [quanttrade.us/pricing](https://www.quanttrade.us/pricing)
- Terms §6: "QuantTrade AI offers both free and paid subscription tiers. Paid subscriptions are billed in advance on a monthly or annual basis. Subscription fees are non-refundable except as required by applicable law." §7: "This data may be delayed by 15 minutes or more unless you have a real-time data subscription." — [quanttrade.us/terms](https://www.quanttrade.us/terms)
- Markets page footnote: "Data is delayed 15 min for non-Pro users." but the pricing page never lists real-time data as a Pro benefit, and Methodology states "We do not hold an exchange real-time data licence" — [quanttrade.us/markets](https://www.quanttrade.us/markets); [quanttrade.us/methodology](https://www.quanttrade.us/methodology)
- CSP allows `frame-src https://js.stripe.com`, confirming Stripe Checkout/Elements is wired on the frontend — response headers of [quanttrade.us](https://www.quanttrade.us/)

### Inferences
- The paywall is a soft quota wall (20 AI requests/day) with no feature-gating, so Pro's value is only legible to someone who has already exhausted free AI usage; nothing on the public site demonstrates an AI answer that would make 200/day desirable.
- Three different stories about data latency (Pro gets non-delayed data / no real-time licence / may be delayed 15 min) are a refund/complaint risk.

### Gaps
- Could not verify that Stripe Checkout works or what the checkout page looks like without creating an account (constraint).

## Q3. How many clicks to value? What is gated behind login? What does the signup flow look like?

### Takeaway
Market data, calendars, screener, stock pages, glossary and community reading are zero-click and free; everything involving the AI (copilot, AI summaries, backtest runs, NL screener), plus watchlist/portfolio/alerts/settings/game, requires an account. Signup is a two-step email-OTP or passkey flow at `/auth` (no password, no Google button), but `/login`, `/signup` and `/register` all 404.

### Cited Findings
- `/login`, `/signup`, `/register`, `/sign-in`, `/sign-up`, `/auth/login`, `/auth/signup` → 404 (branded page "This page went off the chart", screenshot `shots/login__desktop.png`); the real route `/auth` is `noindex, nofollow` — [quanttrade.us/login](https://www.quanttrade.us/login); [quanttrade.us/auth](https://www.quanttrade.us/auth)
- `/auth` Sign In tab: "Welcome back · Sign in to your research workspace" → buttons "Continue with Email" and "Sign in with Passkey / Biometrics — Uses your device's biometrics — fingerprint or face ID". Sign Up tab: "Create account · Free account: AI research, backtests and alerts" → "Continue with Email" → "By continuing you agree to our Terms of Service and Privacy Policy" (screenshots `shots_flows/auth__desktop.png`, `shots_flows/auth_signup_step__desktop.png`). No Google/OAuth button, no password field — [quanttrade.us/auth](https://www.quanttrade.us/auth)
- Guest gating strings observed (crawl2): `/copilot` "Sign in to send your question. It will be waiting in the box when you come back." + button "Sign in to ask a question" (input is typeable but cannot send); `/backtest` "Sign in to run backtests"; `/watchlist` "Sign in to use Marketwatch"; `/portfolio` "Sign in to track your portfolio"; `/alerts` "Sign in to set price alerts"; `/settings` "Sign in to open settings"; `/mlops` "PREVIEW · MLOps is under construction… Sign in to open MLOps"; `/game` redirects to `/auth?redirect=/game`; `/community` "Sign in to post"; `/stocks/AAPL` and `/research` "Sign in to get the full AI-written analysis"; `/earnings` "Sign in to set an earnings alert"; `/dividends` "Sign in to connect holdings" — [crawl2_results.jsonl] against [quanttrade.us/copilot](https://www.quanttrade.us/copilot) et al.
- Free without login: `/markets` (indices, sector map, movers), `/screener` (manual filters: market cap, sector, P/E, yield, RSI… plus an NL box "Describe a screen, e.g. 'large-cap tech with P/E under 25 and rising earnings'"), `/research?symbol=X` (chart, stats, technicals), `/earnings`, `/dividends`, `/outlook` (options implied moves), `/compare`, `/stocks/*` (SSR filing insights + key stats), `/ideas-lab`, glossary, methodology, status — [quanttrade.us/screener](https://www.quanttrade.us/screener); [quanttrade.us/stocks/AAPL](https://www.quanttrade.us/stocks/AAPL)
- Stock page shows filing-derived summary free ("Apple Inc. reported revenue of $114.48B for Q4 FY2026, up 11.7%… Figures are from SEC filings through 2026-11-03" with "10-K, filed Nov 3, 2026" chips) then "Built directly from the filing data. Sign in to get the full AI-written analysis." (screenshot `shots_recovered/stocks_AAPL__desktop.png`) — [quanttrade.us/stocks/AAPL](https://www.quanttrade.us/stocks/AAPL)
- Sidebar exposes "MLOps · Preview" and "CoinRealm" to guests — [quanttrade.us](https://www.quanttrade.us/)

### Inferences
- Clicks to the core value (an AI answer): Sign In → Sign Up tab → Continue with Email → enter email → fetch OTP from inbox → enter code → return to Copilot → type → send: ≥6 interactions and a context switch to email before the first AI output. There is no demo answer, sample transcript or guest allowance.
- Passkey-first auth is a security positive but a conversion negative for first-time retail users (unfamiliar), and the README-promised Google OAuth is absent.

### Gaps
- OTP delivery time and post-signup onboarding (first-run experience, upsell timing) could not be observed without submitting the form.

## Q4. What breaks, errors, loads slowly or looks unfinished?

### Takeaway
During window A the product was effectively down for anything database-backed (503s with a leaked "DATABASE_URL missing" error, bare 500 on all 747 stock pages, Cloudflare 502s on the frontend) while the UI still rendered with "No data" everywhere; in window B everything loaded in ~1 s with only minor errors, but a "Degraded: 2" badge stayed in the header and the public status page exposes infrastructure details.

### Cited Findings
- Window A API probes (3 runs, 10:24-10:25 UTC): `/api/v1/market/movers`, `/auth/session`, `/screener/meta`, `/market/sectors`, `/briefs/NVDA` → 503 body `{"detail":"Database not configured (DATABASE_URL missing)"}`; `/api/v1/system/status` → `overall: degraded`, `postgres: not_configured — DATABASE_URL is not set`, `api: Up 2m`, `alpaca: ALPACA_API_KEY / ALPACA_SECRET_KEY are not set`, `fmp: Daily quota exhausted — fallbacks active`, `news_worker: Worker is up but nothing new was ingested for never` — [quanttrade.us/api/v1/system/status](https://www.quanttrade.us/api/v1/system/status)
- `/stocks/AAPL`, `/stocks/MSFT`, `/stocks/NVDA`, `/stocks/TSLA` → HTTP 500, `content-type: text/plain`, body "Internal Server Error" (21 bytes, unbranded); `/stocks/aapl` → 308 then 500. The `/stocks` index links 747 such pages — [quanttrade.us/stocks/AAPL](https://www.quanttrade.us/stocks/AAPL); [quanttrade.us/stocks](https://www.quanttrade.us/stocks)
- Cloudflare "Bad gateway · Error code 502 · www.quanttrade.us Host Error" served for `/auth` (mobile, 10:23:24 UTC), `/pricing` (mobile, 10:23:38) and `/copilot` (desktop, 10:23:41) (screenshots `shots_flows/auth__mobile.png`, `shots_flows/pricing__mobile_full.png`) — [quanttrade.us/copilot](https://www.quanttrade.us/copilot)
- Visible empty/error states in window A (screenshots `shots/home__desktop_full.png`, `shots/markets__desktop.png`, `shots_flows/screener_preset__desktop.png`): "Could not load headlines", "No data" (Top Gainers/Losers), "Yield curve could not be loaded. Retry", "0 Stocks tracked · 0 Gainers · 0 Losers", "News is temporarily unavailable", "No US sector data yet. Confirm the backend is running and sector quotes are available, then refresh." (developer-facing), Dividends: "Could not load the dividend calendar — Database not configured (DATABASE_URL missing)" (raw backend error shown to visitors), "Calendar unavailable", Community "No posts yet · Be the first to share your analysis!", Research: "We're working on it — Live quote for NVDA is temporarily unavailable; showing last price… Retrying automatically." — [quanttrade.us/dividends](https://www.quanttrade.us/dividends); [quanttrade.us/markets](https://www.quanttrade.us/markets)
- Header badge "Degraded: 2" / "Degraded: 3" with mobile banner "Degraded: 3 · Details >" shown to logged-out visitors in both windows; at 13:23 UTC status was still `degraded` (fmp quota 239/250, data_integrity) — [quanttrade.us/status](https://www.quanttrade.us/status)
- Window B re-crawl (35 routes): all 200 except `/login`, `/signup` 404; load median 949 ms, p90 1,091 ms, max 1,503 ms (`/copilot`); TTFB median 141 ms; console errors: `Minified React error #418` (hydration mismatch) on `/` and `/about`, 404 from `assets.parqet.com/logos/symbol/COHR` (third-party logo CDN) on `/`, `/markets`; 52 of 199 `<img>` lack `alt` — `scratchpad/crawl2_results.jsonl`
- Homepage web vitals (Playwright, Chromium, warm Cloudflare edge, US-East): desktop LCP 536-860 ms, CLS 0.036-0.067, 7 long tasks totalling 466-676 ms, 27 JS files = 472 KB transfer / 1,556 KB decoded, 79 requests / 694 KB; mobile LCP 544-608 ms, **CLS 0.127-0.134**, 29 JS files = 512 KB / 1,677 KB decoded; HTML 23 KB compressed (185 KB raw); 34 API calls on load; 25 loading-state tokens ("Connecting", "Loading", "Hydrating") still on screen at 6 s, 0 at 14 s — `scratchpad/flows.log`
- Dev/placeholder copy: Help Center reads "The help center is optimized for mobile right now. Use the mobile view or check the docs folder in this repo." (screenshot `shots/help__desktop.png`) — [quanttrade.us/help](https://www.quanttrade.us/help)
- Public `/status` lists every provider, plan tier and quota ("Finnhub Free plan, 60 calls/min", "FMP Free plan, 250 calls/day… 239/250 today", "Alpha Vantage Free plan, 25 calls/day"), the LLM in use ("Model anthropic claude-sonnet-5 (+1 fallback)"), "Qdrant index 252258 chunks", "ML model not served (statistical forecasts are used) · model registry is empty", and env-var names — [quanttrade.us/api/v1/system/status](https://www.quanttrade.us/api/v1/system/status)

### Inferences
- The outage pattern (API "Up 2m", missing env var, new build 20 minutes later) indicates deploys straight to production without a health gate; a visitor arriving during such a window sees a dead product with a working shell, which is worse for trust than a maintenance page.
- Window-B performance is good (sub-1.1 s loads, fast TTFB behind Cloudflare), so speed is not a blocker; stability and error presentation are.

### Gaps
- Uptime history/frequency of such windows is unknown (no third-party monitor found; Wayback has a single 2025-01-01 snapshot).

## Q5. Mobile: is it usable?

### Takeaway
Mostly usable (no horizontal overflow, adequate tap targets, bottom tab bar), but with conversion-relevant defects: the Copilot "Sign in to ask a question" button is hidden under the bottom nav, a "Degraded" banner occupies the top of every page, CLS is 0.13, the mobile default is dark while desktop is light, and the home page is ~7,100 px tall.

### Cited Findings
- Bottom tab bar "Home · Markets · Copilot (bull logo) · Research · More"; `scrollWidth <= clientWidth` on all pages (no overflow); only 2 tap targets < 40 px; font sizes used range 9-18 px; home `scrollHeight` 7,125 px — `scratchpad/flows.log` (MOBILE HOME NAV) for [quanttrade.us](https://www.quanttrade.us/)
- `/copilot` mobile: the primary CTA text "Sign in to ask a question" is overlapped by the fixed bottom nav (screenshot `shots/copilot__mobile.png`) — [quanttrade.us/copilot](https://www.quanttrade.us/copilot)
- Mobile renders dark theme by default (screenshots `shots/home__mobile.png`, `shots_recovered/home__mobile.png`) while desktop renders light (`shots_recovered/home__desktop.png`); `theme-color` metas are `#ffffff` and `#0b1120` — [quanttrade.us](https://www.quanttrade.us/)
- Mobile home during outage: "Degraded: 2 · Details >" banner, "Top Sectors" as four empty skeleton boxes, Market Movers "No market data available" (`shots/markets__mobile.png`); after recovery: sector chips "Semiconductors +5.11% · 34 stocks" and gainers populated (`shots_recovered/home__mobile.png`) — [quanttrade.us/markets](https://www.quanttrade.us/markets)
- Logged-out mobile header shows a red "2" notification badge at 13:24 UTC (`shots_recovered/home__mobile.png`) — [quanttrade.us](https://www.quanttrade.us/)
- Mobile CLS 0.127-0.134 vs desktop 0.036-0.067 (same page, 2 runs each) — `scratchpad/flows.log`
- About page on mobile stacks the four stat tiles full-width and keeps the "Built by a single engineer" copy (`shots/about__mobile.png`) — [quanttrade.us/about](https://www.quanttrade.us/about)

### Inferences
- The site is clearly built mobile-aware (bottom nav, greeting card, help page "optimized for mobile"), but the logged-out mobile journey ends at an obscured sign-in button on the one page that sells the product.

### Gaps
- Real-device testing (iOS Safari passkey prompt, OTP autofill) was not possible in headless Chromium.

## Q6. SEO and discoverability

### Takeaway
On-page SEO is unusually thorough (unique titles/descriptions, canonical, OG/Twitter image, Organization/WebSite/WebApplication/Breadcrumb/DefinedTerm/TechArticle JSON-LD, server-rendered text on marketing and stock pages), but the off-page footprint is near zero: only ~2 pages appear indexed with a stale title, the sitemap omits the 747 stock pages, robots.txt has no `Sitemap:` line, there is no blog/docs/changelog, and the only external mentions are the founder's GitHub repo and one DEV.to post.

### Cited Findings
- Head tags: title, description, `robots: index, follow`, `googlebot: index, follow, max-image-preview:large`, `og:title/description/url/site_name/locale/image (1200x630)/type`, `twitter:card summary_large_image`, `twitter:site @quanttradeai`, canonical `https://www.quanttrade.us`; `og-image.png` returns 200 (87.8 KB); `logo.png`, `favicon.png` 200; no web manifest (`/manifest.json`, `/site.webmanifest` 404) — [quanttrade.us](https://www.quanttrade.us/)
- JSON-LD on home: `Organization` (`email: quanttrade.us@icloud.com`, logo 668x374, ContactPoint customer support), `WebSite` with `SearchAction`, `WebApplication` (`applicationCategory: FinanceApplication`); inner pages add `BreadcrumbList`; `/about` adds `AboutPage`; `/methodology` `TechArticle`; glossary pages `DefinedTerm`/`DefinedTermSet`; `/stocks/AAPL` adds `Person` inside Organization — [quanttrade.us/glossary/pe-ratio](https://www.quanttrade.us/glossary/pe-ratio); [quanttrade.us/stocks/AAPL](https://www.quanttrade.us/stocks/AAPL)
- SSR: homepage HTML carries 5,345 chars of visible text (nav, H1, section headings, footer disclaimer); `/stocks/AAPL` carries 10,958 chars including the filing summary, "AAPL key statistics" and prose "Apple Inc. (AAPL) closed at $351.19 on Dec 1, 2026…"; title "Apple (AAPL) Stock Price & Forecast | QuantTrade AI", description "Apple (AAPL) closed at $351.19 (-0.79%) on Dec 1, 2026. Market cap $5.10T, P/E 39.4 and analyst target $347.36." By contrast `/copilot` (90 chars), `/screener` (245), `/compare` (73), `/research` (242) ship near-empty SSR shells and render client-side — curl of each page
- `sitemap.xml`: 89 URLs (home, pricing, about, 20 product/legal pages, 6 `/community/bots/*`, 62 `/glossary/*`); `lastmod` 2026-11-28 (63), 11-27 (18), 11-26 (5), 2026-05-17 (1). The 747 `/stocks/{TICKER}` pages are **not** listed — [quanttrade.us/sitemap.xml](https://www.quanttrade.us/sitemap.xml)
- `robots.txt` is Cloudflare's managed file: `User-agent: * / Content-Signal: search=yes,ai-train=no,use=reference / Allow: /`, then `Disallow: /` for ~30 AI crawlers (GPTBot, ClaudeBot, Claude-Web, anthropic-ai, Google-Extended, CCBot, Bytespider, PerplexityBot absent, etc.); no `Sitemap:` directive — [quanttrade.us/robots.txt](https://quanttrade.us/robots.txt)
- `quanttrade.us` → 301 → `https://www.quanttrade.us/`; HSTS, CSP, X-Frame-Options, Referrer-Policy present; GTM/GA and Cloudflare Insights loaded — response headers of [quanttrade.us](https://www.quanttrade.us/)
- Indexing: WebSearch `site:quanttrade.us` returned no quanttrade.us pages (operator may be unsupported by the tool); the brand query returned `www.quanttrade.us/` and `/terms` with cached title "QuantTrade AI — AI-Powered Stock Research & Trading Platform" and a snippet about "geopolitical risk monitoring… 12,000+ US stocks… a free plan and a paid Pro tier" — [WebSearch: "QuantTrade AI" quanttrade.us](https://www.quanttrade.us/)
- External mentions found: GitHub `YashJoshi2109/QuantTrade-AI` (22 stars, 5 forks, 3 watching, 496 commits, 3 PRs, MIT, README "Live: https://quanttrade.us") — [github.com/YashJoshi2109/QuantTrade-AI](https://github.com/YashJoshi2109/QuantTrade-AI); DEV.to "Building QuantTrade AI: Where Wall Street Meets Machine Learning" by Yash Joshi, posted Jan 23 (edited Jan 28), "Top comments (0)", originally at yashjoshi.cv — [dev.to](https://dev.to/yashjoshi2109/building-quanttrade-ai-where-wall-street-meets-machine-learning-464p). No Product Hunt, Reddit, LinkedIn, YouTube or X results for "QuantTrade AI"/quanttrade.us — WebSearch (two queries)
- Wayback Machine has a single snapshot (2025-01-01) — [archive.org availability API](http://web.archive.org/web/20250101004330/http://quanttrade.us/)
- `/blog`, `/docs`, `/changelog`, `/features`, `/faq`, `/contact` → 404 — curl
- Content assets that exist: 62 glossary definitions ("Last reviewed 2026-11-28", each "On QuantTrade AI the trailing P/E is…"), a 17,900-char methodology page, 6 community-bot pages — [quanttrade.us/methodology](https://www.quanttrade.us/methodology)

### Inferences
- The stock-page template is the site's best organic asset (unique, dated, filing-grounded text per ticker) but it is both missing from the sitemap and was returning 500 for at least ten minutes today; Googlebot hitting 500s on 747 URLs would deindex them.
- Blocking GPTBot/ClaudeBot/Google-Extended prevents the site from being cited inside AI answers — the exact channel where "ChatGPT for stocks" buyers search.

### Gaps
- Search Console data (impressions, indexed count) and backlink profile unavailable; whether `@quanttradeai` on X exists could not be verified (x.com returns 200 for any handle; no search hits).

## Q7. Trust signals (legal, disclaimers, company identity, contact, social proof, security)

### Takeaway
Legal and risk disclosure are comprehensive and well placed (terms v3.1, privacy updated 30 Nov 2026, "Not financial advice" on every page, in-context disclaimers on AI pages), but company identity and social proof are weak: an iCloud contact email, no address, "built by a single engineer", zero testimonials, a community with 1-3 members per group populated by bot posts, and internal inconsistencies (GPT-4o vs Claude, 14+ vs 9 data sources, Vercel/Railway vs AWS).

### Cited Findings
- Footer on every page: "Not financial advice. QuantTrade AI provides market data, research tools, and AI-generated analysis for informational and educational purposes only. Quotes may be delayed… AI outputs may be inaccurate, delayed, or biased. Past backtest performance does not guarantee future results. Securities trading involves substantial risk of loss… © 2026 QuantTrade AI. All rights reserved. Crafted by Yash Joshi." plus links Methodology · Glossary · Privacy Policy · Terms of Service · Risk Disclosure (`/terms#risk`) — [quanttrade.us](https://www.quanttrade.us/)
- Terms: "v 3.1 · April 4, 2026", operator "QuantTrade Technologies, Inc.", Delaware law, 18+, "QuantTrade AI IS NOT A REGISTERED INVESTMENT ADVISER, BROKER-DEALER, OR FINANCIAL PLANNER under the Investment Advisers Act of 1940…", §8 "AI-generated outputs are probabilistic estimates and may contain errors or hallucinations", §12-14 liability/indemnity/dispute resolution, "Print PDF" button — [quanttrade.us/terms](https://www.quanttrade.us/terms)
- Privacy: "Last updated November 30, 2026"; processors AWS, Cloudflare, Stripe, Google Analytics, "AI model providers"; "Linked brokerage accounts… read-only… we use Plaid, and SnapTrade if we enable it later"; passwords "stored only as a bcrypt hash" — [quanttrade.us/privacy](https://www.quanttrade.us/privacy)
- `/legal` hub: Terms, Privacy, "Financial Disclaimer… educational purposes only", "Data Sources: Yahoo Finance, Finnhub, FMP, Twelve Data, and SEC EDGAR", Cookie Policy "essential cookies… analytics cookies (opt-in)" — [quanttrade.us/legal](https://www.quanttrade.us/legal) (note: privacy page says Google Analytics is simply used; no consent banner was observed)
- Contact: `quanttrade.us@icloud.com` (footer, pricing, JSON-LD, terms §5), "Feedback & feature requests", "Partnerships" links; no postal address, phone or support portal; About "Builder: Yash Joshi · Founder · Full-Stack Engineer" with GitHub link — [quanttrade.us/about](https://www.quanttrade.us/about)
- Social proof: none on any page (no testimonials, user counts, press, ratings). Community sidebar: "c/Stocks 3 members · c/Real Estate & Rates 1 members · c/Investing 1 members · c/Stock Market 1 members"; feed shows "Earnings Watch Bot · BOT · 24m ago" posts (`shots_recovered/community__desktop.png`); during window A "No posts yet" — [quanttrade.us/community](https://www.quanttrade.us/community)
- In-context disclaimers: Copilot "Not financial advice" under the input; Ideas Lab "AI-generated baskets are for informational purposes only"; Outlook "Educational tools only: no orders are placed"; Backtest "Hypothetical results; past performance does not guarantee future results. Orders are decided at each close and filled at the next open, after commission and slippage."; 404 page "Not investment advice. Chart above is an illustration, not market data." — [quanttrade.us/backtest](https://www.quanttrade.us/backtest)
- Inconsistencies: About "Technology Stack… AI/ML OpenAI GPT-4o" vs status "Model anthropic claude-sonnet-5"; About "14+ Data Sources" / "14 external live APIs" vs same page "Data Sources & Attribution · 9 live integrations" vs Legal's 5 named sources; About "Infra Vercel Edge (frontend), Railway (backend)" vs Privacy "Amazon Web Services (AWS): application hosting and database"; "12K+ Assets Tracked" vs `/stocks` "747 US-listed stocks and ETFs" — [quanttrade.us/about](https://www.quanttrade.us/about); [quanttrade.us/api/v1/system/status](https://www.quanttrade.us/api/v1/system/status)
- Security positives: HSTS (1 year, includeSubDomains), strict CSP, `permissions-policy`, passkeys/WebAuthn, Cloudflare email obfuscation, "Encrypted in transit" chips. Negatives: unauthenticated `/api/v1/system/status` and `/status` expose env-var names, provider quotas, build hashes and model vendor; raw backend errors surface in UI — [quanttrade.us/status](https://www.quanttrade.us/status)

### Inferences
- For a $29.99/month financial product, an `@icloud.com` support address and no address/entity details are the single most visible trust deficit; the Delaware "Inc." in Terms is undermined by it.
- The "single engineer" framing is honest and can be an asset (build-in-public) but currently reads as a risk without uptime history, changelog or user evidence.

### Gaps
- Whether QuantTrade Technologies, Inc. is a registered entity was not checked (out of scope for a site audit).

## Q8. Gap between README promises and what is publicly visible/working

### Takeaway
The README describes a global, 12-exchange, geopolitical-intelligence, 8-community, MLOps-backed platform; the live site is a US-equities research tool whose AI features are login-gated, whose Global Monitor/3D globe and risk-analysis pages do not exist as routes, whose ML models are "not served", and whose community has four groups with 1-3 members. Conversely, several live features (Outlook, Compare, earnings/dividend calendars, glossary, methodology, status, bots) are absent from the README.

### Cited Findings
| README claim (lines 1-150) | Live site evidence |
|---|---|
| "real-time market data from 12 global exchanges", "800+ curated stocks across 12 exchanges" | Meta/H1 say "US stocks"; `/stocks` "747 US-listed stocks and ETFs"; global index tape and region tabs exist on `/markets` — [quanttrade.us/stocks](https://www.quanttrade.us/stocks) |
| "Global Monitor… 12-Layer Intelligence… 3D Globe Visualization (Three.js)" | No route: `/monitor`, `/global-monitor` 404; About still promises "conflict tracking on a live globe"; only "Market intelligence" panels (FRED, Polymarket, GDELT headlines, Cloudflare Radar) on the dashboard — [quanttrade.us](https://www.quanttrade.us/) |
| "Risk Analysis — VaR, beta, correlation heatmap" | `/risk` 404; no risk page in nav — crawl |
| "AI Chat — Claude/OpenAI-powered… tool calling" | Exists at `/copilot`, fully gated; About says GPT-4o, status says Claude — [quanttrade.us/copilot](https://www.quanttrade.us/copilot) |
| "SEC Filings RAG… 500K+ SEC filings corpus… Qdrant" | Status: "Qdrant index 252258 chunks"; stock pages show XBRL-derived "filing insights" free, full AI analysis gated — [quanttrade.us/api/v1/system/status](https://www.quanttrade.us/api/v1/system/status) |
| "8 Communities… AI Moderation… FinBERT… Moderation Dashboard" | 4 communities listed (c/Stocks, c/Investing, c/Real Estate & Rates, c/Stock Market), 1-3 members each, bot posts only visible; no public evidence of moderation/sentiment widgets — [quanttrade.us/community](https://www.quanttrade.us/community) |
| "MLOps… Nightly Training Pipeline… Model Registry… MLOps Dashboard (/mlops)" | `/mlops` is "PREVIEW · MLOps is under construction" + sign-in wall; status "ML model not served (statistical forecasts are used) · model registry is empty · Verdict NOT_READY" — [quanttrade.us/mlops](https://www.quanttrade.us/mlops) |
| "Email OTP + Google OAuth" | Only email + passkey on `/auth`; no Google button — [quanttrade.us/auth](https://www.quanttrade.us/auth) |
| "Subscription Billing — Stripe with plan gating" | Present (`/pricing`, Stripe CSP) — [quanttrade.us/pricing](https://www.quanttrade.us/pricing) |
| "WebAuthn/Passkey" | Present — [quanttrade.us/auth](https://www.quanttrade.us/auth) |
| "Backtesting Engine… Sharpe, drawdown", "Ideas Lab", "Watchlist" | Present; running backtests and watchlists gated — [quanttrade.us/backtest](https://www.quanttrade.us/backtest) |
| "Stock Snapshot Modal (Yahoo sparkline, Finnhub)" | Stock pages/research exist; provider order now "Public.com, Yahoo Finance, Alpaca, then Twelve Data, Finnhub and FMP" — [quanttrade.us/methodology](https://www.quanttrade.us/methodology) |
| Not in README | `/outlook` options-implied moves, `/compare`, `/earnings`, `/dividends`, 62-term glossary, methodology, `/status`, community bots, CoinRealm game with "voice mentor", AI images quota — sitemap |

### Inferences
- The README (and Google's cached snippet) oversell scope relative to the live product; a prospective customer who reads the GitHub README first will look for features that are missing and discount the rest.

### Gaps
- Logged-in surfaces (copilot answers quality, watchlist AI insights, backtest results, moderation tools) were not evaluated per the no-account constraint.

## Q9. Top 10 conversion blockers and top 10 quick wins (ranked)

### Takeaway
The product's substance (cited, dated, XBRL-grounded research; transparent methodology; cheap Pro) is better than its front door. The blockers are stability, an absent value proposition at the entry point, and a fully gated AI with no taste test; most quick wins are copy, routing and configuration changes rather than new features.

### Cited Findings (ranked lists derived from the evidence above)
**Conversion blockers (most severe first)**
1. Production instability visible to visitors: DB-less deploy → 503s, bare 500 on all 747 stock pages, Cloudflare 502s, and a permanent "Degraded: N" badge/banner even when healthy — [quanttrade.us/api/v1/system/status](https://www.quanttrade.us/api/v1/system/status)
2. No hero/value proposition/CTA on the homepage; H1 rendered as a tiny eyebrow over an app dashboard — [quanttrade.us](https://www.quanttrade.us/)
3. The differentiating feature (Copilot) is 100% behind OTP signup with no sample answer or guest quota — [quanttrade.us/copilot](https://www.quanttrade.us/copilot)
4. Cannot pay as a guest; "Upgrade" is an inert button for visitors; trial only on yearly; Pro value (quota) not demonstrable pre-signup — [quanttrade.us/pricing](https://www.quanttrade.us/pricing)
5. Trust deficit: iCloud support email, no address, solo builder, zero social proof, 1-3-member communities with bot posts — [quanttrade.us/about](https://www.quanttrade.us/about)
6. Near-zero discoverability: ~2 indexed pages with stale title, stock pages absent from sitemap, no blog/changelog, no external mentions beyond GitHub/DEV.to — [quanttrade.us/sitemap.xml](https://www.quanttrade.us/sitemap.xml)
7. Mobile defects on the selling page: Copilot sign-in CTA hidden under the tab bar; CLS 0.13; "Degraded" banner; dark/light inconsistency — `shots/copilot__mobile.png`
8. Contradictory claims (GPT-4o vs Claude; 14+/9/5 data sources; real-time vs 15-min delayed vs no licence; 12K+ assets vs 747 pages; README globe/12 exchanges) — [quanttrade.us/about](https://www.quanttrade.us/about)
9. `/login`, `/signup`, `/register` 404 and `/auth` is noindex, so the obvious entry URLs dead-end — [quanttrade.us/login](https://www.quanttrade.us/login)
10. Developer-facing strings and raw errors in the UI ("check the docs folder in this repo", "Confirm the backend is running", "DATABASE_URL missing", "MLOps is under construction", "Preview" nav) — [quanttrade.us/help](https://www.quanttrade.us/help)

**Quick wins (highest impact per effort first)**
1. Deploy guardrail: fail the build/health check when `DATABASE_URL` (and other critical env) is missing; add a branded Cloudflare custom 5xx page; hide the "Degraded" badge from logged-out users unless a critical service is down — [quanttrade.us/status](https://www.quanttrade.us/status)
2. Put a logged-out hero above the dashboard reusing the `/auth` copy ("Trade Smarter. Think Faster. AI research on US stocks and ETFs: cited answers, filings, rule backtests…") with two CTAs: "Ask the copilot" and "See pricing" — [quanttrade.us/auth](https://www.quanttrade.us/auth)
3. Guest taste test: 2-3 Copilot questions per IP behind Cloudflare Turnstile (CSP already allows `challenges.cloudflare.com`), or a static sample answer with citations embedded on `/copilot` and the homepage — [quanttrade.us/copilot](https://www.quanttrade.us/copilot)
4. 301 `/login`, `/signup`, `/register`, `/sign-in`, `/sign-up` → `/auth` (with a `?tab=signup` deep link) — [quanttrade.us/login](https://www.quanttrade.us/login)
5. Add all `/stocks/*` URLs to `sitemap.xml`, add `Sitemap:` to robots.txt, request re-indexing so the stale "AI-Powered… Trading Platform" title is replaced — [quanttrade.us/sitemap.xml](https://www.quanttrade.us/sitemap.xml)
6. Replace `quanttrade.us@icloud.com` with `support@quanttrade.us`, add the legal entity + address to the footer/Terms, and ship the README-promised Google sign-in — [quanttrade.us/pricing](https://www.quanttrade.us/pricing)
7. Mobile fixes: bottom padding so the Copilot CTA clears the tab bar; reserve heights for ticker tape/cards to cut CLS below 0.1; pick one default theme — `scratchpad/flows.log`
8. Strip dev copy and map backend errors to friendly states (help page, sector heatmap, dividends calendar, MLOps "Preview" nav hidden for guests) — [quanttrade.us/dividends](https://www.quanttrade.us/dividends)
9. One source of truth for claims: align About/Pricing/Markets/Methodology/README on model vendor, data-source count, latency and coverage; drop globe/12-exchange claims until live — [quanttrade.us/about](https://www.quanttrade.us/about)
10. Cheap social proof + offer: show "252K filing chunks indexed", "62 glossary terms", GitHub stars, the DEV.to post and a public changelog; surface the existing "QUANTTRADE $15 off" code as a first-month banner and add a 7-day trial on monthly — [quanttrade.us/pricing](https://www.quanttrade.us/pricing)

### Inferences
- Items 1-4 of the quick wins are configuration/copy changes a single engineer can ship in days and address blockers 1-4 and 9 directly.
- Unblocking AI crawlers (GPTBot/ClaudeBot/Google-Extended are currently disallowed) is a judgement call: it trades training-use concerns for being citable in the AI answers this audience uses.

### Gaps
- No conversion data to quantify each blocker; ranking is by severity and breadth of exposure observed across the public routes.

## Route-level audit table (window B, desktop 1440x900, 13:23-13:30 UTC)

| Route | HTTP | Load ms | TTFB ms | Console err | 4xx/5xx | Robots | Canonical | Gating / state strings |
|---|---|---|---|---|---|---|---|---|
| / | 200 | 1401 | 301 | 1 (React #418) | 1 (parqet logo 404) | index | yes | Sign in to see your watchlist |
| /pricing | 200 | 1091 | 236 | 0 | 0 | index | yes | — |
| /about | 200 | 947 | 134 | 1 (React #418) | 0 | index | yes | — |
| /auth | 200 | 904 | 158 | 0 | 0 | noindex | no | Sign in to your research workspace |
| /login, /signup | 404 | ~770 | ~115 | 1 | 1 | noindex | no | 404 page |
| /markets | 200 | 1364 | 389 | 1 | 1 (parqet) | index | yes | — |
| /markets/movers | 200 | 906 | 135 | 0 | 0 | index | yes | — |
| /copilot | 200 | 1503 | 435 | 0 | 0 | index | yes | Sign in to ask a question |
| /research, /research?symbol=AAPL | 200 | ~985 | ~160 | 0 | 0 | index | yes | Sign in to get the full AI-written analysis |
| /screener | 200 | 790 | 118 | 0 | 0 | index | yes | — (manual filters usable) |
| /backtest | 200 | 963 | 120 | 0 | 0 | index | yes | Sign in to run backtests |
| /ideas-lab | 200 | 1042 | 160 | 0 | 0 | index | yes | — |
| /community, /community/discover | 200 | ~900 | ~136 | 0 | 0 | index | yes | Sign in to post |
| /earnings | 200 | 957 | 129 | 0 | 0 | index | yes | Sign in to set an earnings alert |
| /dividends | 200 | 970 | 123 | 0 | 0 | index | yes | Sign in to connect holdings |
| /outlook, /compare | 200 | ~975 | ~125 | 0 | 0 | index | yes | — |
| /stocks | 200 | 955 | 142 | 0 | 0 | index | yes | 747 ticker links |
| /stocks/AAPL | 200 (was 500 in window A) | 949 | 137 | 0 | 0 | index | yes | Sign in to get the full… |
| /watchlist, /portfolio, /alerts, /mlops, /game | 200 | ~920 | ~140 | 0 | 0 | noindex | no | Sign in to… / under construction / redirect to /auth |
| /help, /legal, /terms, /privacy, /status, /methodology, /glossary, /glossary/pe-ratio | 200 | 760-1181 | 124-189 | 1 on /terms | 0 | index | yes | — |
| /blog, /docs, /changelog, /features, /faq, /contact, /risk, /monitor | 404 | — | — | — | — | — | — | — |

Window-A (10:17-10:27 UTC) delta: `/stocks/*` 500; `/pricing`, `/auth`, `/copilot` intermittently 502; every page logged 6-10 console errors from 503 `/api/v1/*` calls (`movers`, `sectors`, `heatmap`, `auth/session`, `screener`, `briefs`, `prices`, `watchlist`, `communities`, `news/feed`, `alerts/suggestions`) — `scratchpad/flows.log`.

Key screenshots: `shots/home__desktop.png`, `shots/home__desktop_full.png`, `shots/home__mobile.png` (outage state); `shots_recovered/home__desktop.png`, `shots_recovered/home__mobile.png`, `shots_recovered/stocks_AAPL__desktop.png`, `shots_recovered/stocks_AAPL__mobile.png`, `shots_recovered/community__desktop.png` (working state); `shots/pricing__desktop.png`, `shots_flows/pricing__desktop_full.png`, `shots_flows/pricing_yearly__desktop.png`; `shots_flows/auth__desktop.png`, `shots_flows/auth_signup_step__desktop.png`; `shots/copilot__desktop.png`, `shots/copilot__mobile.png`; `shots/markets__desktop.png`, `shots/markets__mobile.png`; `shots_flows/guest__research__desktop.png`, `shots_flows/screener_preset__desktop.png` (dividends raw error); `shots/about__desktop.png`, `shots/about__mobile.png`; `shots/help__desktop.png`; `shots/status__desktop.png`; `shots/login__desktop.png` (404); `shots_flows/pricing__mobile_full.png`, `shots_flows/auth__mobile.png` (Cloudflare 502). All under `/tmp/claude-0/-home-user-QuantTrade-AI/8554260d-30d6-598d-94e4-2b700f0a50ee/scratchpad/`.
