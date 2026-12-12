'use client'

/**
 * Natural-language screen box (desktop + mobile share this component).
 *
 * "large-cap tech with P/E under 25 and rising earnings" -> POST
 * /api/v1/screener/nl -> validated screener params -> the normal screen runs
 * (the URL is updated, exactly like the filter panel). The parsed filters are
 * shown as editable chips ("Here's what I understood"), so a user can fix
 * anything the parser got wrong without retyping.
 */
import { useRef, useState } from 'react'
import { Check, Loader2, Pencil, Sparkles, X } from 'lucide-react'
import {
  NL_EXAMPLES, NL_MAX_CHARS, NL_SOURCE_LABEL, ScreenerApiError, chipRange, editRangeChip, filterChips, nlParamsToState,
  nlScreen, removeChip, type NlScreenResponse, type ScreenerState,
} from '@/lib/screener'

interface Controller {
  state: ScreenerState
  setState: (s: ScreenerState) => void
}

export interface NlScreenerProps {
  c: Controller
  compact?: boolean
  /** injectable for tests */
  run?: (q: string) => Promise<NlScreenResponse>
}

function ChipEditor({ c, id, onDone }: { c: Controller; id: string; onDone: () => void }) {
  const r = chipRange(c.state, id)
  const [lo, setLo] = useState(r?.min != null ? String(r.min) : '')
  const [hi, setHi] = useState(r?.max != null ? String(r.max) : '')
  const [err, setErr] = useState<string | null>(null)
  if (!r) return null
  const unit = r.spec.unit ? ` (${r.spec.unit})` : ''
  const apply = () => {
    const next = editRangeChip(c.state, id, lo, hi)
    if (!next) { setErr(`Enter numbers between ${r.spec.min.toLocaleString('en-US')} and ${r.spec.max.toLocaleString('en-US')}, min ≤ max`); return }
    c.setState(next)
    onDone()
  }
  const input = 'h-8 w-20 rounded-md border border-line-default bg-transparent px-2 text-xs tabular-nums text-fg-primary focus:border-indigo-500 focus:outline-none'
  return (
    <form
      className="flex flex-wrap items-center gap-1.5 rounded-full border border-indigo-500/50 bg-indigo-500/[0.06] py-1 pl-3 pr-1 text-xs"
      onSubmit={(e) => { e.preventDefault(); apply() }}
      aria-label={`Edit ${r.spec.label}`}
    >
      <span className="font-medium text-fg-primary">{r.spec.label}{unit}</span>
      <input aria-label={`${r.spec.label} minimum`} inputMode="decimal" placeholder="min" value={lo} onChange={(e) => setLo(e.target.value)} className={input} />
      <span className="text-fg-muted">to</span>
      <input aria-label={`${r.spec.label} maximum`} inputMode="decimal" placeholder="max" value={hi} onChange={(e) => setHi(e.target.value)} className={input} />
      <button type="submit" aria-label="Apply" className="flex h-7 w-7 items-center justify-center rounded-full bg-indigo-600 text-[#fff] hover:bg-indigo-500"><Check className="h-3.5 w-3.5" /></button>
      <button type="button" aria-label="Cancel" onClick={onDone} className="flex h-7 w-7 items-center justify-center rounded-full text-fg-muted hover:bg-surface-hover"><X className="h-3.5 w-3.5" /></button>
      {err && <span role="alert" className="basis-full pb-1 text-[11px] text-rose-600 dark:text-rose-400">{err}</span>}
    </form>
  )
}

export function UnderstoodChips({ c, result, onDismiss }: { c: Controller; result: NlScreenResponse; onDismiss: () => void }) {
  const [editing, setEditing] = useState<string | null>(null)
  const chips = filterChips(c.state)
  return (
    <div className="mt-3 rounded-xl border border-line-subtle bg-surface-hover/40 p-3" data-testid="nl-understood">
      <div className="flex items-center justify-between gap-2">
        <p className="text-xs font-semibold text-fg-primary">Here&apos;s what I understood</p>
        <div className="flex items-center gap-2">
          <span className="rounded-full bg-indigo-500/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-indigo-600 dark:text-indigo-400" title={result.fallback_reason}>
            {NL_SOURCE_LABEL[result.source] ?? result.source}
          </span>
          <button type="button" onClick={onDismiss} aria-label="Hide what I understood" className="rounded p-0.5 text-fg-muted hover:text-fg-primary"><X className="h-3.5 w-3.5" /></button>
        </div>
      </div>
      {chips.length === 0 ? (
        <p className="mt-2 text-xs text-fg-muted">No screener filters matched that request; showing every stock.</p>
      ) : (
        <ul className="mt-2 flex flex-wrap gap-1.5" aria-label="Parsed filters">
          {chips.map((ch) => (
            <li key={ch.id}>
              {editing === ch.id ? (
                <ChipEditor c={c} id={ch.id} onDone={() => setEditing(null)} />
              ) : (
                <span className="inline-flex items-center gap-1 rounded-full border border-line-default bg-white py-1 pl-3 pr-1 text-xs font-medium text-fg-primary dark:bg-[#0f1520]" data-chip={ch.id}>
                  {chipRange(c.state, ch.id) ? (
                    <button type="button" onClick={() => setEditing(ch.id)} className="inline-flex items-center gap-1 hover:text-indigo-600 dark:hover:text-indigo-400" aria-label={`Edit ${ch.label}`}>
                      {ch.label} <Pencil className="h-3 w-3 opacity-60" aria-hidden />
                    </button>
                  ) : <span>{ch.label}</span>}
                  <button type="button" onClick={() => c.setState(removeChip(c.state, ch.id))} aria-label={`Remove ${ch.label}`} className="flex h-5 w-5 items-center justify-center rounded-full text-fg-muted hover:bg-surface-hover hover:text-fg-primary">
                    <X className="h-3 w-3" />
                  </button>
                </span>
              )}
            </li>
          ))}
        </ul>
      )}
      {result.notes.length > 0 && (
        <ul className="mt-2 space-y-0.5 text-[11px] leading-relaxed text-fg-muted">
          {result.notes.map((n, i) => <li key={i}>• {n}</li>)}
        </ul>
      )}
      {result.source === 'rules' && result.fallback_reason && (
        <p className="mt-1 text-[11px] text-amber-700 dark:text-amber-400">{result.fallback_reason}; used a simple keyword match instead.</p>
      )}
    </div>
  )
}

