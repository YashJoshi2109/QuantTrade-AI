# QuantTrade AI Reel Studio

Code-built vertical reels (1080x1920, 30 fps) for Instagram Reels, TikTok and YouTube Shorts.
Everything is generated from files in this folder: script, voiceover, word-synced captions,
motion graphics, original score and sound effects, render and loudness master.

```
reel/
  script/reel-01.json     script, voice settings, claims review (every on-screen claim and its source)
  capture/capture.mjs     product screens from the live site (dark, 390x844 @3x)
  tts/make_voice.py       voiceover + word timestamps (Kokoro-82M, local)
  tts/make_score.py       original score + SFX, synthesised, ducked under the voice
  studio/                 Remotion project: src/reel (Reel 01, product screenshots),
                          src/reel2 (Reel 02, fully illustrated: story scenes + animated mock UI)
  build.sh                voice -> score -> render -> -14 LUFS master
```

## Build

```bash
node reel/capture/capture.mjs            # optional: refresh product screens (needs frontend deps)
reel/build.sh reel-01                    # Reel 01, vertical 1080x1920
reel/build.sh reel-02                    # Reel 02, vertical 1080x1920 + wide 1920x1080
cd reel/studio && npx remotion studio    # live preview / tweak timing
```

Requirements: Node 20+, ffmpeg, uv (Python 3.11 venv is created on first run), espeak-ng
(`brew install espeak-ng`). First run downloads the Kokoro model from Hugging Face (~330 MB).

## Reels

- **Reel 01 · AI in your pocket** (39 s, vertical): manifesto cut with real product screens.
- **Reel 02 · Sam's first move** (93 s, vertical + wide): three-act story. Sam (fictional)
  has $10,000 and no idea where to start, drowns in tips, learns how pros research, then uses
  QuantTrade (Copilot, research, compare, markets, calendars, alerts, backtester). Everything is
  illustrated in code; the company in the UI ("Nova Robotics", NOVA) is fictional.

## Output spec

- H.264 High, 1080x1920, 30 fps, CRF 16, `+faststart`; AAC 48 kHz stereo 256 kbps.
- Loudness: -14 LUFS integrated, true peak <= -1.5 dBTP (two-pass `loudnorm` + oversampled limiter).
- Safe box for platform UI overlays: x 90-920, y 250-1440 (`SAFE` in `src/reel/theme.ts`).
  Captions sit at y 1230-1420. Check each export in the app preview before posting.

## Tooling (pinned)

| Piece | Version | Licence / obligation |
|---|---|---|
| Remotion (+ captions, transitions, media, google-fonts, paths, noise) | 4.0.547 | Free for individuals and companies of up to 3 people. A larger team needs a Remotion Company Licence before publishing. |
| Remotion agent skills (`.agents/skills`, from `remotion-dev/skills`) | locked in `studio/skills-lock.json` | Official. The Remotion MCP was retired 2026-10-26; skills replace it. |
| Kokoro-82M TTS (`kokoro` 0.9.4) | voice blend am_michael 0.7 + am_onyx 0.3 | Apache-2.0, commercial use allowed. Generated locally. |
| Score and SFX | `make_score.py` | Synthesised from oscillators and noise: fully owned, no attribution, no Content ID risk. |
| Fonts: Syne, Inter, JetBrains Mono | Google Fonts | SIL OFL. |
| Product screens | quanttrade.us, public pages | Our own product; signed-out pages only, no user data. |

Not used, on purpose: ElevenLabs voice (the account is on the free plan, which does not allow
commercial use), Eleven Music (attribution required below the Creator plan), YouTube Audio Library
(not cleared for Instagram/TikTok), community ffmpeg MCP servers (raw command execution).

Also evaluated:
- `resemble-ai/chatterbox` (MIT, archived "as is"): more expressive zero-shot TTS, no word timestamps
  (needs whisper alignment). Candidate for a v2 voice, cloning our Kokoro blend as the reference.
- `kaomei/stickman-video-director` (MIT agent skill, ~790 MB repo): stickman explainer styles.
  Wrong look for this brand reel; good for an "explain a metric" series. Install it per its README
  when that series starts, pinned to a commit.

## Compliance checklist (finance content)

- No performance promises, returns, win rates or "beat the market".
- Backtests labelled hypothetical, with "past performance does not guarantee future results".
- "Not investment advice. For research and education only." on the end card and in the post caption.
- Claims in `script/*.json -> claims_review` must stay true of the product; update them with the copy.
- Disclose AI-generated voice where the platform asks (TikTok / Meta AI labels).
