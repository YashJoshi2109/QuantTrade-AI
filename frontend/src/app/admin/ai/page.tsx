'use client'

import { BrainCircuit, CheckCircle2, Coins, Database, Timer, Zap } from 'lucide-react'
import {
  Bar, Card, CardSkeleton, Donut, ErrorBox, KpiCard, KpiSkeletonRow, LineSeries, Note, PageHeader, StatusPill, TableWrap, td, th,
  useAdminQuery, useAdminRange, Val,
} from '@/components/admin/AdminUI'
import { PlanRoutingCard } from '@/components/admin/PlanRoutingCard'
import { fmtCompact, fmtDate, fmtInt, fmtMs, fmtPct, fmtUsd, skipSummary } from '@/lib/admin'

const NOT_INSTR = 'Not instrumented yet: Copilot request metrics start with this release'

export default function AiPage() {
  const { range } = useAdminRange()
  const { data, error, refetch } = useAdminQuery<any>(`/ai?range=${range}`)
  const u = data?.usage
  const c = data?.copilot
  const tel = data?.telemetry
  const t = u?.totals || {}
  const p = u?.prior || {}
  const cReason = c && !c.requests ? (c.instrumented ? 'No Copilot requests in this range' : NOT_INSTR) : undefined
  const kp = (value: any, prior?: any, series?: number[], reason?: string) => ({
    value, prior, series, reason,
    delta_pct: typeof value === 'number' && typeof prior === 'number' && prior ? ((value - prior) / prior) * 100 : null,
  })

  return (
    <div className="mx-auto max-w-[1500px]">
      <PageHeader title="AI Observability" page="ai" exportData={data}
        subtitle="Every paid model call recorded by the AI guard, plus Copilot runtime quality from request traces (no prompt or answer text is stored)." />
      {error && <ErrorBox error={error} onRetry={() => refetch()} />}
      {!data ? <KpiSkeletonRow n={6} /> : (
        <div className="keep-cols grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
          <KpiCard label="Total requests" icon={<BrainCircuit className="h-4 w-4" />} data={kp(t.calls, p.calls, u.series.map((s: any) => s.calls))} format={fmtCompact} />
          <KpiCard label="Estimated model spend" icon={<Coins className="h-4 w-4" />} data={kp(t.cost_usd, p.cost_usd, u.series.map((s: any) => s.cost_usd))} format={(v) => fmtUsd(v)} accent="#f59e0b" invertDelta />
          <KpiCard label="p95 response latency" icon={<Timer className="h-4 w-4" />} data={kp(c.p95_ms, null, undefined, cReason)} format={fmtMs} accent="#8b5cf6" hint="Copilot, end to end" />
          <KpiCard label="Token consumption" icon={<Zap className="h-4 w-4" />} data={kp(t.calls == null ? null : (t.input_tokens || 0) + (t.output_tokens || 0), p.calls == null ? null : (p.input_tokens || 0) + (p.output_tokens || 0), u.series.map((s: any) => s.tokens))} format={fmtCompact} accent="#06b6d4" />
          <KpiCard label="RAG retrieval p95" icon={<Database className="h-4 w-4" />} data={kp(c.retrieval_p95_ms, null, undefined, cReason || (c.retrieval_p95_ms == null ? 'No retrieval calls in this range' : undefined))} format={fmtMs} accent="#ec4899" hint="filing search tools" />
          <KpiCard label="Request success" icon={<CheckCircle2 className="h-4 w-4" />} data={kp(c.success_rate, null, undefined, cReason)} format={(v) => fmtPct(v)} accent="#10b981" hint={t.calls ? `${fmtPct(t.errors / t.calls)} provider-call errors` : ''} />
        </div>
      )}
      {!data ? <div className="mt-4"><CardSkeleton rows={6} /></div> : (
        <>
          <div className="mt-4 grid gap-4 xl:grid-cols-3">
            <Card className="xl:col-span-2" title="Request activity" subtitle="Provider calls and spend per bucket">
              <LineSeries data={u.series} xKey="bucket" area lines={[{ key: 'calls', label: 'Calls', color: '#3b82f6' }]} />
            </Card>
            <Card title="Model routing" subtitle="Share of calls by model · provider">
              <Donut data={u.by_model.map((m: any) => ({ name: `${m.model} · ${m.provider}`, value: m.calls }))}
                center={<><div className="text-lg font-bold tabular-nums">{fmtCompact(t.calls)}</div><div className="text-[10px] text-slate-400">calls</div></>} />
            </Card>
          </div>

          <div className="mt-4 grid gap-4 xl:grid-cols-2">
            <Card title="AI quality and runtime controls" subtitle={c.collecting_since ? `From copilot_request_metrics, collecting since ${fmtDate(c.collecting_since)}` : NOT_INSTR}>
              <TableWrap>
                <thead><tr><th className={th}>Control</th><th className={th}>Value</th><th className={th}>Definition</th></tr></thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                  <Row k="Citation coverage" v={c.citation_coverage == null ? null : fmtPct(c.citation_coverage)} r={cReason} d="Answered requests with at least one source citation" />
                  <Row k="Retrieval empty-result rate" v={c.retrieval_empty_rate == null ? null : fmtPct(c.retrieval_empty_rate)} r={cReason || 'No retrieval calls'} d="Filing-search tool calls that returned no facts" />
                  <Row k="Provider fallback rate" v={c.fallback_rate == null ? null : fmtPct(c.fallback_rate)} r={cReason} d="Requests answered by a fallback model, not the primary" />
                  <Row k="Rate-limit errors" v={c.requests ? fmtInt(c.rate_limit_errors) : null} r={cReason} d="Requests stopped by the AI quota / budget guard" />
                  <Row k="Safety-filter events" v={c.requests ? fmtInt(c.safety_events) : null} r={cReason} d="Refusals or post-check policy flags" />
                  <Row k="First token p50" v={c.first_token_p50_ms == null ? null : fmtMs(c.first_token_p50_ms)} r={cReason} d="Time to first streamed token" />
                  <Row k="Copilot failures" v={c.requests ? `${fmtInt(c.failures)} of ${fmtInt(c.requests)}` : null} r={cReason} d="Requests that ended with an error" />
                </tbody>
              </TableWrap>
              <Note>Live ring (this API process, last {c.live_ring?.requests ?? 0} requests): error rate {c.live_ring?.error_rate == null ? '—' : fmtPct(c.live_ring.error_rate)}, p95 {fmtMs(c.live_ring?.p95_ms)}.</Note>
            </Card>
            <Card title="Budgets (today, live)" subtitle="Global, hourly, system and per-provider circuit breakers from the AI guard">
              {u.budgets?.daily_budget_usd == null ? <p className="text-xs text-slate-400"><Val v={null} reason={u.budgets?.reason} /> {u.budgets?.reason}</p> : (
                <div className="space-y-3 text-xs">
                  <Budget label="Global daily" spent={u.budgets.today_spent_usd} cap={u.budgets.daily_budget_usd} />
                  <Budget label="This hour" spent={u.budgets.this_hour_spent_usd} cap={u.budgets.hourly_budget_usd} />
                  <Budget label="System / background" spent={u.budgets.system_spent_usd} cap={u.budgets.system_budget_usd} />
                  {Object.entries(u.budgets.providers || {}).map(([k, v]: any) => <Budget key={k} label={k} spent={v.spent_usd} cap={v.budget_usd} />)}
                  <p className="text-[11px] text-slate-500">Counter store: {u.budgets.store}{u.budgets.paused ? <> · <StatusPill status="down" label={`paused: ${u.budgets.paused}`} /></> : ''}</p>
                </div>
              )}
            </Card>
          </div>

          <div className="mt-4 grid gap-4 xl:grid-cols-3">
            <Card className="xl:col-span-2" title="Copilot request telemetry" subtitle={tel?.collecting_since ? `From copilot_request_telemetry (requests that reached a model), collecting since ${fmtDate(tel.collecting_since)}` : 'Not instrumented yet: per-request telemetry starts with this release'}>
              <TableWrap>
                <thead><tr><th className={th}>Metric</th><th className={th}>p50</th><th className={th}>p95</th></tr></thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                  <PRow k="Time to first token" m={tel?.ttft_ms} f={fmtMs} r={telReason(tel)} />
                  <PRow k="Total latency" m={tel?.total_ms} f={fmtMs} r={telReason(tel)} />
                  <PRow k="Input tokens (incl. cached)" m={tel?.input_tokens} f={fmtCompact} r={telReason(tel)} />
                  <PRow k="Output tokens" m={tel?.output_tokens} f={fmtCompact} r={telReason(tel)} />
                  <PRow k="Cost per request" m={tel?.cost_usd} f={(v) => fmtUsd(v, 4)} r={telReason(tel)} />
                  <PRow k="Tool calls" m={tel?.tool_calls} f={fmtInt} r={telReason(tel)} />
                  <PRow k="Filing retrieval latency" m={tel?.retrieval_ms} f={fmtMs} r={telReason(tel) || 'No retrieval calls'} />
                </tbody>
              </TableWrap>
              <Note>
                {tel?.requests ? <>{fmtInt(tel.requests)} requests ({fmtInt(tel.deep_requests)} deep) · spend {fmtUsd(tel.total_cost_usd, 2)} · prompt-cache read share {tel.cache_read_share == null ? '—' : fmtPct(tel.cache_read_share)} · grounding failures {fmtPct(tel.grounding_failure_rate)} of requests (invalid citation or unverified number)</> : telReason(tel)}
              </Note>
            </Card>
            <Card title="Retrieval path" subtitle="Which filing retrieval served each request">
              <TableWrap><thead><tr><th className={th}>Path</th><th className={th}>Requests</th></tr></thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                  {!(tel?.retrieval_paths?.length) && <tr><td className={td} colSpan={2}>{telReason(tel) || 'No filing retrieval in this range'}</td></tr>}
                  {(tel?.retrieval_paths || []).map((p: any) => <tr key={p.path}><td className={td}>{p.path}</td><td className={td}>{fmtInt(p.requests)}</td></tr>)}
                </tbody></TableWrap>
              <Note>vector = Qdrant hybrid index · bm25_fallback = live EDGAR BM25 (index down or empty) · bm25_live = filing passage tools</Note>
            </Card>
          </div>

          <div className="mt-4 grid gap-4 xl:grid-cols-2">
            <Card title="By feature" subtitle="Calls and spend per product feature">
              <TableWrap><thead><tr><th className={th}>Feature</th><th className={th}>Calls</th><th className={th}>Cost</th></tr></thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                  {u.by_feature.length === 0 && <tr><td className={td} colSpan={3}>No calls in this range</td></tr>}
                  {u.by_feature.map((f: any) => <tr key={f.feature}><td className={td}>{f.feature}</td><td className={td}>{fmtInt(f.calls)}</td><td className={td}>{fmtUsd(f.cost_usd, 4)}</td></tr>)}
                </tbody></TableWrap>
            </Card>
            <Card title="Top users by AI spend" subtitle="In this range">
              <TableWrap><thead><tr><th className={th}>User</th><th className={th}>Calls</th><th className={th}>Tokens</th><th className={th}>Cost</th></tr></thead>
                <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                  {u.top_users.length === 0 && <tr><td className={td} colSpan={4}>No user calls in this range</td></tr>}
                  {u.top_users.map((r: any) => <tr key={r.user_id}><td className={td}><a href={`/admin/users?user=${r.user_id}`} className="font-semibold text-blue-600 dark:text-cyan-400">{r.username || `#${r.user_id}`}</a></td><td className={td}>{fmtInt(r.calls)}</td><td className={td}>{fmtCompact(r.tokens)}</td><td className={td}>{fmtUsd(r.cost_usd, 4)}</td></tr>)}
                </tbody></TableWrap>
            </Card>
          </div>
        </>
      )}
      <PlanRoutingCard />
      <BriefsCard />
    </div>
  )
}

