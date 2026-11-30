'use client'

import { useId, useState } from 'react'
import { consentCopy, type LinkProvider } from '@/lib/linked'
import { usePressGuard } from '@/lib/pressGuard'

/**
 * Consent before any provider widget loads. Unchecked by default, and only a
 * deliberate action counts: a click carried over from the picker (the second
 * click of a double click lands here) is ignored. Mount it fresh (new key)
 * each time the step is shown.
 */
export default function ConsentStep({
  provider,
  busy,
  onAgree,
  onBack,
}: {
  provider: LinkProvider
  busy?: boolean
  onAgree: () => void
  onBack?: () => void
}) {
  const [checked, setChecked] = useState(false)
  const id = useId()
  const guard = usePressGuard()
  return (
    <div {...guard}>
      <p className="text-sm leading-relaxed text-fg-secondary">{consentCopy(provider)}</p>
      <label htmlFor={id} className="mt-4 flex min-h-11 cursor-pointer items-start gap-3 text-sm text-fg-primary">
        <input
          id={id}
          type="checkbox"
          checked={checked}
          onChange={(e) => setChecked(e.target.checked)}
          className="mt-0.5 h-5 w-5 shrink-0 accent-indigo-600 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500"
        />
        <span>I understand and agree.</span>
      </label>
      <div className="mt-4 flex flex-wrap gap-2">
        <button
          type="button"
          disabled={!checked || busy}
          onClick={onAgree}
          className="inline-flex min-h-11 items-center justify-center rounded-xl bg-indigo-600 px-5 text-sm font-semibold text-[#fff] transition-colors duration-base ease-standard hover:bg-indigo-500 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500 disabled:opacity-50"
        >
          Agree and Continue
        </button>
        {onBack && (
          <button
            type="button"
            onClick={onBack}
            className="inline-flex min-h-11 items-center justify-center rounded-xl border border-line-default px-4 text-sm font-medium text-fg-secondary hover:bg-surface-raised focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-indigo-500"
          >
            Back
          </button>
        )}
      </div>
    </div>
  )
}
