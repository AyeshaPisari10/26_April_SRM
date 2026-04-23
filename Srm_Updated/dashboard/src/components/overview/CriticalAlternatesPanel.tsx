import { useEffect, useMemo, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import axios from 'axios'
import AlternateSuppliersTable from './AlternateSuppliersTable'
import type { AlertRecord } from '../../types/api'
import type { SupplierRow } from '../../types/overview'

function normLevel(raw: unknown): string {
  if (raw == null || raw === '') return ''
  const s = String(raw).trim().toUpperCase()
  if (['LOW', 'MEDIUM', 'HIGH', 'CRITICAL'].includes(s)) return s
  return ''
}

function scoreNum(row: SupplierRow, field: keyof SupplierRow): number | null {
  const v = row[field]
  if (typeof v === 'number' && !Number.isNaN(v)) return v
  if (v != null && v !== '' && typeof v !== 'object' && !Number.isNaN(Number(v))) return Number(v)
  return null
}

export default function CriticalAlternatesPanel({
  filteredRows,
  rowById,
  refreshKey = 0,
  openAlertsForPortfolio,
}: {
  filteredRows: SupplierRow[]
  rowById: Map<string, SupplierRow>
  refreshKey?: number
  /** Open alert records for matching focal suppliers — passed into alternate AI synthesis */
  openAlertsForPortfolio?: AlertRecord[]
}) {
  const location = useLocation()
  const prevHashRef = useRef<string | undefined>(undefined)
  /** Set when hash targets a focal; cleared once that focal appears in `focals` and we expand (handles async overview). */
  const pendingDeepLinkFocalRef = useRef<string | null>(null)
  const [expandedFocal, setExpandedFocal] = useState<string | null>(null)

  const criticalSorted = useMemo(() => {
    return filteredRows
      .filter((r) => normLevel(r.overall_risk_level) === 'CRITICAL')
      .sort((a, b) => {
        const sa = scoreNum(a, 'overall_risk_score')
        const sb = scoreNum(b, 'overall_risk_score')
        if (sa != null && sb != null && sa !== sb) return sb - sa
        if (sa != null && sb == null) return -1
        if (sa == null && sb != null) return 1
        return String(a.supplier_id).localeCompare(String(b.supplier_id))
      })
  }, [filteredRows])

  const focals = useMemo(
    () =>
      criticalSorted
        .map((x) => String(x.supplier_id ?? '').trim())
        .filter(Boolean),
    [criticalSorted],
  )

  /**
   * Deep-link from alert "View alternates" — hash: #alternate-suppliers--V110
   * Pending ref covers the case where the hash updates before CRITICAL focals are in `focals`.
   */
  useEffect(() => {
    const raw = (location.hash || '').replace(/^#/, '')
    const prefix = 'alternate-suppliers--'
    const fromHash = raw.startsWith(prefix)
      ? decodeURIComponent(raw.slice(prefix.length)).trim()
      : ''
    const hashChanged = prevHashRef.current !== location.hash
    prevHashRef.current = location.hash

    if (hashChanged && fromHash) {
      pendingDeepLinkFocalRef.current = fromHash
    }
    if (hashChanged && !fromHash) {
      pendingDeepLinkFocalRef.current = null
    }

    let rowScrollTimer: ReturnType<typeof setTimeout> | undefined

    if (fromHash) {
      document.getElementById('alternate-suppliers')?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }

    let openId: string | null = null
    const pending = pendingDeepLinkFocalRef.current
    if (pending && focals.includes(pending)) {
      pendingDeepLinkFocalRef.current = null
      openId = pending
    }

    setExpandedFocal((cur) => {
      let next: string | null = cur
      if (openId) {
        next = openId
      }
      if (next && !focals.includes(String(next))) {
        next = null
      }
      return next
    })

    if (openId) {
      rowScrollTimer = window.setTimeout(() => {
        document.getElementById(`alternate-focal-${openId}`)?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
      }, 200)
    }

    return () => {
      if (rowScrollTimer) window.clearTimeout(rowScrollTimer)
    }
  }, [location.hash, focals])

  const alertsByFocal = useMemo(() => {
    const m = new Map<string, AlertRecord[]>()
    for (const a of openAlertsForPortfolio ?? []) {
      const sid = String(a.supplier_id || '').trim()
      if (!sid) continue
      const prev = m.get(sid) ?? []
      prev.push(a)
      m.set(sid, prev)
    }
    return m
  }, [openAlertsForPortfolio])

  const focalsKey = useMemo(() => focals.join('\u0001'), [focals])
  const [altCounts, setAltCounts] = useState<Record<string, number | null>>({})

  useEffect(() => {
    if (focals.length === 0) return
    let cancel = false
    setAltCounts(Object.fromEntries(focals.map((id) => [id, null])))
    axios
      .post<{ counts?: Record<string, number> }>(
        '/api/alternates/counts',
        { supplier_ids: focals },
        { timeout: 120_000 },
      )
      .then((r) => {
        if (cancel) return
        const c = r.data.counts ?? {}
        setAltCounts(
          Object.fromEntries(
            focals.map((id) => [id, typeof c[id] === 'number' && !Number.isNaN(c[id]) ? c[id] : 0]),
          ),
        )
      })
      .catch(() => {
        if (!cancel) setAltCounts(Object.fromEntries(focals.map((id) => [id, 0])))
      })
    return () => {
      cancel = true
    }
  }, [focalsKey, refreshKey])

  if (focals.length === 0) {
    return (
      <div
        id="alternate-suppliers"
        className="scroll-mt-4 rounded-2xl border border-slate-200/90 bg-white shadow-[0_4px_24px_rgba(15,23,42,0.06)] overflow-hidden"
      >
        <div className="flex items-center gap-3 border-b border-slate-100 px-5 py-4">
          <h2 className="text-xs font-bold uppercase tracking-[0.18em] text-slate-800">Alternates</h2>
          <span className="inline-flex min-h-5 min-w-5 items-center justify-center rounded-full bg-indigo-600 px-1.5 text-[10px] font-bold tabular-nums text-white">0</span>
        </div>
        <div className="px-5 py-8 text-center text-sm text-slate-400">No critical suppliers in the current filters — no alternates to rank.</div>
      </div>
    )
  }

  return (
    <section
      id="alternate-suppliers"
      className="scroll-mt-4 rounded-2xl border border-slate-200/90 bg-white shadow-[0_4px_24px_rgba(15,23,42,0.06)] overflow-hidden"
    >
      <div className="border-b border-slate-100 px-5 py-4">
        <div className="flex items-center gap-3">
          <h2 className="text-xs font-bold uppercase tracking-[0.18em] text-slate-800">Alternates</h2>
          <span className="inline-flex min-h-5 min-w-5 items-center justify-center rounded-full bg-indigo-600 px-1.5 text-[10px] font-bold tabular-nums text-white">
            {focals.length}
          </span>
        </div>
      </div>

      <div className="max-h-[520px] overflow-y-auto scrollbar-thin">
        <table className="w-full text-left text-sm">
          <thead className="sticky top-0 z-10 bg-slate-50/95 backdrop-blur-sm">
            <tr className="border-b border-slate-100 text-[10px] font-bold uppercase tracking-wider text-slate-500">
              <th className="py-2.5 pl-5 pr-2">Focal supplier</th>
              <th className="px-2 py-2.5">Overall score</th>
              <th className="px-2 py-2.5">No. alternates</th>
              <th className="px-2 py-2.5 pr-5 w-10" aria-label="Expand" />
            </tr>
          </thead>
          <tbody>
            {focals.map((fid) => {
              const row = rowById.get(fid)
              const overall = row ? scoreNum(row, 'overall_risk_score') : null
              const isExpanded = expandedFocal === fid

              return (
                <FocalTableRow
                  key={fid}
                  fid={fid}
                  name={row?.supplier_name}
                  score={overall}
                  altCount={altCounts[fid] ?? null}
                  isExpanded={isExpanded}
                  onToggle={() => setExpandedFocal(isExpanded ? null : fid)}
                  row={row}
                  rowById={rowById}
                  refreshKey={refreshKey}
                  focalAlerts={alertsByFocal.get(fid) ?? []}
                />
              )
            })}
          </tbody>
        </table>
      </div>
    </section>
  )
}

function FocalTableRow({
  fid,
  name,
  score,
  altCount,
  isExpanded,
  onToggle,
  row,
  rowById,
  refreshKey,
  focalAlerts,
}: {
  fid: string
  name?: string
  score: number | null
  altCount: number | null
  isExpanded: boolean
  onToggle: () => void
  row: SupplierRow | undefined
  rowById: Map<string, SupplierRow>
  refreshKey: number
  focalAlerts: AlertRecord[]
}) {
  return (
    <>
      <tr
        id={`alternate-focal-${fid}`}
        onClick={onToggle}
        className={`cursor-pointer border-b border-slate-50 transition-colors hover:bg-slate-50 ${isExpanded ? 'bg-slate-50/80' : ''}`}
      >
        <td className="py-3 pl-5 pr-2">
          <p className="font-mono text-xs font-semibold text-slate-900">{fid}</p>
          {name && <p className="mt-0.5 text-[11px] text-slate-500 leading-tight break-words">{name}</p>}
        </td>
        <td className="px-2 py-3 text-xs font-semibold tabular-nums text-slate-800">
          {score != null ? score.toFixed(1) : '—'}
        </td>
        <td className="px-2 py-3 text-xs font-semibold tabular-nums text-slate-800">
          {altCount === null ? '…' : altCount}
        </td>
        <td className="px-2 py-3 pr-5">
          <svg
            className={`h-4 w-4 text-slate-400 transition-transform ${isExpanded ? 'rotate-180' : ''}`}
            fill="none" viewBox="0 0 24 24" stroke="currentColor"
          >
            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
          </svg>
        </td>
      </tr>
      {isExpanded && (
        <tr>
          <td colSpan={4} className="border-b border-slate-100 bg-slate-50/60 px-5 py-4">
            <AlternateSuppliersTable
              focalSupplierId={fid}
              focalRow={row}
              rowById={rowById}
              refreshKey={refreshKey}
              focalAlerts={focalAlerts}
            />
          </td>
        </tr>
      )}
    </>
  )
}
