import { useEffect, useRef, useState } from 'react'
import axios from 'axios'
import type { AlertRecord } from '../../types/api'
import type { SupplierRow } from '../../types/overview'

type AltRow = {
  supplier_id?: string
  supplier_name?: string
  shared_material_count?: number
  similar_material_code_count?: number
  alternate_discovery_tier?: string
  pipeline_final_score?: number
  rank_score?: number
  country?: string
  live_risk?: { overall_risk_score?: number | null }
  alternate_inclusion_reason?: string
  pipeline_score_breakdown?: Record<string, unknown>
}

type SynthEntry = {
  recommendation: string
  business_impact: string
  production_impact?: string
  suggested_actions: string[]
  confidence_rationale: string
  confidence_0_100?: number
  clarification_questions?: string[]
}

type SynthResult = {
  overview: string
  alternates: Record<string, SynthEntry>
  source: string
}

type TrackedAlternateRow = {
  alternate_supplier_id?: string
  material_code?: string
  note?: string
  updated_at?: string
}

function normalizeMaterialCode(mc: string | undefined): string {
  return (mc ?? '').trim()
}

function scorePct(n: number | null | undefined): string {
  if (n == null || Number.isNaN(n)) return '—'
  let x = Number(n)
  if (x > 1) x /= 100
  return `${Math.round(Math.max(0, Math.min(1, x)) * 100)}%`
}

function nonEmpty(s: string | undefined): string {
  const t = s?.trim()
  return t && t.length > 0 ? t : ''
}

function NarrativeLoadingBlocks() {
  const pulse = 'h-2.5 rounded bg-slate-200/90 animate-pulse'
  return (
    <div className="space-y-5">
      <div className="flex items-center gap-2 text-sm text-slate-500">
        <div className="h-4 w-4 shrink-0 animate-spin rounded-full border-2 border-slate-300 border-t-indigo-500" />
        <span>Loading narrative…</span>
      </div>
      {(
        [
          'Why this alternate',
          'Business impact',
          'Production impact if selected',
          'Suggested actions',
        ] as const
      ).map((label) => (
        <div key={label}>
          <h4 className="text-[10px] font-bold uppercase tracking-wider text-slate-400 mb-2">{label}</h4>
          <div className="space-y-2">
            <div className={`${pulse} w-full`} />
            <div className={`${pulse} w-[92%]`} />
            <div className={`${pulse} w-[78%]`} />
            {label === 'Suggested actions' ? (
              <>
                <div className={`${pulse} w-[85%]`} />
                <div className={`${pulse} w-[70%]`} />
              </>
            ) : null}
          </div>
        </div>
      ))}
    </div>
  )
}

