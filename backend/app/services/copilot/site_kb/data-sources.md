---
id: data-sources
title: Data sources and delays
synonyms: data source, data delay, delayed quotes, real-time, realtime, where does data come from, providers, refresh rate
route: site_help
links: Methodology=/methodology, System status=/status
last_reviewed: 2026-11-29
---
Treat every price on QuantTrade as possibly delayed: there is no exchange real-time data licence, and each quote shows its as-of time.

1. Quotes come from Public.com, Yahoo Finance and Alpaca, with Twelve Data, Finnhub and Financial Modeling Prep as fallbacks.
2. Cached quotes refresh about every 60 seconds during the session, 5 minutes in extended hours and 10 minutes when the market is closed.
3. Alpaca consolidated bars on the plan used are delayed by at least 15 minutes.
4. Fundamentals come from SEC XBRL company facts; news from Finnhub, Google News, Yahoo Finance, press-release wires, SEC 8-K and Benzinga.
5. Read the full details on /methodology and live provider health on /status.

Do not use QuantTrade prices to time orders.