export default function NlScreener({ c, compact = false, run = nlScreen }: NlScreenerProps) {
  const [query, setQuery] = useState('')
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<NlScreenResponse | null>(null)
  const seq = useRef(0)

  const submit = async (q: string) => {
    const text = q.trim()
    if (text.length < 2 || pending) return
    const id = ++seq.current
    setPending(true)
    setError(null)
    try {
      const res = await run(text)
      if (id !== seq.current) return
      setResult(res)
      c.setState(nlParamsToState(res.params))
    } catch (e) {
      if (id !== seq.current) return
      setError(e instanceof ScreenerApiError ? e.message : 'AI search is unavailable right now. Use the filters instead.')
    } finally {
      if (id === seq.current) setPending(false)
    }
  }

  return (
    <section className={`rs-card ${compact ? 'p-3' : 'p-4'}`} aria-label="Search in plain English">
      <form onSubmit={(e) => { e.preventDefault(); void submit(query) }} className="flex items-center gap-2">
        <label htmlFor={compact ? 'nl-screen-m' : 'nl-screen'} className="sr-only">Describe the stocks you want</label>
        <div className="relative min-w-0 flex-1">
          <Sparkles className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-indigo-500" aria-hidden />
          <input
            id={compact ? 'nl-screen-m' : 'nl-screen'}
            value={query}
            maxLength={NL_MAX_CHARS}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={compact ? 'Describe a screen…' : `Describe a screen, e.g. “${NL_EXAMPLES[0]}”`}
            className={`w-full rounded-xl border border-line-default bg-transparent pl-9 pr-3 text-fg-primary placeholder:text-fg-muted focus:border-indigo-500 focus:outline-none ${compact ? 'h-11 text-[15px]' : 'h-10 text-sm'}`}
          />
        </div>
        <button
          type="submit"
          disabled={pending || query.trim().length < 2}
          className={`inline-flex shrink-0 items-center justify-center gap-1.5 rounded-xl bg-indigo-600 font-semibold text-[#fff] hover:bg-indigo-500 disabled:opacity-50 ${compact ? 'h-11 w-11' : 'h-10 px-4 text-sm'}`}
          aria-label="Screen"
        >
          {pending ? <Loader2 className="h-4 w-4 animate-spin" /> : compact ? <Sparkles className="h-4 w-4" /> : 'Screen'}
        </button>
      </form>
      {!result && !error && (
        <div className={`mt-2 flex gap-1.5 ${compact ? '-mx-3 overflow-x-auto px-3 scrollbar-hide' : 'flex-wrap'}`}>
          {NL_EXAMPLES.map((ex) => (
            <button key={ex} type="button" onClick={() => { setQuery(ex); void submit(ex) }}
              className="shrink-0 rounded-full border border-line-subtle px-2.5 py-1 text-[11px] text-fg-secondary hover:border-indigo-500/40 hover:text-fg-primary">
              {ex}
            </button>
          ))}
        </div>
      )}
      {error && <p role="alert" className="mt-2 text-xs text-rose-600 dark:text-rose-400">{error}{error.startsWith('Sign in') && <> <a href="/auth" className="font-semibold underline">Sign in</a></>}</p>}
      {result && <UnderstoodChips c={c} result={result} onDismiss={() => setResult(null)} />}
      {result && typeof result.remaining_today === 'number' && result.remaining_today >= 0 && (
        <p className="mt-1.5 text-[11px] text-fg-muted">{result.remaining_today} AI searches left today. Repeated searches are free.</p>
      )}
    </section>
  )
}
