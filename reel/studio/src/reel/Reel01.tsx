import React from 'react'
import { Audio } from '@remotion/media'
import { AbsoluteFill, Sequence, staticFile } from 'remotion'
import { Captions } from './Captions'
import { sceneWindow } from './data'
import { FilmLook, Stage } from './fx'
import { BacktestOverlay, EndCard, LockedScene, ProductScene, RevealScene, TerminalScene } from './scenes'
import { C } from './theme'

/**
 * Reel 01 · "Hedge-fund-grade research. AI in your pocket."
 * 1080x1920 @ 30 fps. Scene timing comes from the voiceover segments
 * (public/reel-01/segments.json), so every cut lands on the narration.
 */
export const Reel01: React.FC = () => (
  <AbsoluteFill style={{ background: C.ink }}>
    <Stage />

    <Sequence {...sceneWindow('hook', 0)} name="Hook · terminal"><TerminalScene /></Sequence>
    <Sequence {...sceneWindow('gate')} name="Gate · locked"><LockedScene /></Sequence>
    <Sequence {...sceneWindow('turn')} name="Turn · reveal"><RevealScene /></Sequence>
    <Sequence {...sceneWindow('copilot')} name="Copilot">
      <ProductScene kicker="AI COPILOT" shot="reel-01/shots/copilot.png" chips={[
        { t: 'Cites its sources', at: 22, side: 'l', y: 560, dot: true },
        { t: 'Filings · statements', at: 32, side: 'r', y: 760 },
        { t: 'Quotes · news', at: 42, side: 'l', y: 960 },
      ]} />
    </Sequence>
    <Sequence {...sceneWindow('research')} name="Research">
      <ProductScene kicker="DEEP RESEARCH" shot="reel-01/shots/research-nvda-tall.png" scroll={620} chips={[
        { t: 'SEC filings', at: 14, side: 'r', y: 560, dot: true },
        { t: 'Earnings', at: 22, side: 'l', y: 780 },
        { t: 'Fundamentals', at: 30, side: 'r', y: 990 },
      ]} />
    </Sequence>
    <Sequence {...sceneWindow('markets')} name="Markets">
      <ProductScene kicker="MARKET INTELLIGENCE" shot="reel-01/shots/home-tall.png" scroll={640} chips={[
        { t: 'LIVE', at: 10, side: 'r', y: 540, dot: true, accent: C.green },
        { t: 'Macro', at: 20, side: 'l', y: 700 },
        { t: 'Risk radar', at: 28, side: 'r', y: 880 },
        { t: 'Rates', at: 36, side: 'l', y: 1040 },
      ]} />
    </Sequence>
    <Sequence {...sceneWindow('backtest')} name="Backtest">
      <ProductScene kicker="BACKTESTER" shot="reel-01/shots/backtest-tall.png" scroll={600} accent={C.coral} chips={[
        { t: 'Monte Carlo', at: 24, side: 'r', y: 600, dot: true },
        { t: 'Years of history', at: 34, side: 'r', y: 790 },
      ]}>
        <BacktestOverlay />
      </ProductScene>
    </Sequence>
    <Sequence {...sceneWindow('close')} name="End card"><EndCard /></Sequence>

    <Captions />
    <FilmLook />

    <Audio src={staticFile('reel-01/music.wav')} volume={0.55} />
    <Audio src={staticFile('reel-01/sfx.wav')} volume={0.7} />
    <Audio src={staticFile('reel-01/voice.wav')} volume={1} />
  </AbsoluteFill>
)
