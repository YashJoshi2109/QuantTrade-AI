'use client'

import { useId, useState, type ReactNode } from 'react'
import { consentCopy, type LinkProvider } from '@/lib/linked'
import { PRESS_SETTLE_MS, usePressGuard, usePressSettled } from '@/lib/pressGuard'
import { StatusRegion, StepHeading, StickyActions, primaryBtn, secondaryBtn } from './ui'

/**
 * Consent before any provider widget loads. Unchecked by default, and only a
 * deliberate action counts: a click carried over from the picker (the second
 * click of a double click lands here) is ignored, with a short note so the
 * person knows to tap again. Mount it fresh (new key) each time the step is shown.
 */
export default function ConsentStep({
  provider,
  busy,
  onAgree,
  onBack,
  notice,
}: {
  provider: LinkProvider
  busy?: boolean
  onAgree: () => void
  onBack?: () => void
  /** An error or hint to show above the actions. */
  notice?: ReactNode
}) {
  const [checked, setChecked] = useState(false)
  const [swallowed, setSwallowed] = useState(false)
  const id = useId()
  const settled = usePressSettled(PRESS_SETTLE_MS)
  const guard = usePressGuard(PRESS_SETTLE_MS, () => setSwallowed(true))
  return (
    <div {...guard} className="flex flex-1 flex-col">
      <StepHeading>Before you connect</StepHeading>
      <p className="text-sm leading-relaxed text-fg-secondary">{consentCopy(provider)}</p>
      <label
        htmlFor={id}
        className={`mt-4 flex min-h-11 cursor-pointer items-start gap-3 text-sm text-fg-primary transition-opacity duration-base ease-standard ${settled ? '' : 'cursor-progress'}`}
      >
        <input
          id={id}
          type="checkbox"
          checked={checked}
          disabled={busy}
          onChange={(e) => {
            setChecked(e.target.checked)
            setSwallowed(false)
          }}
          className={`mt-0.5 h-5 w-5 shrink-0 accent-indigo-600 transition-opacity duration-base ease-standard focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500 ${settled ? '' : 'opacity-60'}`}
        />
        <span>I understand and agree.</span>
      </label>
      <StatusRegion className="mt-1 min-h-5 text-xs text-fg-secondary">{swallowed && !checked ? 'Tap the box again to agree.' : ''}</StatusRegion>
      <StatusRegion>{busy ? 'Connecting to your brokerage' : ''}</StatusRegion>
      {notice}
      <StickyActions>
        <button type="button" disabled={!checked || busy} aria-busy={busy || undefined} onClick={onAgree} className={primaryBtn}>
          {busy ? 'Connecting…' : 'Agree and Continue'}
        </button>
        {onBack && (
          <button type="button" disabled={busy} onClick={onBack} className={secondaryBtn}>
            Back
          </button>
        )}
      </StickyActions>
    </div>
  )
}
