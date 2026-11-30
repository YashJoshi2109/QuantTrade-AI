import React from 'react'
import { Composition } from 'remotion'
import { durationInFrames } from './reel/data'
import { Reel01 } from './reel/Reel01'
import { Reel02, reel02Duration } from './reel2/Reel02'
import { FPS, H, W } from './reel/theme'

export const RemotionRoot: React.FC = () => (
  <>
    <Composition id="Reel01" component={Reel01} durationInFrames={durationInFrames} fps={FPS} width={W} height={H} />
    <Composition id="Reel02Vertical" component={Reel02} durationInFrames={reel02Duration} fps={FPS} width={1080} height={1920} />
    <Composition id="Reel02Wide" component={Reel02} durationInFrames={reel02Duration} fps={FPS} width={1920} height={1080} />
  </>
)
