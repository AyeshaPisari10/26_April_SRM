import { memo, useMemo, useState } from 'react'
import { MapContainer, TileLayer, CircleMarker, Tooltip } from 'react-leaflet'
import type { CountryAggRow, MapMetricId, SupplierRow } from '../types/overview'

const COUNTRY_COORDS: Record<string, [number, number]> = {
  CHINA: [35.8, 104.1],
  VIETNAM: [14.0, 108.2],
  INDONESIA: [-0.7, 113.9],
  TAIWAN: [23.7, 121.0],
  KOREA: [37.5, 127.0],
  SOUTH_KOREA: [37.5, 127.0],
  THAILAND: [13.8, 100.5],
  JAPAN: [36.2, 138.3],
  INDIA: [20.6, 78.9],
  BRAZIL: [-14.2, -51.9],
  SWEDEN: [60.1, 18.6],
  USA: [37.1, -95.7],
  UK: [55.4, -3.4],
  UNITED_KINGDOM: [55.4, -3.4],
  GERMANY: [51.2, 10.5],
  FRANCE: [46.2, 2.2],
  ITALY: [42.6, 12.6],
  POLAND: [51.9, 19.1],
  NETHERLANDS: [52.1, 5.3],
  SPAIN: [40.2, -3.7],
  MEXICO: [23.6, -102.5],
  CANADA: [56.1, -106.3],
  AUSTRALIA: [-25.3, 133.8],
  SINGAPORE: [1.35, 103.8],
  MALAYSIA: [4.2, 101.9],
  PHILIPPINES: [12.9, 121.8],
  TURKEY: [39.0, 35.2],
  TÜRKİYE: [39.0, 35.2],
  UAE: [23.4, 53.8],
  SAUDI_ARABIA: [24.7, 46.7],
  EGYPT: [26.8, 30.8],
  SOUTH_AFRICA: [-30.6, 22.9],
  ARGENTINA: [-38.4, -63.6],
  CHILE: [-35.7, -71.5],
  COLOMBIA: [4.6, -74.3],
  CZECH_REPUBLIC: [49.8, 15.5],
  HUNGARY: [47.2, 19.5],
  ROMANIA: [45.9, 25.0],
  UKRAINE: [48.4, 31.2],
  IRELAND: [53.4, -8.2],
  BELGIUM: [50.5, 4.5],
  AUSTRIA: [47.5, 14.5],
  SWITZERLAND: [46.8, 8.2],
  PORTUGAL: [39.4, -8.2],
  GREECE: [39.1, 21.8],
  FINLAND: [61.9, 25.7],
  NORWAY: [60.5, 8.5],
  DENMARK: [56.3, 9.5],
  NEW_ZEALAND: [-40.9, 174.9],
  PAKISTAN: [30.4, 69.3],
  BANGLADESH: [23.7, 90.4],
  UNKNOWN: [15, 0],
}

export function coordsForCountry(name: string): [number, number] | undefined {
  const k = name.toUpperCase().replace(/\s+/g, '_')
  if (COUNTRY_COORDS[k]) return COUNTRY_COORDS[k]
  const compact = k.replace(/[^A-Z0-9]/g, '_')
  if (COUNTRY_COORDS[compact]) return COUNTRY_COORDS[compact]
  return undefined
}

const METRIC_LABELS: Record<MapMetricId, string> = {
  overall: 'Overall risk',
  performance: 'Operational risk',
  financial: 'Financial risk',
  geopolitical: 'Geopolitical risk',
  dependency: 'Dependency risk',
}

const NO_DATA_COLOR = '#94a3b8'

export function riskColor(score: number | null): string {
  if (score == null || Number.isNaN(score)) return NO_DATA_COLOR
  if (score >= 55) return '#dc2626'
  if (score >= 35) return '#ea580c'
  if (score >= 15) return '#ca8a04'
  return '#16a34a'
}