export default function AlternateSuppliersTable({
  focalSupplierId,
  focalRow,
  materialCode,
  rowById,
  refreshKey = 0,
  focalAlerts = [],
}: {
  focalSupplierId: string | null
  focalRow: SupplierRow | undefined
  materialCode?: string
  rowById: Map<string, SupplierRow>
  refreshKey?: number
  focalAlerts?: AlertRecord[]
}) {
  const [loading, setLoading] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [rows, setRows] = useState<AltRow[]>([])
  const [synth, setSynth] = useState<SynthResult | null>(null)
  const [synthLoading, setSynthLoading] = useState(false)
  const [expanded, setExpanded] = useState<string | null>(null)
  const [tracked, setTracked] = useState<TrackedAlternateRow[]>([])
  const [rankingRefresh, setRankingRefresh] = useState(0)
  const [acceptingId, setAcceptingId] = useState<string | null>(null)
  const [acceptNotice, setAcceptNotice] = useState<string | null>(null)
  const silentAlternatesRefetch = useRef(false)

  const mcKey = normalizeMaterialCode(materialCode)

  const loadTracked = () => {
    if (!focalSupplierId) {
      setTracked([])
      return
    }
    axios
      .get<{ tracked?: TrackedAlternateRow[] }>(
        `/api/supplier/${encodeURIComponent(focalSupplierId)}/tracked-alternate`,
      )
      .then((r) => {
        setTracked(Array.isArray(r.data.tracked) ? r.data.tracked : [])
      })
      .catch(() => setTracked([]))
  }

  useEffect(() => {
    loadTracked()
  }, [focalSupplierId])

  useEffect(() => {
    if (!focalSupplierId) { setRows([]); return }
    let cancel = false
    const silent = silentAlternatesRefetch.current
    silentAlternatesRefetch.current = false
    if (!silent) {
      setLoading(true)
      setErr(null)
    }
    const params = new URLSearchParams()
    params.set('full_pipeline', '1')
    params.set('limit', '200')
    params.set('live_cap', '15')
    params.set('explain', '1')
    if (materialCode) params.set('material_code', materialCode)
    axios
      .get<{
        alternates?: AltRow[]
        counts?: { raw_alternates?: number; after_risk_filter?: number }
        params?: { overall_risk_max?: number }
        discovery_note?: string
        materials_considered?: string[]
      }>(`/api/supplier/${encodeURIComponent(focalSupplierId)}/alternates?${params.toString()}`, {
        timeout: 120_000,
      })
      .then((r) => {
        if (cancel) return
        const list = Array.isArray(r.data.alternates) ? r.data.alternates : []
        setRows(list)
      })
      .catch((e) => {
        if (!cancel) {
          setErr(e?.response?.data?.error || e?.message || 'Failed to load alternates')
          setRows([])
        }
      })
      .finally(() => { if (!cancel) setLoading(false) })
    return () => { cancel = true }
  }, [focalSupplierId, materialCode, refreshKey, rankingRefresh])

  useEffect(() => {
    if (!focalSupplierId || rows.length === 0) { setSynth(null); return }
    let cancel = false
    setSynthLoading(true)
    axios
      .post<SynthResult>('/api/ai/synthesize/alternates', {
        focal_supplier_id: focalSupplierId,
        focal_alerts: focalAlerts.map((x) => ({
          title: x.title,
          severity: x.severity,
          alert_type: x.alert_type,
          body: x.body,
        })),
        alternates: rows.map((a) => ({
          supplier_id: a.supplier_id,
          supplier_name: a.supplier_name || rowById.get(String(a.supplier_id || ''))?.supplier_name || '',
          pipeline_final_score: a.pipeline_final_score,
          rank_score: a.rank_score,
          shared_material_count: a.shared_material_count,
          similar_material_code_count: a.similar_material_code_count,
          alternate_discovery_tier: a.alternate_discovery_tier,
          country: a.country,
          live_risk: a.live_risk,
        })),
      })
      .then((r) => {
        if (cancel) return
        const raw = r.data as SynthResult
        const alts = raw.alternates || {}
        const alternates = Object.fromEntries(
          Object.entries(alts).map(([k, v]) => [String(k).trim(), v as SynthEntry]),
        )
        setSynth({ ...raw, alternates })
      })
      .catch(() => { if (!cancel) setSynth(null) })
      .finally(() => { if (!cancel) setSynthLoading(false) })
    return () => { cancel = true }
  }, [focalSupplierId, rows, rowById, refreshKey, focalAlerts])

  if (!focalSupplierId) {
    return (
      <div className="rounded-2xl border border-dashed border-slate-200 bg-slate-50/80 px-4 py-8 text-center text-sm text-slate-500">
        No focal supplier selected.
      </div>
    )
  }

  const focalScore = typeof focalRow?.overall_risk_score === 'number' ? focalRow.overall_risk_score : null

  const isTrackedForContext = (altId: string) =>
    tracked.some((t) => {
      const aid = String(t.alternate_supplier_id || '').trim()
      const tmc = normalizeMaterialCode(t.material_code)
      if (aid !== altId) return false
      return tmc === mcKey
    })

  const handleAcceptSolution = (altId: string) => {
    if (!focalSupplierId || !altId) return
    setAcceptNotice(null)
    setAcceptingId(altId)
    axios
      .post(`/api/supplier/${encodeURIComponent(focalSupplierId)}/tracked-alternate`, {
        alternate_supplier_id: altId,
        material_code: mcKey,
        note: 'accepted_solution',
      })
      .then(() => {
        setAcceptNotice('Preference saved. This alternate is boosted in future rankings for this focal supplier.')
        loadTracked()
        silentAlternatesRefetch.current = true
        setRankingRefresh((n) => n + 1)
      })
      .catch((e) => {
        setAcceptNotice(
          e?.response?.data?.error || e?.message || 'Could not save preference.',
        )
      })
      .finally(() => setAcceptingId(null))
  }

  return (
    <div className="space-y-4">
      {loading && (
        <div className="flex items-center gap-2 py-4">
          <div className="h-4 w-4 animate-spin rounded-full border-2 border-slate-300 border-t-indigo-500" />
          <span className="text-sm text-slate-500">Loading alternates…</span>
        </div>
      )}
      {err && <p className="text-sm text-rose-600 py-2">{err}</p>}
      {acceptNotice && (
        <p
          className={`text-sm py-1.5 px-3 rounded-lg ${
            acceptNotice.startsWith('Preference saved')
              ? 'bg-emerald-50 text-emerald-800 border border-emerald-100'
              : 'bg-rose-50 text-rose-800 border border-rose-100'
          }`}
        >
          {acceptNotice}
        </p>
      )}
      {!loading && !err && rows.length === 0 && (
        <div className="rounded-lg border border-slate-200 bg-slate-50/90 px-3 py-4 text-center text-sm text-slate-600">
          <p className="font-medium text-slate-800">No alternates found</p>
          <p className="mt-1 text-xs text-slate-500">
            No other suppliers in the current dataset matched this focal with the active rules. Try Refresh data or adjust
            filters.
          </p>
        </div>
      )}

      {!loading && rows.length > 0 && (
        <div className="space-y-3">
          {rows.map((a) => {
            const sid = String(a.supplier_id || '')
            const name = rowById.get(sid)?.supplier_name || a.supplier_name || ''
            const entry = synth?.alternates?.[sid]
            const liveOv = a.live_risk?.overall_risk_score
            const batchOv = rowById.get(sid)?.overall_risk_score
            const altScore = typeof liveOv === 'number' ? liveOv : typeof batchOv === 'number' ? batchOv : null
            const isExpanded = expanded === sid
            const delta = focalScore != null && altScore != null ? focalScore - Number(altScore) : null
            const confNum = a.pipeline_final_score ?? a.rank_score
            const confDisplay = synthLoading
              ? '…'
              : typeof entry?.confidence_0_100 === 'number' && !Number.isNaN(entry.confidence_0_100)
                ? `${Math.round(entry.confidence_0_100)}%`
                : scorePct(confNum)
            const savedHere = isTrackedForContext(sid)

            return (
              <div
                key={sid}
                className={`rounded-xl border bg-white shadow-sm transition-all hover:shadow-md ${
                  savedHere ? 'border-emerald-300 ring-1 ring-emerald-100' : 'border-slate-200'
                }`}
              >
                <button
                  type="button"
                  onClick={() => setExpanded(isExpanded ? null : sid)}
                  className="w-full text-left px-4 py-3"
                >
                  <div className="flex items-center justify-between gap-3">
                    <div className="flex items-center gap-3 min-w-0">
                      <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-slate-100 text-xs font-bold text-slate-700">
                        #{rows.indexOf(a) + 1}
                      </div>
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className="font-mono text-sm font-semibold text-slate-900">{sid}</span>
                          {savedHere ? (
                            <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide text-emerald-800">
                              Accepted
                            </span>
                          ) : null}
                        </div>
                        {name && <p className="text-xs text-slate-500 truncate">{name}</p>}
                      </div>
                    </div>

                    <div className="flex items-center gap-4 shrink-0">
                      <div className="text-right">
                        <p className="text-[9px] font-bold uppercase tracking-wider text-slate-400" title="From AI narrative when loaded; rank blend while loading">
                          Confidence
                        </p>
                        <p className="text-sm font-bold tabular-nums text-slate-800">{confDisplay}</p>
                      </div>
                      {delta != null && (
                        <div className="text-right group relative">
                          <p className="text-[9px] font-bold uppercase tracking-wider text-slate-400">Risk Delta</p>
                          <p className={`text-sm font-bold tabular-nums ${delta >= 0 ? 'text-emerald-600' : 'text-rose-600'}`}>
                            {delta >= 0 ? '↓' : '↑'} {Math.abs(delta).toFixed(1)} pts
                          </p>
                          <div className="absolute bottom-full right-0 mb-1 hidden group-hover:block z-20 w-56 rounded-lg bg-slate-800 px-3 py-2 text-[11px] leading-relaxed text-white shadow-lg">
                            {delta >= 0
                              ? `This candidate’s risk score is ${Math.abs(delta).toFixed(1)} points lower than the focal supplier’s — switching would reduce overall risk exposure if qualifications hold.`
                              : `This candidate’s risk score is ${Math.abs(delta).toFixed(1)} points higher than the focal supplier’s.`}
                            <div className="absolute top-full right-4 border-4 border-transparent border-t-slate-800" />
                          </div>
                        </div>
                      )}
                      <div className="text-right">
                        <p className="text-[9px] font-bold uppercase tracking-wider text-slate-400">Materials</p>
                        <p className="text-sm font-semibold tabular-nums text-slate-800">
                          {a.shared_material_count ?? '—'}
                        </p>
                      </div>
                      <svg
                        className={`h-4 w-4 text-slate-400 transition-transform ${isExpanded ? 'rotate-180' : ''}`}
                        fill="none" viewBox="0 0 24 24" stroke="currentColor"
                      >
                        <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
                      </svg>
                    </div>
                  </div>
                </button>

                {isExpanded && (
                  <div className="border-t border-slate-100 px-4 py-4 space-y-4">
                    {synthLoading ? (
                      <NarrativeLoadingBlocks />
                    ) : !synth ? (
                      <p className="text-sm text-rose-600">
                        AI narrative could not be loaded. Check your connection and try expanding again or refresh the page.
                      </p>
                    ) : !entry ? (
                      <p className="text-sm text-slate-600">
                        No narrative was returned for this supplier. Try refreshing or contact support if it persists.
                      </p>
                    ) : (
                      <>
                        <div>
                          <h4 className="text-[10px] font-bold uppercase tracking-wider text-slate-500 mb-1.5">
                            Why this alternate
                          </h4>
                          <p className="text-sm leading-relaxed text-slate-700 whitespace-pre-wrap">
                            {nonEmpty(entry.recommendation) || '—'}
                          </p>
                        </div>

                        <div className="rounded-lg bg-gradient-to-r from-blue-50 to-indigo-50/50 px-3 py-2.5">
                          <h4 className="text-[10px] font-bold uppercase tracking-wider text-blue-600 mb-1.5">
                            Business impact
                          </h4>
                          <p className="text-sm leading-relaxed text-slate-700 whitespace-pre-wrap">
                            {nonEmpty(entry.business_impact) || '—'}
                          </p>
                        </div>

                        <div className="rounded-lg border border-amber-100 bg-amber-50/60 px-3 py-2.5">
                          <h4 className="text-[10px] font-bold uppercase tracking-wider text-amber-800 mb-1.5">
                            Production impact if selected
                          </h4>
                          <p className="text-sm leading-relaxed text-slate-700 whitespace-pre-wrap">
                            {nonEmpty(entry.production_impact) || '—'}
                          </p>
                        </div>

                        <div>
                          <h4 className="text-[10px] font-bold uppercase tracking-wider text-slate-500 mb-2">
                            Suggested actions
                          </h4>
                          {Array.isArray(entry.suggested_actions) && entry.suggested_actions.some((x) => nonEmpty(String(x))) ? (
                            <div className="space-y-1.5">
                              {entry.suggested_actions.map((act, i) => (
                                <div key={i} className="flex items-start gap-2">
                                  <span className="flex h-5 w-5 items-center justify-center rounded-full bg-emerald-100 text-[10px] font-bold text-emerald-700 shrink-0">
                                    {i + 1}
                                  </span>
                                  <p className="text-xs leading-relaxed text-slate-700 pt-0.5">{String(act).trim()}</p>
                                </div>
                              ))}
                            </div>
                          ) : (
                            <p className="text-sm text-slate-500">—</p>
                          )}
                        </div>

                        {nonEmpty(entry.confidence_rationale) ? (
                          <p className="text-[11px] text-slate-400 italic">{entry.confidence_rationale.trim()}</p>
                        ) : null}
                      </>
                    )}

                    <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 pt-2 border-t border-slate-100">
                      <p className="text-[11px] text-slate-500 leading-snug max-w-xl">
                        Accept solution records this alternate in SQLite for this focal supplier
                        {mcKey ? ` (material ${mcKey})` : ''}. Ranked lists and AI context use saved preferences; you can
                        accept again to refresh the stored note or add other alternates.
                      </p>
                      <button
                        type="button"
                        disabled={acceptingId !== null}
                        onClick={() => handleAcceptSolution(sid)}
                        className="shrink-0 rounded-lg px-4 py-2 text-sm font-semibold transition-colors bg-emerald-600 text-white hover:bg-emerald-700 disabled:opacity-60"
                      >
                        {acceptingId === sid
                          ? 'Saving…'
                          : savedHere
                            ? 'Accept again / update'
                            : 'Accept solution'}
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
