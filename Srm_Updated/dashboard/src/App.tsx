import { useState, useEffect, useCallback, useRef, startTransition } from 'react'
import { Routes, Route, useLocation, Navigate, useNavigate } from 'react-router-dom'
import axios from 'axios'
import AppSidebar from './components/AppSidebar'
import AssistantDock from './components/AssistantDock'
import LandingTab from './tabs/LandingTab'
import AnalysisTab from './tabs/AnalysisTab'
import type { OverviewResponse } from './types/overview'

function formatRefreshedAt(iso: string | undefined): string {
  if (!iso) return '—'
  try {
    const d = new Date(iso)
    if (Number.isNaN(d.getTime())) return '—'
    return d.toLocaleString(undefined, {
      dateStyle: 'medium',
      timeStyle: 'medium',
    })
  } catch {
    return '—'
  }
}

function OpenAssistantRoute({ onOpen }: { onOpen: () => void }) {
  const navigate = useNavigate()
  useEffect(() => {
    onOpen()
    navigate('/', { replace: true })
  }, [navigate, onOpen])
  return (
    <div className="flex min-h-[40vh] items-center justify-center text-sm text-slate-500">Opening assistant…</div>
  )
}

export default function App() {
  const location = useLocation()
  const [overview, setOverview] = useState<OverviewResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [openAlertCount, setOpenAlertCount] = useState(0)
  const [alertsRailKey, setAlertsRailKey] = useState(0)
  const [navOpen, setNavOpen] = useState(false)
  const [assistantOpen, setAssistantOpen] = useState(false)
  const openAssistant = useCallback(() => setAssistantOpen(true), [])
  /** Supplier IDs matching landing-page filters; auto-scan after refresh uses this scope. */
  const alertScanScopeIdsRef = useRef<string[] | null>(null)
  const overviewFetchGen = useRef(0)
  const prefetchedOverviewRef = useRef<{
    data: OverviewResponse
    path: string
    scopeKey: string
  } | null>(null)
  const prefetchDisabled = import.meta.env.VITE_SRM_DISABLE_OVERVIEW_PREFETCH === '1'
  const setAlertScanScope = useCallback((ids: string[]) => {
    alertScanScopeIdsRef.current = ids
  }, [])

  const scopeKeyForPrefetch = useCallback(() => {
    const s = alertScanScopeIdsRef.current
    if (s == null) return ''
    return [...s].sort().join('\u0001')
  }, [])

  const loadOverview = useCallback(
    (refresh = false, opts?: { supplierIds?: string[]; quick?: boolean; silent?: boolean }) => {
      overviewFetchGen.current += 1
      const gen = overviewFetchGen.current
      const qs = new URLSearchParams()
      if (refresh) qs.set('refresh', '1')
      if (opts?.supplierIds && opts.supplierIds.length > 0) qs.set('supplier_ids', opts.supplierIds.join(','))
      /** Skip live yfinance/weather/news — use analytics_output batch scores only (fast, no 429s). */
      if (opts?.quick) qs.set('live_fin_geo', 'false')
      const q = qs.toString()
      const url = q ? `/api/overview?${q}` : '/api/overview'
      return axios.get<OverviewResponse>(url).then((r) => {
        if (overviewFetchGen.current !== gen) return r.data
        if (!opts?.silent) setOverview(r.data)
        return r.data
      })
    },
    [],
  )

  useEffect(() => {
    loadOverview(false, { quick: true })
      .catch(() => {})
      .finally(() => setLoading(false))
  }, [loadOverview])

  useEffect(() => {
    const n =
      overview?.suppliers?.filter(
        (r) => String(r.overall_risk_level ?? '').trim().toUpperCase() === 'CRITICAL',
      ).length ?? 0
    setOpenAlertCount(n)
  }, [overview])

  useEffect(() => {
    startTransition(() => {
      setNavOpen(false)
    })
  }, [location.pathname])

  useEffect(() => {
    const mq = window.matchMedia('(min-width: 1024px)')
    const onChange = () => {
      if (mq.matches) setNavOpen(false)
    }
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])

  useEffect(() => {
    if (navOpen) {
      const prev = document.body.style.overflow
      document.body.style.overflow = 'hidden'
      return () => {
        document.body.style.overflow = prev
      }
    }
    return undefined
  }, [navOpen])

  /** Batch-only rebuild (no live fin/geo). Landing “Refresh data” uses handleFetchLiveRefresh for live pulls. */
  const reloadOverview = useCallback(() => loadOverview(true, { quick: true }), [loadOverview])

  const handleFetchLiveRefresh = useCallback(() => {
    if (refreshing) return
    const scope = alertScanScopeIdsRef.current
    /** Only narrow overview to landing filters when Refresh is clicked on the overview itself. */
    const useLandingScope =
      location.pathname === '/' && scope != null && scope.length > 0
    const payload =
      location.pathname === '/' && scope && scope.length > 0 ? { supplier_ids: scope } : {}
    const sk = scopeKeyForPrefetch()
    const cached = prefetchedOverviewRef.current
    if (
      cached &&
      location.pathname === cached.path &&
      sk === cached.scopeKey
    ) {
      /* Invalidate any in-flight /api/overview response so it cannot overwrite this snapshot. */
      overviewFetchGen.current += 1
      setOverview(cached.data)
      prefetchedOverviewRef.current = null
      setAlertsRailKey((k) => k + 1)
      axios.post('/api/alerts/auto-scan', payload).catch(() => {})
      if (!prefetchDisabled) {
        const sc = alertScanScopeIdsRef.current
        const scopeHere =
          location.pathname === '/' && sc != null && sc.length > 0 ? sc : null
        const p2 = scopeHere
          ? loadOverview(true, { supplierIds: scopeHere, silent: true })
          : loadOverview(true, { silent: true })
        p2
          .then((data) => {
            prefetchedOverviewRef.current = {
              data,
              path: location.pathname,
              scopeKey: scopeKeyForPrefetch(),
            }
          })
          .catch(() => {})
      }
      return
    }

    setRefreshing(true)
    const p =
      useLandingScope && scope
        ? loadOverview(true, { supplierIds: scope })
        : loadOverview(true)
    p.then(() => axios.post('/api/alerts/auto-scan', payload))
      .catch(() => {})
      .finally(() => {
        setRefreshing(false)
        setAlertsRailKey((k) => k + 1)
        if (prefetchDisabled) return
        const sc = alertScanScopeIdsRef.current
        const pathNow = location.pathname
        const scopePrefetch = pathNow === '/' && sc != null && sc.length > 0 ? sc : null
        const p2 = scopePrefetch
          ? loadOverview(true, { supplierIds: scopePrefetch, silent: true })
          : loadOverview(true, { silent: true })
        p2
          .then((data) => {
            prefetchedOverviewRef.current = {
              data,
              path: pathNow,
              scopeKey: scopeKeyForPrefetch(),
            }
          })
          .catch(() => {})
      })
  }, [loadOverview, location.pathname, prefetchDisabled, refreshing, scopeKeyForPrefetch])

  if (loading) {
    return (
      <div className="min-h-screen bg-[#0a1a3a] flex items-center justify-center">
        <div className="text-center">
          <div className="w-14 h-14 border-4 border-blue-400 border-t-transparent rounded-full animate-spin mx-auto mb-4" />
          <p className="text-blue-200 text-lg font-medium">Loading Supply Risk Data...</p>
          <p className="text-blue-300/50 text-sm mt-1">Initializing risk engine</p>
        </div>
      </div>
    )
  }

  const refreshedIso = overview?.meta?.overview_generated_at
  const refreshHint = overview?.meta?.refresh_scope
  return (
    <div className="relative flex min-h-[100dvh] min-h-screen bg-[#e8ecf3] text-gray-900">
      {navOpen ? (
        <button
          type="button"
          className="fixed inset-0 z-30 bg-slate-950/55 backdrop-blur-[1px] lg:hidden"
          aria-label="Close navigation menu"
          onClick={() => setNavOpen(false)}
        />
      ) : null}
      <AppSidebar
        openAlertCount={openAlertCount}
        mobileOpen={navOpen}
        onClose={() => setNavOpen(false)}
        onOpenAssistant={() => {
          setAssistantOpen(true)
          setNavOpen(false)
        }}
      />
      <div className="flex min-h-[100dvh] min-h-screen min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-20 flex items-center gap-3 border-b border-slate-900/80 bg-[#0b1220] py-2.5 text-white shadow-sm lg:hidden ps-[max(0.75rem,env(safe-area-inset-left))] pe-[max(0.75rem,env(safe-area-inset-right))] pt-[max(0.35rem,env(safe-area-inset-top))]">
          <button
            type="button"
            className="inline-flex min-h-[44px] min-w-[44px] items-center justify-center rounded-xl text-white hover:bg-white/10"
            aria-expanded={navOpen}
            aria-controls="app-sidebar-nav"
            aria-label="Open navigation menu"
            onClick={() => setNavOpen(true)}
          >
            <svg className="h-6 w-6" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2} aria-hidden>
              <path strokeLinecap="round" d="M4 6h16M4 12h16M4 18h16" />
            </svg>
          </button>
          <div className="min-w-0 flex-1">
            <p className="truncate text-sm font-bold tracking-tight">INSIGHTAI</p>
            <p className="truncate text-[10px] text-slate-400">Supply risk</p>
          </div>
          {openAlertCount > 0 ? (
            <span className="shrink-0 rounded-full bg-amber-400 px-2 py-0.5 text-xs font-bold text-slate-900">
              {openAlertCount > 99 ? '99+' : openAlertCount}
            </span>
          ) : null}
        </header>

        <main className="flex-1 overflow-auto pb-[max(0.75rem,env(safe-area-inset-bottom))]">
          <Routes>
            <Route
              path="/"
              element={
                <LandingTab
                  overview={overview}
                  openAlertCount={openAlertCount}
                  onRefreshOverview={handleFetchLiveRefresh}
                  onAlertScanScopeChange={setAlertScanScope}
                  refreshing={refreshing}
                  refreshedAtLabel={formatRefreshedAt(refreshedIso)}
                  refreshScopeHint={refreshHint}
                  alertsRefreshKey={alertsRailKey}
                />
              }
            />
            <Route
              path="/analysis"
              element={
                <AnalysisTab
                  overview={overview}
                  onReloadOverview={reloadOverview}
                  onLiveDataRefresh={handleFetchLiveRefresh}
                  liveRefreshing={refreshing}
                  snapshotRevision={overview?.meta?.overview_generated_at}
                  alertsRefreshKey={alertsRailKey}
                />
              }
            />
            <Route path="/chat" element={<OpenAssistantRoute onOpen={openAssistant} />} />
            <Route path="/alerts" element={<Navigate to={{ pathname: '/', hash: 'critical-alerts' }} replace />} />
            <Route path="/alternates" element={<Navigate to="/" replace />} />
            <Route path="/suppliers" element={<Navigate to="/" replace />} />
            <Route path="/ai" element={<OpenAssistantRoute onOpen={openAssistant} />} />
          </Routes>
        </main>
      </div>
      {!assistantOpen ? (
        <button
          type="button"
          onClick={() => setAssistantOpen(true)}
          className="fixed bottom-5 right-5 z-[55] flex h-14 w-14 items-center justify-center rounded-full border border-slate-700 bg-slate-900 text-2xl shadow-lg transition-transform hover:scale-105 hover:bg-slate-800 focus:outline-none focus:ring-2 focus:ring-blue-400/50 sm:bottom-6 sm:right-6"
          aria-label="Open assistant"
          title="Assistant"
        >
          <span aria-hidden>💬</span>
        </button>
      ) : null}
      <AssistantDock open={assistantOpen} onClose={() => setAssistantOpen(false)} />
    </div>
  )
}