export function riskLevelFromScore(score: number | null): string {
  if (score == null || Number.isNaN(score)) return ''
  if (score >= 55) return 'CRITICAL'
  if (score >= 35) return 'HIGH'
  if (score >= 15) return 'MEDIUM'
  return 'LOW'
}

function pickScore(m: CountryAggRow & { lat: number; lng: number }, mapMetric: MapMetricId): number | null {
  let v: number | null
  switch (mapMetric) {
    case 'overall': v = m.avgOverall; break
    case 'performance': v = m.avgPerf; break
    case 'financial': v = m.avgFinancial; break
    case 'geopolitical': v = m.avgGeo; break
    case 'dependency': v = m.avgDep; break
    default: v = m.avgPerf
  }
  if (v == null || Number.isNaN(Number(v))) return null
  return Number(v)
}

function pickLevel(
  m: CountryAggRow & { lat: number; lng: number },
  mapMetric: MapMetricId,
  score: number | null,
): string {
  let lv = ''
  switch (mapMetric) {
    case 'overall': lv = m.levelOverall; break
    case 'performance': lv = m.levelPerf; break
    case 'financial': lv = m.levelFinancial; break
    case 'geopolitical': lv = m.levelGeo; break
    case 'dependency': lv = m.levelDep; break
    default: lv = m.levelPerf
  }
  if (lv) return lv
  return score != null ? riskLevelFromScore(score) : ''
}

type MarkerRow = CountryAggRow & { lat: number; lng: number }

function RiskMap({
  data,
  highlight,
  mapMetric = 'overall',
  height = 400,
}: {
  data: CountryAggRow[]
  highlight: string
  mapMetric?: MapMetricId
  /** Pixel height of the map (default 400). */
  height?: number
}) {
  const [hovered, setHovered] = useState<string | null>(null)
  const label = METRIC_LABELS[mapMetric] ?? METRIC_LABELS.overall

  const markers = useMemo((): MarkerRow[] => {
    return data
      .map((d) => {
        const coords = coordsForCountry(d.country)
        if (!coords) return null
        return { ...d, lat: coords[0], lng: coords[1] }
      })
      .filter((x): x is MarkerRow => x != null)
  }, [data])

  return (
    <MapContainer
      center={[20, 80]}
      zoom={2}
      minZoom={2}
      maxZoom={12}
      scrollWheelZoom
      style={{ height: `${height}px`, width: '100%', borderRadius: '12px' }}
      attributionControl={false}
    >
      <TileLayer url="https://{s}.basemaps.cartocdn.com/light_nolabels/{z}/{x}/{y}{r}.png" />
      {markers.map((m) => {
        const score = pickScore(m, mapMetric)
        const level = pickLevel(m, mapMetric, score)
        const isActive = highlight === m.country || hovered === m.country
        const r = Math.max(8, Math.min(28, m.suppliers * 3))
        const color = riskColor(score)
        const hasData = score != null
        return (
          <CircleMarker
            key={m.country}
            center={[m.lat, m.lng]}
            radius={r}
            pathOptions={{
              fillColor: color,
              fillOpacity: hasData ? (isActive ? 0.88 : 0.62) : 0.35,
              color: isActive ? '#2563eb' : color,
              weight: isActive ? 3.5 : 1.5,
              opacity: isActive ? 1 : 0.85,
            }}
            eventHandlers={{
              mouseover: () => setHovered(m.country),
              mouseout: () => setHovered(null),
            }}
          >
            <Tooltip direction="top" offset={[0, -r]} opacity={1} className="!bg-white !text-gray-800 !border !border-blue-200 !shadow-lg !rounded-lg !px-3 !py-2">
              <div className="font-bold text-[#0a1a3a] text-sm">{m.country}</div>
              <div className="text-xs text-gray-600 mt-1">
                <span className="text-blue-700 font-semibold">{label}:</span>{' '}
                <b>{hasData ? score.toFixed(1) : '—'}</b>
                {level ? <span className="text-gray-500"> ({level})</span> : null}
              </div>
              <div className="text-[11px] text-gray-500 mt-0.5">Suppliers in view: {m.suppliers}</div>
              {!hasData && (
                <div className="text-[10px] text-amber-700 mt-1">No batch score — run analytics or pick another metric.</div>
              )}
            </Tooltip>
          </CircleMarker>
        )
      })}
    </MapContainer>
  )
}