/** Nightly AI stock brief job (GET /admin/ai/briefs): config, batch runs, cost, reject reasons. */
function BriefsCard() {
  const { data, error, refetch } = useAdminQuery<any>('/ai/briefs')
  const cfg = data?.config || {}
  const off = !cfg.enabled ? 'STOCK_BRIEFS_ENABLED=0' : !cfg.nightly_budget_usd ? 'STOCK_BRIEF_NIGHTLY_BUDGET_USD=0' : !cfg.anthropic_key ? 'ANTHROPIC_API_KEY missing' : null
  return (
    <div className="mt-4">
      <Card title="Nightly AI stock briefs" subtitle="Message Batches job after the US close; only briefs that pass the citation and numeric-grounding postcheck are published">
        {error && <ErrorBox error={error} onRetry={() => refetch()} />}
        {!data ? <CardSkeleton rows={3} /> : (
          <>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-600 dark:text-slate-300">
              <StatusPill status={off ? 'down' : 'ok'} label={off ? `Off: ${off}` : 'Enabled'} />
              <span>Model <b>{cfg.model}</b> · effort {cfg.effort}</span>
              <span>Budget {fmtUsd(cfg.nightly_budget_usd)}/night · max {fmtInt(cfg.max_symbols)} symbols</span>
              <span>Published (7d) <b>{fmtInt(data.published_symbols_7d)}</b> symbols</span>
              <span>Cost (30d) <b>{fmtUsd(data.cost_30d_usd, 4)}</b></span>
            </div>
            <TableWrap>
              <thead><tr>{['Started', 'Status', 'Batch', 'Considered', 'Submitted', 'Unchanged', 'Published', 'Rejected', 'Errored', 'Reserved', 'Cost', 'Note'].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
              <tbody className="divide-y divide-slate-100 dark:divide-slate-800/70">
                {data.runs.length === 0 && <tr><td className={td} colSpan={12}>No runs yet</td></tr>}
                {data.runs.map((r: any) => (
                  <tr key={r.id}>
                    <td className={td}>{fmtDate(r.started_at)}</td>
                    <td className={td}><StatusPill status={r.status === 'ended' ? 'ok' : r.status === 'failed' ? 'down' : 'degraded'} label={r.status} /></td>
                    <td className={`${td} font-mono text-[11px]`}>{r.batch_id || '—'}</td>
                    <td className={td}>{fmtInt(r.considered)}</td>
                    <td className={td}>{fmtInt(r.submitted)}</td>
                    <td className={td}>{fmtInt(r.unchanged)}</td>
                    <td className={td}>{fmtInt(r.published)}</td>
                    <td className={td}>{fmtInt(r.rejected)}</td>
                    <td className={td}>{fmtInt(r.errored)}</td>
                    <td className={td}>{fmtUsd(r.reserved_usd, 4)}</td>
                    <td className={td}>{fmtUsd(r.cost_usd, 4)}</td>
                    <td className={`${td} whitespace-normal text-slate-500`}>
                      {r.note || ''}
                      {skipSummary(r.skip_reasons) && <span className="block text-[11px]">Skipped: {skipSummary(r.skip_reasons)}</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </TableWrap>
            {data.top_reject_reasons?.length > 0 && (
              <Note>Top reject reasons (30d): {data.top_reject_reasons.map((x: any) => `${x.reason} (${x.count})`).join(' · ')}</Note>
            )}
          </>
        )}
      </Card>
    </div>
  )
}

function telReason(tel: any): string | undefined {
  if (!tel) return 'Not instrumented yet'
  return tel.requests ? undefined : (tel.instrumented ? 'No Copilot model requests in this range' : 'Not instrumented yet: per-request telemetry starts with this release')
}

function PRow({ k, m, f, r }: { k: string; m?: { p50: number | null; p95: number | null }; f: (v: number) => string; r?: string }) {
  const show = (v: number | null | undefined) => (v == null ? null : f(v))
  return <tr><td className={td}>{k}</td><td className={`${td} font-semibold tabular-nums`}><Val v={show(m?.p50)} reason={r} /></td><td className={`${td} font-semibold tabular-nums`}><Val v={show(m?.p95)} reason={r} /></td></tr>
}

function Row({ k, v, r, d }: { k: string; v: string | null; r?: string; d: string }) {
  return <tr><td className={td}>{k}</td><td className={`${td} font-semibold`}><Val v={v} reason={r} /></td><td className={`${td} whitespace-normal text-slate-500 dark:text-slate-400`}>{d}</td></tr>
}

function Budget({ label, spent, cap }: { label: string; spent: number; cap: number }) {
  return (
    <div>
      <div className="mb-1 flex justify-between"><span className="capitalize">{label}</span><span className="tabular-nums text-slate-500">{fmtUsd(spent, 4)} / {fmtUsd(cap)}</span></div>
      <Bar value={spent || 0} max={cap || 0} color={cap && spent / cap > 0.8 ? '#ef4444' : '#3b82f6'} />
    </div>
  )
}
