import React from 'react'
import { Composition } from 'remotion'
import { durationInFrames } from './reel/data'
import { Reel01 } from './reel/Reel01'
import { FPS, H, W } from './reel/theme'

export const RemotionRoot: React.FC = () => (
  <Composition id="Reel01" component={Reel01} durationInFrames={durationInFrames} fps={FPS} width={W} height={H} />
)
