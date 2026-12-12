'use client'

import { useMemo, useState } from 'react'
import { useRouter } from 'next/navigation'
import { buildStarterPrompts } from '@/lib/copilot-prompts'
import { signInHref } from '@/lib/authRedirect'
import { cn } from '@/lib/utils'
import CopilotLlmBanner from '@/components/status/CopilotLlmBanner'
import CopilotComposer from './CopilotComposer'
import CopilotEmptyState from './CopilotEmptyState'

/** Sign-in link that brings the question back into the composer afterwards. */
export function copilotSignInHref(question?: string): string {
  const q = question?.trim()
  return signInHref(q ? `/copilot?q=${encodeURIComponent(q.slice(0, 500))}` : '/copilot')
}

/**
 * Copilot for signed-out visitors: the same empty state and composer as the
 * signed-in page, so people can see what to ask before creating an account.
 * Picking a prompt or sending a question goes to sign-in and returns to
 * /copilot with the question prefilled.
 *
 * mobile: the composer is docked above the bottom nav, like the signed-in
 * mobile Copilot. desktop: it sits under the prompts.
 */
export default function CopilotSignedOut({ variant }: { variant: 'desktop' | 'mobile' }) {
  const router = useRouter()
  const [input, setInput] = useState('')
  const groups = useMemo(() => buildStarterPrompts({}), [])
  const mobile = variant === 'mobile'
  const go = (q: string) => router.push(copilotSignInHref(q))

  const composer = (
    <CopilotComposer
      value={input}
      onChange={setInput}
      onSend={() => go(input)}
      onStop={() => {}}
      streaming={false}
      compact={mobile}
      placeholder="Ask about any US stock"
    />
  )

  return (
    <div className={cn('cp-scope', mobile ? 'pb-36' : 'mx-auto w-full max-w-[44rem] px-1 py-6')}>
      <div className="overflow-hidden rounded-2xl empty:hidden">
        <CopilotLlmBanner />
      </div>
      <CopilotEmptyState headingAs={mobile ? 'mobile-h1' : 'h1'} groups={groups} onAsk={go} compact={mobile} />
      <p className="mt-5 text-[14px] leading-6 text-[var(--cp-ink-2)]">
        Sign in to send your question. It will be waiting in the box when you come back.
      </p>
      {mobile ? (
        <div className="fixed inset-x-0 bottom-[var(--bottom-nav-h)] z-30 bg-gradient-to-t from-[var(--cp-canvas)] via-[var(--cp-canvas)] to-transparent px-4 pb-2 pt-4 md:hidden">
          <div className="mx-auto max-w-md">{composer}</div>
        </div>
      ) : (
        <div className="mt-6">{composer}</div>
      )}
      <a
        href={copilotSignInHref()}
        className={cn(
          'mt-5 inline-flex min-h-[44px] items-center justify-center rounded-xl bg-[var(--cp-accent)] px-6 text-[15px] font-semibold text-[var(--cp-on-accent)] hover:bg-[var(--cp-accent-hover)]',
          mobile && 'w-full',
        )}
      >
        Sign in to ask a question
      </a>
    </div>
  )
}
