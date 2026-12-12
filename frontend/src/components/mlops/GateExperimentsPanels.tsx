'use client'

/**
 * Gate-pipeline experiments and the shadow scorer's live IC. Rendered inside
 * MLStatusPanels, so desktop (MLOps Overview tab) and mobile (MobileMLOps)
 * show the same content; `compact` only changes density.
 */

import { Activity, FlaskConical, Info } from 'lucide-react'
import {
  formatIc, GATE_SHORT, gateVectorSummary, icBars,
  type ExperimentsStatus, type GateExperiment, type ShadowStatus,
} from '@/lib/mlopsStatus'

const OK = 'bg-emerald-500 dark:bg-emerald-400'
const BAD = 'bg-red-500/70 dark:bg-red-400/70'

function Section({ icon: Icon, title, right, compact, children }: {
  icon: typeof Info; title: string; right?: React.ReactNode; compact?: boolean; children: React.ReactNode
}) {
  return (
    <section className="bg-surface-raised border border-line-subtle rounded-xl overflow-hidden">
      <div className={`${compact ? 'px-3 py-2.5' : 'px-4 py-3'} border-b border-line-subtle flex items-center gap-2`}>
        <Icon className="w-4 h-4 text-cyan-500 dark:text-cyan-400 shrink-0" />
        <h3 className="text-xs font-semibold text-fg-primary uppercase tracking-wider flex-1">{title}</h3>
        {right}
      </div>
      <div className={compact ? 'p-3' : 'p-4'}>{children}</div>
    </section>
  )
}

function Empty({ text }: { text?: string | null }) {
  return (
    <div className="flex items-start gap-2 text-xs text-fg-muted leading-relaxed">
      <Info className="w-3.5 h-3.5 mt-0.5 shrink-0" />
      <p>{text || 'Nothing to show yet.'}</p>
    </div>
  )
}

/** Ten squares, one per gate condition, green = pass. Labelled for screen readers. */
export function GateVector({ vector }: { vector: boolean[] }) {
  const s = gateVectorSummary(vector)
  return (
    <div
      className="flex items-center gap-0.5 shrink-0"
      role="img"
      aria-label={`${s.passed} of ${s.total} gate checks passed${s.failed.length ? `; failed: ${s.failed.join(', ')}` : ''}`}
    >
      {vector.map((ok, i) => (
        <span key={i} title={`${GATE_SHORT[i] ?? i + 1}: ${ok ? 'pass' : 'fail'}`}
          className={`block w-2 h-3 rounded-[2px] ${ok ? OK : BAD}`} />
      ))}
    </div>
  )
}

function ExperimentRow({ e, compact }: { e: GateExperiment; compact?: boolean }) {
  const s = gateVectorSummary(e.gate_vector)
  const date = (e.created_at || '').slice(0, 10)
  return (
    <li className="py-2 border-b border-line-subtle last:border-0">
      <div className="flex items-center gap-2 text-xs">
        <code className="font-mono text-fg-primary min-w-0 flex-1 truncate">{e.best_variant || '--'}</code>
        <GateVector vector={e.gate_vector} />
        <span className="font-mono text-fg-secondary tabular-nums w-10 text-right shrink-0">{s.passed}/{s.total}</span>
        <span className={`text-[10px] px-1.5 py-0.5 rounded border font-semibold shrink-0 ${
          e.verdict === 'READY' ? 'text-emerald-500 border-emerald-500/30' : 'text-amber-600 dark:text-amber-400 border-amber-500/30'}`}>
          {e.verdict === 'READY' ? 'READY' : 'NOT READY'}
        </span>
      </div>
      <div className={`mt-1 text-[11px] text-fg-muted font-mono tabular-nums ${compact ? 'space-y-0.5' : 'flex flex-wrap gap-x-3'}`}>
        <span className="block sm:inline">IC {formatIc(e.mean_ic)} (t {e.ic_tstat !== null && e.ic_tstat !== undefined ? e.ic_tstat.toFixed(2) : '--'})</span>
        <span className="block sm:inline">placebo {formatIc(e.placebo_ic)}</span>
        <span className="block sm:inline">FF5-resid {formatIc(e.ff5_residual_ic)}</span>
        {e.robustness?.n_runs ? (
          <span className="block sm:inline">
            {e.robustness.n_runs} re-runs: {e.robustness.min_gates}–{e.robustness.max_gates}/10
            {e.robustness.ic_min !== undefined && e.robustness.ic_max !== undefined
              ? `, IC ${formatIc(e.robustness.ic_min, 3)}…${formatIc(e.robustness.ic_max, 3)}` : ''}
          </span>
        ) : null}
        <span className="block sm:inline">
          {e.source || 'local'}{date ? ` · ${date}` : ''}{e.n_symbols ? ` · ${e.n_symbols} names` : ''}
          {e.date_min && e.date_max ? ` · ${e.date_min.slice(0, 4)}–${e.date_max.slice(0, 4)}` : ''}
        </span>
      </div>
    </li>
  )
}