function numOrNull(v: unknown): number | null {
  if (v == null || v === '') return null
  const n = Number(v)
  return Number.isNaN(n) ? null : n
}

function jitterLatLng(base: [number, number], seed: string): [number, number] {
  let h = 0
  for (let i = 0; i < seed.length; i++) h = (h * 31 + seed.charCodeAt(i)) | 0
  const u1 = ((h >>> 0) % 1000) / 1000 - 0.5
  const u2 = (((h / 1000) >>> 0) % 1000) / 1000 - 0.5
  return [base[0] + u1 * 2.8, base[1] + u2 * 2.8]
}

function pickSupplierScore(r: SupplierRow, mapMetric: MapMetricId): number | null {
  switch (mapMetric) {
    case 'overall':
      return numOrNull(r.overall_risk_score)
    case 'performance':
      return numOrNull(r.performance_risk_score)
    case 'financial':
      return numOrNull(r.financial_risk_score)
    case 'geopolitical':
      return numOrNull(r.geopolitical_risk_score)
    case 'dependency':
      return numOrNull(r.dependency_risk_score)
    default:
      return numOrNull(r.overall_risk_score)
  }
}

function pickSupplierLevel(r: SupplierRow, mapMetric: MapMetricId): string {
  switch (mapMetric) {
    case 'overall':
      return String(r.overall_risk_level || '').toUpperCase()
    case 'performance':
      return String(r.performance_risk_level || '').toUpperCase()
    case 'financial':
      return String(r.financial_risk_level || '').toUpperCase()
    case 'geopolitical':
      return String(r.geopolitical_risk_level || '').toUpperCase()
    case 'dependency':
      return String(r.dependency_risk_level || '').toUpperCase()
    default:
      return ''
  }
}

function markerColor(level: string, score: number | null): string {
  const u = level.trim().toUpperCase()
  if (u === 'CRITICAL') return '#dc2626'
  if (u === 'HIGH') return '#ea580c'
  if (u === 'MEDIUM') return '#ca8a04'
  if (u === 'LOW') return '#16a34a'
  return riskColor(score)
}

type SupplierMarker = {
  supplier_id: string
  lat: number
  lng: number
  score: number | null
  level: string
  name: string
  country: string
}

