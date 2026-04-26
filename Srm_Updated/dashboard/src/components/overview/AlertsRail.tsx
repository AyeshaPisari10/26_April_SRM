import { useCallback, useEffect, useMemo, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import axios from 'axios'
import type { AlertRecord } from '../../types/api'
import type { SupplierRow } from '../../types/overview'

function normOverallLv(row: SupplierRow | undefined): string {
  if (!row) return ''
  const s = String(row.overall_risk_level ?? '').trim().toUpperCase()
  if (s === 'CRITICAL') return 'CRITICAL'
  return ''
}

function stableSyntheticAlertId(sid: string): number {
  let h = 0
  for (let i = 0; i < sid.length; i++) h = (h * 31 + sid.charCodeAt(i)) | 0
  return h >= 0 ? -h - 1 : h
}

function syntheticCriticalAlert(sid: string, row: SupplierRow | undefined): AlertRecord {
  const ov = row?.overall_risk_score
  const ps = typeof ov === 'number' && !Number.isNaN(ov) ? ov : 0
  return {
    id: stableSyntheticAlertId(sid),
    public_id: `synthetic-critical-${sid}`,
    supplier_id: sid,
    alert_type: 'AUTO',
    severity: 'critical',
    title: `${sid} — Overall CRITICAL`,
    body: 'Overall composite risk is CRITICAL. No separate sourcing rule fired yet — review alternates and mitigation.',
    status: 'open',
    risk_context_json: null,
    created_at: new Date().toISOString(),
    resolved_at: null,
    synthetic: true,
    priority_score: ps,
    priority_risk_score: typeof ov === 'number' ? ov : null,
  }
}

/** One row per overall-CRITICAL supplier; dedupe SQLite alerts; placeholder when no rule exists. */
function mergeCriticalRailAlerts(
  raw: AlertRecord[],
  supplierRowsById: Map<string, SupplierRow> | undefined,
  onlyForOverallCritical: boolean,
): AlertRecord[] {
  const critIds: string[] = []
  if (supplierRowsById?.size) {
    for (const [sid, row] of supplierRowsById) {
      if (normOverallLv(row) === 'CRITICAL') critIds.push(sid)
    }
  }

  if (onlyForOverallCritical && supplierRowsById && supplierRowsById.size > 0 && critIds.length === 0) {
    return []
  }

  const bySid = new Map<string, AlertRecord>()
  for (const a of raw) {
    const sid = String(a.supplier_id || '').trim()
    if (!sid) continue
    if (onlyForOverallCritical && critIds.length > 0 && !critIds.includes(sid)) continue
    const prev = bySid.get(sid)
    const pa = prev?.priority_score
    const pb = a.priority_score
    const na = typeof pa === 'number' && !Number.isNaN(pa) ? pa : -1
    const nb = typeof pb === 'number' && !Number.isNaN(pb) ? pb : -1
    if (!prev || nb > na) bySid.set(sid, a)
  }

  if (onlyForOverallCritical && critIds.length > 0) {
    for (const sid of critIds) {
      if (!bySid.has(sid)) {
        bySid.set(sid, syntheticCriticalAlert(sid, supplierRowsById?.get(sid)))
      }
    }
  }

  const list = Array.from(bySid.values())
  list.sort((a, b) => {
    const pa = a.priority_score != null && !Number.isNaN(Number(a.priority_score)) ? Number(a.priority_score) : -1
    const pb = b.priority_score != null && !Number.isNaN(Number(b.priority_score)) ? Number(b.priority_score) : -1
    return pb - pa
  })
  return list
}

function severityLabel(sev: string | null): string {
  const s = (sev || '').trim().toUpperCase()
  if (s === 'CRITICAL' || s === 'HIGH') return s
  if (!s) return 'ALERT'
  return s
}

function severityBadge(sev: string | null): string {
  const s = (sev || '').toLowerCase()
  if (s === 'critical') return 'bg-rose-100 text-rose-800'
  if (s === 'high') return 'bg-amber-100 text-amber-900'
  return 'bg-slate-100 text-slate-700'
}

function relTime(iso: string | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return '—'
  const sec = Math.max(0, (Date.now() - d.getTime()) / 1000)
  if (sec < 60) return 'just now'
  if (sec < 3600) return `${Math.floor(sec / 60)}m ago`
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ago`
  return `${Math.floor(sec / 86400)}d ago`
}

function shortWhen(iso: string | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleString(undefined, { dateStyle: 'short', timeStyle: 'short' })
}

/** Keep frozen AUTO alert prose aligned with the latest overview row when overall drifted. */
function reconcileAlertBodyOverallScore(body: string | null | undefined, liveOverall: number | undefined): string {
  const b = (body || '').trim()
  if (liveOverall == null || Number.isNaN(liveOverall)) return b
  return b.replace(
    /\boverall score of\s+\d+(?:\.\d+)?\/100/gi,
    `overall score of ${liveOverall.toFixed(1)}/100`,
  )
}

function numOrUndef(v: unknown): number | undefined {
  if (typeof v === 'number' && !Number.isNaN(v)) return v
  if (v != null && typeof v !== 'object' && !Number.isNaN(Number(v))) return Number(v)
  return undefined
}

function parseRiskContext(raw: string | null): Record<string, unknown> | null {
  if (!raw?.trim()) return null
  try { return JSON.parse(raw) as Record<string, unknown> } catch { return null }
}

/** Align synthetic CRITICAL placeholders with live overview so AI + pillar bars match the table. */
function buildSyntheticAlertContext(row: SupplierRow): Record<string, unknown> {
  const overall = numOrUndef(row.overall_risk_score)
  const perf = numOrUndef(row.performance_risk_score)
  const fin = numOrUndef(row.financial_risk_score)
  const geo = numOrUndef(row.geopolitical_risk_score)
  const dep = numOrUndef(row.dependency_risk_score)
  const variables: Record<string, number | undefined> = {
    overall,
    performance: perf,
    financial: fin,
    geo,
    dependency: dep,
  }
  const risk_levels: Record<string, string> = {
    overall: String(row.overall_risk_level ?? ''),
    performance: String(row.performance_risk_level ?? ''),
    financial: String(row.financial_risk_level ?? ''),
    geopolitical: String(row.geopolitical_risk_level ?? ''),
    dependency: String(row.dependency_risk_level ?? ''),
  }
  const pillar_breakdown: Record<string, number | undefined> = {
    performance: perf,
    financial: fin,
    geo,
    dependency: dep,
  }
  const ranked: [string, number][] = []
  if (typeof dep === 'number') ranked.push(['Dependency', dep])
  if (typeof fin === 'number') ranked.push(['Financial', fin])
  if (typeof perf === 'number') ranked.push(['Performance', perf])
  if (typeof geo === 'number') ranked.push(['Geopolitical', geo])
  ranked.sort((a, b) => b[1] - a[1])
  const primary_risk_driver = ranked.length ? ranked[0][0] : ''
  return {
    variables,
    risk_levels,
    pillar_breakdown,
    primary_risk_driver,
    summary:
      'Overall composite risk is CRITICAL. No separate sourcing rule fired yet — review alternates and mitigation.',
  }
}

function recommendedActionsList(): string[] {
  return [
    'Identify alternate suppliers and validate material overlap',
    'Enable dual sourcing or split awards where feasible',
    'Review contingency plans and safety stock for affected materials',
    'Monitor weekly until overall risk exits CRITICAL',
  ]
}

/** Single-pillar CRITICAL imbalance (executive scan). */
function pillarImbalanceInsight(row: SupplierRow | undefined): string | null {
  if (!row) return null
  const L = (v: unknown) => String(v ?? '').trim().toUpperCase()
  const perf = L(row.performance_risk_level)
  const fin = L(row.financial_risk_level)
  const geo = L(row.geopolitical_risk_level)
  const dep = L(row.dependency_risk_level)
  const isC = (x: string) => x === 'CRITICAL'
  const flags = [
    isC(perf) && 'operational',
    isC(fin) && 'financial',
    isC(geo) && 'geopolitical',
    isC(dep) && 'dependency',
  ].filter(Boolean) as string[]
  if (flags.length !== 1) return null
  const only = flags[0]
  const map: Record<string, string> = {
    dependency:
      'Only **dependency** is CRITICAL → elevated **single-point / concentration** failure risk. Prioritize dual sourcing and alternate qualification.',
    financial:
      'Only **financial** is CRITICAL → stress may be **balance-sheet / market** driven; tighten payment terms and monitor counterparties.',
    operational:
      'Only **operational** is CRITICAL → **execution / PO** risk dominates; focus on shipment assurance and quality containment.',
    geopolitical:
      'Only **geopolitical** is CRITICAL → **country / disruption** exposure dominates; validate logistics lanes and incident monitoring.',
  }
  return map[only] ?? null
}

function forwardRiskExposureLabel(
  row: SupplierRow | undefined,
  totalPoValue: number,
): { band: string; detail: string } {
  const lv = String(row?.overall_risk_level ?? '').toUpperCase()
  const highVal = totalPoValue >= 25_000_000
  if (lv === 'CRITICAL' && highVal) {
    return { band: 'CRITICAL exposure', detail: 'High open PO value with CRITICAL overall risk — treat as priority mitigation.' }
  }
  if (lv === 'CRITICAL') {
    return { band: 'HIGH exposure', detail: 'CRITICAL overall risk on forward commitments — escalation recommended.' }
  }
  if (lv === 'HIGH' && highVal) {
    return { band: 'ELEVATED exposure', detail: 'Material forward value with HIGH overall risk — schedule mitigation review.' }
  }
  return { band: 'Standard monitoring', detail: 'Forward PO exposure in line with routine review.' }
}

function disruptionImpactSimulation(row: SupplierRow | undefined): { production: string; altReadiness: string; impact: string } {
  const lv = String(row?.overall_risk_level ?? '').toUpperCase()
  const dep = String(row?.dependency_risk_level ?? '').toUpperCase()
  const prod = lv === 'CRITICAL' ? 'HIGH' : lv === 'HIGH' ? 'ELEVATED' : 'MODERATE'
  const alt = dep === 'CRITICAL' ? 'LOW' : dep === 'HIGH' ? 'MODERATE' : 'MODERATE'
  const impact = lv === 'CRITICAL' ? 'Severe' : lv === 'HIGH' ? 'Significant' : 'Moderate'
  return { production: prod, altReadiness: alt, impact }
}

function mitigationActionHint(row: SupplierRow | undefined, totalPoValue: number): string {
  const lv = String(row?.overall_risk_level ?? '').toUpperCase()
  if (lv === 'CRITICAL' && totalPoValue >= 25_000_000) {
    return '**Priority mitigation:** high forward value + CRITICAL risk — executive review and alternate activation.'
  }
  if (lv === 'CRITICAL') {
    return '**Action:** CRITICAL risk — accelerate alternate qualification and tighten delivery confirmations.'
  }
  return '**Action:** track execution; expand alternates if dates slip or scores worsen.'
}

function riskScoreDisplay(a: AlertRecord): string | null {
  // Match overview / Alternates panel: raw overall risk from batch merge.
  // priority_score is trend-adjusted (risk × factor) for queue ranking only — do not show as "risk score".
  const raw = a.priority_risk_score
  if (raw != null && !Number.isNaN(Number(raw))) return Number(raw).toFixed(1)
  if (a.priority_score == null || Number.isNaN(Number(a.priority_score))) return null
  return Number(a.priority_score).toFixed(1)
}

export default function AlertsRail({
  refreshKey,
  openCount,
  supplierRowsById,
  onlyForOverallCriticalSuppliers,
  /** ISO from overview meta — risk scores shown match this refresh (same as “Last updated”). */
  riskDataAsOfIso,
}: {
  refreshKey?: number
  openCount?: number
  supplierRowsById?: Map<string, SupplierRow>
  onlyForOverallCriticalSuppliers?: boolean
  riskDataAsOfIso?: string
}) {
  const [rawAlerts, setRawAlerts] = useState<AlertRecord[]>([])
  const [loading, setLoading] = useState(true)
  const [expandedId, setExpandedId] = useState<number | null>(null)
  const [, setTimeTick] = useState(0)

  useEffect(() => {
    const t = setInterval(() => setTimeTick((x) => x + 1), 30000)
    return () => clearInterval(t)
  }, [])

  useEffect(() => {
    let cancel = false
    queueMicrotask(() => {
      if (!cancel) setLoading(true)
    })
    axios
      .get<{ alerts: AlertRecord[] }>(
        '/api/alerts?status=open&limit=10000&include_priority=1&severity=critical',
        { timeout: 45_000 },
      )
      .then((r) => {
        if (cancel) return
        setRawAlerts(r.data.alerts ?? [])
      })
      .catch(() => {
        if (!cancel) setRawAlerts([])
      })
      .finally(() => {
        if (!cancel) setLoading(false)
      })
    return () => {
      cancel = true
    }
  }, [refreshKey])

  const alerts = useMemo(
    () => mergeCriticalRailAlerts(rawAlerts, supplierRowsById, Boolean(onlyForOverallCriticalSuppliers)),
    [rawAlerts, onlyForOverallCriticalSuppliers, supplierRowsById],
  )

  const showFullCardLoading = loading && alerts.length === 0

  useEffect(() => {
    setExpandedId((cur) => (cur != null && !alerts.some((x) => x.id === cur) ? null : cur))
  }, [alerts])

  const headerCount = loading ? '—' : openCount != null ? openCount : alerts.length

  return (
    <section
      id="critical-alerts"
      className="scroll-mt-4 rounded-2xl border border-slate-200/90 bg-white shadow-[0_4px_24px_rgba(15,23,42,0.06)] overflow-hidden"
    >
      <div className="border-b border-slate-100 px-5 py-4">
        <div className="flex items-center gap-3">
          <h2 className="text-xs font-bold uppercase tracking-[0.18em] text-slate-800">Alerts</h2>
          <span className="inline-flex min-h-5 min-w-5 items-center justify-center rounded-full bg-rose-600 px-1.5 text-[10px] font-bold tabular-nums text-white">
            {headerCount}
          </span>
        </div>
        <p className="mt-1 text-[10px] text-slate-500">
          One row per overall CRITICAL supplier (rule-based alert when available, otherwise a placeholder).
        </p>
        {loading && alerts.length > 0 ? (
          <p className="mt-1 text-[10px] text-slate-400">Updating rule-based alerts…</p>
        ) : null}
      </div>

      {showFullCardLoading ? (
        <div className="px-5 py-8 text-center text-sm text-slate-400">Loading…</div>
      ) : alerts.length === 0 ? (
        <div className="px-5 py-8 text-center text-sm text-slate-400">No critical alerts.</div>
      ) : (
        <div className="max-h-[420px] overflow-y-auto scrollbar-thin">
          <table className="w-full text-left text-sm">
            <thead className="sticky top-0 z-10 bg-slate-50/95 backdrop-blur-sm">
              <tr className="border-b border-slate-100 text-[10px] font-bold uppercase tracking-wider text-slate-500">
                <th className="py-2.5 pl-5 pr-2">Supplier</th>
                <th className="px-2 py-2.5">Severity</th>
                <th className="px-2 py-2.5">Risk Score</th>
                <th className="px-2 py-2.5 pr-5" title="Relative time since last portfolio refresh (updates every 30s)">
                  Updated
                </th>
              </tr>
            </thead>
            <tbody>
              {alerts.map((a) => {
                const isExpanded = expandedId === a.id
                const sid = String(a.supplier_id || '').trim()
                return (
                  <AlertTableRow
                    key={a.public_id || String(a.id)}
                    alert={a}
                    isExpanded={isExpanded}
                    onToggle={() => setExpandedId(isExpanded ? null : a.id)}
                    riskDataAsOfIso={riskDataAsOfIso}
                    supplierRow={sid ? supplierRowsById?.get(sid) : undefined}
                  />
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}


function AlertTableRow({
  alert: a,
  isExpanded,
  onToggle,
  riskDataAsOfIso,
  supplierRow,
}: {
  alert: AlertRecord
  isExpanded: boolean
  onToggle: () => void
  riskDataAsOfIso?: string
  supplierRow?: SupplierRow
}) {
  const score = riskScoreDisplay(a)
  const label = severityLabel(a.severity)
  const badge = severityBadge(a.severity)
  const storedCtx = useMemo(() => parseRiskContext(a.risk_context_json), [a.risk_context_json])
  const ctx = useMemo((): Record<string, unknown> | null => {
    if (a.synthetic) {
      if (supplierRow) return buildSyntheticAlertContext(supplierRow)
      return {
        summary: (a.body || '').trim() || 'Overall composite risk is CRITICAL.',
        variables: {},
        risk_levels: {},
        pillar_breakdown: {},
        primary_risk_driver: '',
      }
    }
    return storedCtx
  }, [a.synthetic, a.body, supplierRow, storedCtx])

  const driverLabel = ctx?.primary_risk_driver ? String(ctx.primary_risk_driver) : null
  const supplierName = String(a.title || '').replace(/^(CRITICAL|AUTO|MANUAL):?\s*/i, '').trim()
  const riskFresh = riskDataAsOfIso?.trim()
    ? relTime(riskDataAsOfIso)
    : '—'
  const tip = [
    riskDataAsOfIso?.trim()
      ? `Portfolio risk data refreshed ${relTime(riskDataAsOfIso)} (${shortWhen(riskDataAsOfIso) || riskDataAsOfIso}).`
      : '',
    a.created_at ? `Alert opened: ${relTime(a.created_at)} (${shortWhen(a.created_at) || '—'}).` : '',
    a.alert_type ? `Type: ${a.alert_type}.` : '',
  ]
    .filter(Boolean)
    .join(' ')

  return (
    <>
      <tr
        onClick={onToggle}
        className={`cursor-pointer border-b border-slate-50 transition-colors hover:bg-slate-50 ${isExpanded ? 'bg-slate-50/80' : ''}`}
      >
        <td className="py-3 pl-5 pr-2">
          <p className="font-mono text-xs font-semibold text-slate-900">{a.supplier_id || '—'}</p>
          <p className="mt-0.5 text-[11px] leading-tight text-slate-500 line-clamp-1">{supplierName || 'Alert'}</p>
        </td>
        <td className="px-2 py-3">
          <span className={`inline-block rounded px-1.5 py-0.5 text-[9px] font-bold uppercase ${badge}`}>{label}</span>
        </td>
        <td className="px-2 py-3 text-xs font-semibold tabular-nums text-slate-800">{score ?? '—'}</td>
        <td className="px-2 py-3 pr-5 text-[11px] text-slate-600" title={tip || undefined}>
          {riskFresh}
        </td>
      </tr>
      {isExpanded && (
        <tr>
          <td colSpan={4} className="border-b border-slate-100 bg-slate-50/60 px-5 py-4">
            <AlertExpandedContent alert={a} ctx={ctx} driverLabel={driverLabel} supplierRow={supplierRow} />
          </td>
        </tr>
      )}
    </>
  )
}


function PillarBar({ label, score, level }: { label: string; score: number; level: string }) {
  const barColor = level === 'CRITICAL' ? 'bg-rose-500' : level === 'HIGH' ? 'bg-amber-500' : level === 'MEDIUM' ? 'bg-yellow-400' : 'bg-emerald-500'
  const textColor = level === 'CRITICAL' ? 'text-rose-700' : level === 'HIGH' ? 'text-amber-700' : level === 'MEDIUM' ? 'text-yellow-700' : 'text-emerald-700'

  return (
    <div className="flex items-center gap-2">
      <span className="w-24 text-[11px] text-slate-600 shrink-0">{label}</span>
      <div className="flex-1 h-2.5 bg-slate-100 rounded-full overflow-hidden">
        <div className={`h-full rounded-full ${barColor}`} style={{ width: `${Math.min(score, 100)}%` }} />
      </div>
      <span className={`w-8 text-right text-[11px] font-bold tabular-nums ${textColor}`}>{score.toFixed(0)}</span>
      <span className={`text-[8px] font-bold uppercase px-1 py-0.5 rounded ${
        level === 'CRITICAL' ? 'bg-rose-100 text-rose-700' :
        level === 'HIGH' ? 'bg-amber-100 text-amber-800' :
        level === 'MEDIUM' ? 'bg-yellow-100 text-yellow-800' :
        'bg-emerald-100 text-emerald-700'
      }`}>{level}</span>
    </div>
  )
}


type PoBucket = { line_count?: number; distinct_po_count?: number; total_po_value?: number }

type PoForwardResponse = {
  line_count?: number
  distinct_po_count?: number
  total_po_value?: number
  months?: number
  window_start?: string
  window_end?: string
  buckets?: { next_30d?: PoBucket; d30_90d?: PoBucket; beyond_90d?: PoBucket }
  portfolio_forward_po_value_total?: number
  pct_of_forward_portfolio_po_value?: number | null
}

function AlertExpandedContent({
  alert: a,
  ctx,
  driverLabel,
  supplierRow,
}: {
  alert: AlertRecord
  ctx: Record<string, unknown> | null
  driverLabel: string | null
  supplierRow?: SupplierRow
}) {
  const navigate = useNavigate()
  const location = useLocation()
  const [narrative, setNarrative] = useState<string | null>(null)
  const [narrativeLoading, setNarrativeLoading] = useState(false)
  const [poFwd, setPoFwd] = useState<PoForwardResponse | null>(null)
  const [poFwdLoading, setPoFwdLoading] = useState(false)

  useEffect(() => {
    setNarrative(null)
  }, [a.id, a.supplier_id, supplierRow?.overall_risk_score, supplierRow?.financial_risk_score, ctx])

  const fetchNarrative = useCallback(() => {
    if (narrative || narrativeLoading || !ctx || !Object.keys(ctx).length) return
    setNarrativeLoading(true)
    const live = supplierRow
      ? {
          overall_risk_score: numOrUndef(supplierRow.overall_risk_score),
          financial_risk_score: numOrUndef(supplierRow.financial_risk_score),
          geopolitical_risk_score: numOrUndef(supplierRow.geopolitical_risk_score),
          performance_risk_score: numOrUndef(supplierRow.performance_risk_score),
          dependency_risk_score: numOrUndef(supplierRow.dependency_risk_score),
          spend_share_pct: numOrUndef(supplierRow.spend_share_pct),
          overall_risk_level: supplierRow.overall_risk_level,
        }
      : undefined
    axios
      .post<{ narrative: string }>('/api/ai/synthesize/alert', {
        risk_context: ctx,
        supplier_id: a.supplier_id,
        supplier_name: a.title?.replace(/^(CRITICAL|AUTO|MANUAL):?\s*/i, '').trim(),
        live_overview: live,
      })
      .then((r) => setNarrative(r.data.narrative))
      .catch(() => setNarrative(null))
      .finally(() => setNarrativeLoading(false))
  }, [a.supplier_id, a.title, ctx, narrative, narrativeLoading, supplierRow])

  useEffect(() => { fetchNarrative() }, [fetchNarrative])

  useEffect(() => {
    const sid = String(a.supplier_id || '').trim()
    if (!sid) {
      setPoFwd(null)
      return
    }
    let cancel = false
    setPoFwdLoading(true)
    axios
      .get<PoForwardResponse>(`/api/supplier/${encodeURIComponent(sid)}/po_forward_looking?months=6`, { timeout: 30_000 })
      .then((r) => {
        if (!cancel) setPoFwd(r.data ?? null)
      })
      .catch(() => {
        if (!cancel) setPoFwd(null)
      })
      .finally(() => {
        if (!cancel) setPoFwdLoading(false)
      })
    return () => {
      cancel = true
    }
  }, [a.supplier_id])

  const variables = (ctx?.variables || ctx?.scores_at_alert || {}) as Record<string, number>
  const levels = (ctx?.risk_levels || {}) as Record<string, string>
  const breakdown = (ctx?.pillar_breakdown || {}) as Record<string, number>
  const trendDir = ctx?.trend_direction ? String(ctx.trend_direction) : null
  const trendChange = typeof ctx?.trend_risk_change === 'number' ? ctx.trend_risk_change as number : null
  const overall =
    numOrUndef(supplierRow?.overall_risk_score) ??
    numOrUndef(variables.overall)

  const liveBreakdown = supplierRow
    ? {
        performance: numOrUndef(supplierRow.performance_risk_score),
        financial: numOrUndef(supplierRow.financial_risk_score),
        geo: numOrUndef(supplierRow.geopolitical_risk_score),
        dependency: numOrUndef(supplierRow.dependency_risk_score),
      }
    : null

  const pillarData = [
    { label: 'Dependency', key: 'dependency', levelKey: 'dependency' },
    { label: 'Financial', key: 'financial', levelKey: 'financial' },
    { label: 'Performance', key: 'performance', levelKey: 'performance' },
    { label: 'Geopolitical', key: 'geo', levelKey: 'geopolitical' },
  ]
    .map((p) => {
      const liveScore = liveBreakdown ? liveBreakdown[p.key as keyof typeof liveBreakdown] : undefined
      const snapScore = breakdown[p.key] ?? variables[p.key]
      const score = typeof liveScore === 'number' ? liveScore : snapScore ?? null
      return {
        ...p,
        score,
        level: (levels[p.levelKey] || levels[p.key] || '').toUpperCase(),
        live: typeof liveScore === 'number',
      }
    })
    .filter((p) => p.score !== null)
    .sort((a, b) => (b.score ?? 0) - (a.score ?? 0))

  const spend = numOrUndef(supplierRow?.spend_share_pct)

  const imbalanceLine = pillarImbalanceInsight(supplierRow)

  type PoFwdLoaded = {
    kind: 'loaded'
    mos: number
    orders: number
    lineItems: number
    money: string
    buckets: {
      n30: { orders: number; lines: number; valueLabel: string }
      n3090: { orders: number; lines: number; valueLabel: string }
      n90: { orders: number; lines: number; valueLabel: string }
    }
    riskExp: { band: string; detail: string }
    sim: { production: string; altReadiness: string; impact: string }
    pct: number | null | undefined
    actionHint: string
  }
  type PoFwdState = { kind: 'loading' } | { kind: 'absent' } | { kind: 'nodata'; mos: number } | PoFwdLoaded

  const poFwdContent: PoFwdState = (() => {
    if (poFwdLoading) return { kind: 'loading' }
    if (!poFwd) return { kind: 'absent' }
    const lineItems = typeof poFwd.line_count === 'number' ? poFwd.line_count : 0
    const orders = typeof poFwd.distinct_po_count === 'number' ? poFwd.distinct_po_count : 0
    const val = typeof poFwd.total_po_value === 'number' ? poFwd.total_po_value : 0
    const mos = typeof poFwd.months === 'number' ? poFwd.months : 6
    const money = new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(val)
    if (lineItems === 0 && val === 0) {
      return { kind: 'nodata', mos }
    }
    const b = poFwd.buckets
    const fmtB = (pb: PoBucket | undefined) => {
      const o = typeof pb?.distinct_po_count === 'number' ? pb.distinct_po_count : 0
      const li = typeof pb?.line_count === 'number' ? pb.line_count : 0
      const v = typeof pb?.total_po_value === 'number' ? pb.total_po_value : 0
      const m = new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(v)
      return { orders: o, lines: li, valueLabel: m }
    }
    const riskExp = forwardRiskExposureLabel(supplierRow, val)
    const sim = disruptionImpactSimulation(supplierRow)
    const pct = poFwd.pct_of_forward_portfolio_po_value
    return {
      kind: 'loaded',
      mos,
      orders,
      lineItems,
      money,
      buckets: {
        n30: fmtB(b?.next_30d),
        n3090: fmtB(b?.d30_90d),
        n90: fmtB(b?.beyond_90d),
      },
      riskExp,
      sim,
      pct,
      actionHint: mitigationActionHint(supplierRow, val),
    }
  })()

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-[10px] font-bold uppercase tracking-wider text-slate-500">Role</span>
        <span className="rounded-full bg-slate-800 px-2.5 py-0.5 text-[10px] font-semibold text-white">
          Senior Strategic Risk Analyst
        </span>
        {a.alert_type && (
          <span className="text-[10px] rounded-full border border-slate-200 bg-white px-2 py-0.5 font-medium text-slate-600">
            {a.alert_type}
          </span>
        )}
      </div>
      {a.body?.trim() && (
        <p className="text-xs leading-relaxed text-slate-600 border-l-2 border-rose-200 pl-3">
          {reconcileAlertBodyOverallScore(a.body, numOrUndef(supplierRow?.overall_risk_score))}
        </p>
      )}
      {a.synthetic && supplierRow?.overall_risk_score != null ? (
        <p className="text-[11px] text-slate-600">
          Overall {Number(supplierRow.overall_risk_score).toFixed(1)}/100 (live portfolio) · open the alternates panel for ranked substitutes.
        </p>
      ) : null}
      <div className="rounded-lg border border-slate-200 bg-white px-3 py-2.5 space-y-2">
        <p className="text-[10px] font-bold uppercase tracking-wider text-slate-600">Recommended actions</p>
        <ol className="list-decimal list-inside text-[11px] text-slate-700 space-y-1">
          {recommendedActionsList().map((t) => (
            <li key={t}>{t}</li>
          ))}
        </ol>
        {imbalanceLine ? (
          <p className="text-[11px] leading-relaxed text-amber-900 bg-amber-50/90 border border-amber-100 rounded-md px-2 py-1.5">
            <span className="font-bold">Insight · </span>
            {imbalanceLine.replace(/\*\*/g, '')}
          </p>
        ) : null}
      </div>

      {/* Why this alert */}
      <div>
        <div className="flex items-center gap-2 mb-2">
          <span className="text-[10px] font-bold uppercase tracking-wider text-rose-600">Why this alert?</span>
          {driverLabel && (
            <span className="text-[10px] rounded-full bg-rose-50 px-2 py-0.5 font-semibold text-rose-700">
              Driven by {driverLabel}
            </span>
          )}
        </div>

        {narrativeLoading ? (
          <div className="flex items-center gap-2 py-2">
            <div className="h-3 w-3 animate-spin rounded-full border-2 border-slate-200 border-t-rose-400" />
            <span className="text-xs text-slate-400">Generating explanation…</span>
          </div>
        ) : narrative ? (
          <div className="rounded-lg border border-slate-100 bg-white p-3">
            <p className="text-sm leading-relaxed text-slate-700 whitespace-pre-line">{narrative}</p>
          </div>
        ) : (
          <p className="text-sm text-slate-600">
            {a.supplier_id} breached the critical risk threshold
            {overall != null ? ` with an overall score of ${overall.toFixed(1)}/100` : ''}.
            {driverLabel ? ` The primary driver is ${driverLabel} risk.` : ''}
          </p>
        )}
      </div>

      {/* Pillar breakdown visual */}
      {pillarData.length > 0 && (
        <div>
          <p className="text-[10px] font-bold uppercase tracking-wider text-slate-500 mb-2">
            Risk breakdown {supplierRow ? '(live portfolio refresh)' : '(from alert snapshot)'}
          </p>
          <div className="space-y-2">
            {pillarData.map((p) => (
              <PillarBar key={p.key} label={p.label} score={p.score!} level={p.level || 'MEDIUM'} />
            ))}
          </div>
          {overall != null && (
            <div className="mt-2 flex items-center gap-2 pt-2 border-t border-slate-100">
              <span className="text-[11px] font-semibold text-slate-700">Overall</span>
              <span className="text-sm font-bold tabular-nums text-slate-900">{overall.toFixed(1)}/100</span>
              {trendDir && trendDir !== 'unknown' && (
                <span className={`text-[10px] font-semibold px-1.5 py-0.5 rounded-full ${
                  trendDir === 'improving' ? 'bg-emerald-50 text-emerald-700' :
                  trendDir === 'worsening' ? 'bg-rose-50 text-rose-700' :
                  'bg-slate-100 text-slate-600'
                }`}>
                  {trendDir === 'improving' ? '↓ Improving' : trendDir === 'worsening' ? '↑ Worsening' : '→ Stable'}
                  {trendChange != null && trendChange !== 0 ? ` (${trendChange > 0 ? '+' : ''}${trendChange.toFixed(1)})` : ''}
                </span>
              )}
            </div>
          )}
        </div>
      )}

      {poFwdContent.kind === 'nodata' ? (
        <div className="rounded-lg border border-indigo-100 bg-gradient-to-br from-indigo-50/80 to-white px-3 py-3 space-y-1">
          <p className="text-[10px] font-bold uppercase tracking-wider text-indigo-900">Forward purchase orders</p>
          <p className="text-xs text-slate-700">
            No scheduled PO lines with due dates in the next {poFwdContent.mos} months for this supplier in the enriched dataset.
          </p>
          <p className="text-[11px] text-slate-500">
            Confirm supplier IDs match the PO file and that <code className="text-[10px]">po_due_date</code> is populated.
          </p>
        </div>
      ) : null}
      {poFwdContent.kind === 'loaded' ? (
        <div className="rounded-lg border border-indigo-100 bg-gradient-to-br from-indigo-50/80 to-white px-3 py-3 space-y-3">
          <p className="text-[10px] font-bold uppercase tracking-wider text-indigo-900">Forward purchase orders</p>
          <div className="grid gap-2 sm:grid-cols-2">
            <div className="rounded-md border border-indigo-100/80 bg-white/90 p-2">
              <p className="text-[9px] font-bold uppercase text-indigo-800">Risk-weighted exposure</p>
              <p className="text-[11px] font-semibold text-slate-900 mt-1">{poFwdContent.riskExp.band}</p>
              <p className="text-[10px] text-slate-600 mt-0.5">{poFwdContent.riskExp.detail}</p>
              <p className="text-[11px] mt-2 tabular-nums">
                <span className="text-slate-500">Total value · </span>
                <span className="font-bold text-slate-900">{poFwdContent.money}</span>
              </p>
              <p className="text-[10px] text-slate-600">
                Overall ·{' '}
                <span className="font-semibold">{String(supplierRow?.overall_risk_level ?? '—').toUpperCase() || '—'}</span>
              </p>
            </div>
            <div className="rounded-md border border-indigo-100/80 bg-white/90 p-2">
              <p className="text-[9px] font-bold uppercase text-indigo-800">Portfolio context</p>
              {poFwdContent.pct != null ? (
                <p className="text-[11px] mt-1 text-slate-800">
                  <span className="font-bold tabular-nums text-indigo-900">{poFwdContent.pct}%</span> of total forward PO
                  value (all suppliers, same window){' '}
                  <span className="text-slate-500">— highlights concentration in open commitments.</span>
                </p>
              ) : (
                <p className="text-[11px] mt-1 text-slate-500">Portfolio share not available (no forward PO total).</p>
              )}
              {spend != null ? (
                <p className="text-[10px] text-slate-600 mt-1">
                  Overview spend share (filtered portfolio): <span className="font-semibold tabular-nums">{spend.toFixed(2)}%</span>
                </p>
              ) : null}
            </div>
          </div>
          <p className="text-[11px] text-slate-800">
            Next <strong>{poFwdContent.mos}</strong> months:{' '}
            <strong>{poFwdContent.orders}</strong> PO{poFwdContent.orders === 1 ? '' : 's'}, <strong>{poFwdContent.lineItems}</strong>{' '}
            line{poFwdContent.lineItems === 1 ? '' : 's'}, <strong>{poFwdContent.money}</strong> recorded value.
          </p>
          <div className="rounded-md border border-slate-100 bg-slate-50/80 p-2">
            <p className="text-[9px] font-bold uppercase text-slate-600 mb-1.5">Delivery risk window</p>
            <ul className="text-[10px] text-slate-700 space-y-1 tabular-nums">
              <li>
                Next 30 days: <strong>{poFwdContent.buckets.n30.orders}</strong> POs · {poFwdContent.buckets.n30.lines} lines ·{' '}
                {poFwdContent.buckets.n30.valueLabel}
              </li>
              <li>
                30–90 days: <strong>{poFwdContent.buckets.n3090.orders}</strong> POs · {poFwdContent.buckets.n3090.lines} lines ·{' '}
                {poFwdContent.buckets.n3090.valueLabel}
              </li>
              <li>
                &gt;90 days: <strong>{poFwdContent.buckets.n90.orders}</strong> POs · {poFwdContent.buckets.n90.lines} lines ·{' '}
                {poFwdContent.buckets.n90.valueLabel}
              </li>
            </ul>
          </div>
          <div className="rounded-md border border-rose-100 bg-rose-50/50 p-2">
            <p className="text-[9px] font-bold uppercase text-rose-900 mb-1">If disruption occurs (scenario)</p>
            <ul className="text-[10px] text-slate-800 space-y-0.5">
              <li>
                Production delay risk: <strong>{poFwdContent.sim.production}</strong>
              </li>
              <li>
                Alternate readiness: <strong>{poFwdContent.sim.altReadiness}</strong>
              </li>
              <li>
                Estimated impact: <strong>{poFwdContent.sim.impact}</strong>
              </li>
            </ul>
          </div>
          <p className="text-[11px] text-slate-700 leading-relaxed">{poFwdContent.actionHint.replace(/\*\*/g, '')}</p>
          <p className="text-[10px] text-slate-500">
            Amounts are exposure to reschedule / qualify alternates — not predicted loss. Use alternates for ranked substitutes.
          </p>
        </div>
      ) : null}
      {poFwdContent.kind === 'loading' ? (
        <div className="rounded-lg border border-indigo-100 bg-indigo-50/40 px-3 py-2 text-[11px] text-slate-600">Loading forward order exposure…</div>
      ) : null}

      {/* Loss / exposure */}
      <div className="rounded-lg border border-amber-100 bg-amber-50/50 px-3 py-2.5">
        <p className="text-[10px] font-bold uppercase tracking-wider text-amber-800 mb-1">If unaddressed</p>
        <p className="text-xs leading-relaxed text-slate-700">
          {spend != null
            ? `Roughly ${spend.toFixed(1)}% of spend in the current filtered view is tied to this supplier. Sustained failure could idle dependent production until alternates are qualified.`
            : 'Sustained critical supplier failure typically causes line stoppage, expedite costs, and revenue-at-risk until mitigation or alternate sourcing is in place.'}
        </p>
      </div>

      {/* Action button — hash opens & expands that focal in Alternates panel (CriticalAlternatesPanel) */}
      {a.supplier_id?.trim() && (
        <button
          type="button"
          onClick={() => {
            const id = String(a.supplier_id).trim()
            navigate({
              pathname: location.pathname,
              search: location.search,
              hash: `alternate-suppliers--${encodeURIComponent(id)}`,
            })
          }}
          className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-3 py-1.5 text-[11px] font-semibold text-white shadow-sm hover:bg-indigo-500 transition"
        >
          View alternates for {a.supplier_id} →
        </button>
      )}
    </div>
  )
}