export function LiveIcChart({ shadow, compact }: { shadow: ShadowStatus; compact?: boolean }) {
  const W = 320
  const H = compact ? 72 : 96
  const { bars, zeroY, scale } = icBars(shadow.series, W, H)
  if (!bars.length) return <Empty text={shadow.empty_reason} />
  return (
    <div>
      <svg viewBox={`0 0 ${W} ${H}`} className="w-full h-auto" role="img"
        aria-label={`Live 20-day IC for ${bars.length} score dates, mean ${formatIc(shadow.mean_ic)}`}>
        <line x1={0} x2={W} y1={zeroY} y2={zeroY} className="stroke-line-subtle" strokeWidth={1} />
        {bars.map((b) => (
          <rect key={b.date} x={b.x} y={b.y} width={b.w} height={Math.max(b.h, 0.5)}
            className={b.positive ? 'fill-emerald-500/80' : 'fill-red-500/70'}>
            <title>{`${b.date}: IC ${formatIc(b.ic)}`}</title>
          </rect>
        ))}
      </svg>
      <p className="text-[10px] text-fg-muted pt-1 tabular-nums">
        {shadow.ic_days} closed windows · mean IC {formatIc(shadow.mean_ic)} · scale ±{scale.toFixed(2)}
        {shadow.model_id ? ` · ${shadow.model_id}` : ''}
      </p>
    </div>
  )
}

export default function GateExperimentsPanels({ experiments, shadow, compact }: {
  experiments?: ExperimentsStatus; shadow?: ShadowStatus; compact?: boolean
}) {
  if (!experiments && !shadow) return null
  const list = experiments?.experiments ?? []
  return (
    <div className={compact ? 'space-y-3' : 'grid grid-cols-1 lg:grid-cols-2 gap-4'}>
      <Section icon={FlaskConical} title="Gate experiments" compact={compact}
        right={list.length ? <span className="text-[10px] text-fg-muted font-mono">{list.length} runs</span> : null}>
        {list.length ? (
          <>
            <ul>{list.slice(0, compact ? 5 : 10).map((e) => <ExperimentRow key={e.id} e={e} compact={compact} />)}</ul>
            <p className="text-[10px] text-fg-muted pt-2 leading-relaxed">
              Squares = the 10 gate checks in order ({GATE_SHORT.join(', ')}); 8 required on every robustness re-run,
              IC mandatory. FF5-resid = IC against returns net of Fama-French 5-factor exposure (reported, not gated).
            </p>
            {experiments?.empty_reason && <p className="text-[10px] text-fg-muted pt-1">{experiments.empty_reason}</p>}
          </>
        ) : (
          <Empty text={experiments?.empty_reason || experiments?.error} />
        )}
      </Section>
      <Section icon={Activity} title="Shadow scorer · live IC" compact={compact}
        right={shadow?.last_score_date ? <span className="text-[10px] text-fg-muted font-mono">last {shadow.last_score_date}</span> : null}>
        {shadow ? <LiveIcChart shadow={shadow} compact={compact} /> : <Empty />}
        <p className="text-[10px] text-fg-muted pt-2 leading-relaxed">
          Scores are never served. An ML signal is only shown after a model passes the gate and has at least 3 months of live IC.
        </p>
      </Section>
    </div>
  )
}