export const SupplierRiskMap = memo(function SupplierRiskMap({
  rows,
  mapMetric = 'overall',
  height = 340,
  highlightSupplierId = '',
  cornerLegend = true,
}: {
  rows: SupplierRow[]
  mapMetric?: MapMetricId
  height?: number
  highlightSupplierId?: string
  cornerLegend?: boolean
}) {
  const [hovered, setHovered] = useState<string | null>(null)
  const label = METRIC_LABELS[mapMetric] ?? METRIC_LABELS.overall

  const markers = useMemo((): SupplierMarker[] => {
    const out: SupplierMarker[] = []
    for (const r of rows) {
      const sid = String(r.supplier_id || '').trim()
      if (!sid) continue
      const latN = numOrNull(r.latitude)
      const lonN = numOrNull(r.longitude)
      let lat: number
      let lng: number
      if (latN != null && lonN != null) {
        lat = latN
        lng = lonN
      } else {
        const c = coordsForCountry(String(r.country || ''))
        if (!c) continue
        ;[lat, lng] = jitterLatLng(c, sid)
      }
      const score = pickSupplierScore(r, mapMetric)
      const level = pickSupplierLevel(r, mapMetric) || (score != null ? riskLevelFromScore(score) : '')
      out.push({
        supplier_id: sid,
        lat,
        lng,
        score,
        level,
        name: String(r.supplier_name || sid),
        country: String(r.country || ''),
      })
    }
    return out
  }, [rows, mapMetric])

  if (markers.length === 0) {
    return (
      <div
        className="flex h-full min-h-[120px] items-center justify-center rounded-xl bg-slate-50 px-3 text-center text-[11px] text-slate-500"
        style={{ height: `${height}px` }}
      >
        No suppliers with a mappable location in the current filters (add coordinates in supplier master or check country).
      </div>
    )
  }

  return (
    <div className="relative rounded-xl overflow-hidden border border-slate-200/80 shadow-inner">
      <MapContainer
        center={[15, 95]}
        zoom={2}
        minZoom={2}
        maxZoom={12}
        scrollWheelZoom
        style={{ height: `${height}px`, width: '100%', borderRadius: '12px' }}
        attributionControl={false}
      >
          <TileLayer url="https://{s}.basemaps.cartocdn.com/light_nolabels/{z}/{x}/{y}{r}.png" />
        {markers.map((m) => {
          const color = markerColor(m.level, m.score)
          const isHi = highlightSupplierId && highlightSupplierId === m.supplier_id
          const isHov = hovered === m.supplier_id
          const active = isHi || isHov
          const dotR = 6
          return (
            <CircleMarker
              key={m.supplier_id}
              center={[m.lat, m.lng]}
              radius={dotR}
              pathOptions={{
                fillColor: color,
                fillOpacity: active ? 0.9 : 0.72,
                color: active ? '#2563eb' : color,
                weight: active ? 3 : 1.2,
                opacity: 0.95,
              }}
              eventHandlers={{
                mouseover: () => setHovered(m.supplier_id),
                mouseout: () => setHovered(null),
              }}
            >
              <Tooltip direction="top" offset={[0, -dotR]} opacity={1} className="!bg-white !text-gray-800 !border !border-blue-200 !shadow-lg !rounded-lg !px-3 !py-2">
                <div className="font-bold text-[#0a1a3a] text-sm font-mono">{m.supplier_id}</div>
                <div className="text-[11px] text-gray-600 mt-0.5 line-clamp-2">{m.name}</div>
                <div className="text-xs text-gray-600 mt-1">
                  <span className="text-blue-700 font-semibold">{label}:</span>{' '}
                  <b>{m.score != null ? m.score.toFixed(1) : '—'}</b>
                  {m.level ? <span className="text-gray-500"> ({m.level})</span> : null}
                </div>
                {m.country ? <div className="text-[10px] text-gray-500 mt-0.5">{m.country}</div> : null}
              </Tooltip>
            </CircleMarker>
          )
        })}
      </MapContainer>
      {cornerLegend ? (
        <div className="pointer-events-none absolute bottom-3 right-3 rounded-lg border border-slate-200 bg-white/95 px-3 py-2 shadow-md backdrop-blur-sm">
          <p className="text-[9px] font-bold uppercase tracking-wider text-slate-500 mb-1.5">Risk level</p>
          <div className="space-y-1 text-[10px] font-medium text-slate-700">
            <div className="flex items-center gap-2"><span className="h-2.5 w-2.5 rounded-full bg-[#dc2626]" /> Critical</div>
            <div className="flex items-center gap-2"><span className="h-2.5 w-2.5 rounded-full bg-[#ea580c]" /> High</div>
            <div className="flex items-center gap-2"><span className="h-2.5 w-2.5 rounded-full bg-[#ca8a04]" /> Medium</div>
            <div className="flex items-center gap-2"><span className="h-2.5 w-2.5 rounded-full bg-[#16a34a]" /> Low</div>
          </div>
        </div>
      ) : null}
    </div>
  )
})

export default memo(RiskMap)
