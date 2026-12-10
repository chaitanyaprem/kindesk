import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { AlertTriangle, FileText, Loader2, Search, Sparkles } from 'lucide-react'
import type {
  BiomarkerParameterSummary,
  BiomarkerSeries,
  BiomarkerSeriesPoint,
} from '../types'
import { ApiError, getBiomarkerSeries, listBiomarkerParameters } from '../lib/api'
import { fmtDate, fmtNum, statusMeta } from '../lib/format'

interface Props {
  memberId: string
  /** Optional deep-link pre-selection (the /labs?key=… query param). */
  initialKey?: string | null
  firstName?: string
  onOpenDoc: (docId: string) => void
  onAskAboutLab: (question: string) => void
}

type Filter = 'all' | 'out_of_range' | 'multi'

const FILTERS: { key: Filter; label: string }[] = [
  { key: 'all', label: 'All' },
  { key: 'out_of_range', label: 'Out of range' },
  { key: 'multi', label: '2+ readings' },
]

// ---------------------------------------------------------------------------
// Chart geometry helpers
// ---------------------------------------------------------------------------

const CHART_HEIGHT = 260
const PAD_L = 46
const PAD_R = 18
const PAD_T = 18
const PAD_B = 30

/** Observed width of a block element, so the SVG stays crisp at any size. */
function useElementWidth(ref: React.RefObject<HTMLDivElement | null>, fallback: number): number {
  const [width, setWidth] = useState(fallback)
  useEffect(() => {
    const el = ref.current
    if (!el) return
    const update = () => setWidth(Math.max(240, Math.round(el.clientWidth)))
    update()
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', update)
      return () => window.removeEventListener('resize', update)
    }
    const observer = new ResizeObserver(update)
    observer.observe(el)
    return () => observer.disconnect()
  }, [ref])
  return width
}

function parseDay(value: string | null): number | null {
  if (!value) return null
  const t = Date.parse(value.length <= 10 ? `${value}T00:00:00` : value)
  return Number.isNaN(t) ? null : t
}

function pointValue(p: BiomarkerSeriesPoint): string {
  const text = p.value_text ?? fmtNum(p.value_num)
  return p.comparator ? `${p.comparator}${text}` : text
}

function pointRange(p: BiomarkerSeriesPoint): string {
  if (p.ref_low !== null || p.ref_high !== null) {
    return `${fmtNum(p.ref_low)} – ${fmtNum(p.ref_high)}`
  }
  return p.ref_text ?? '—'
}

function toneVar(status: string | null | undefined): string {
  switch (status) {
    case 'normal':
      return 'var(--kd-sage)'
    case 'high':
      return 'var(--kd-warn)'
    case 'low':
      return 'var(--kd-bad)'
    default:
      return 'var(--kd-ink3)'
  }
}

// ---------------------------------------------------------------------------
// Interactive responsive SVG time-series chart (zero dependencies)
// ---------------------------------------------------------------------------

function TrendChart({
  points,
  unit,
  refLow,
  refHigh,
}: {
  points: BiomarkerSeriesPoint[]
  unit: string | null
  refLow: number | null
  refHigh: number | null
}) {
  const wrapRef = useRef<HTMLDivElement | null>(null)
  const width = useElementWidth(wrapRef, 640)
  const [activeId, setActiveId] = useState<number | null>(null)

  useEffect(() => {
    setActiveId(null)
  }, [points])

  const numeric = useMemo(() => points.filter((p) => p.value_num !== null), [points])

  const geometry = useMemo(() => {
    const plotW = Math.max(40, width - PAD_L - PAD_R)
    const plotH = CHART_HEIGHT - PAD_T - PAD_B
    const plotBottom = PAD_T + plotH

    // Undated readings inherit the nearest dated neighbour so the axis stays
    // proportional; with no dates at all the points spread evenly by index.
    const raw = numeric.map((p) => parseDay(p.observed_on))
    const filled: (number | null)[] = []
    let last: number | null = null
    for (const t of raw) {
      if (t !== null) last = t
      filled.push(t ?? last)
    }
    let next: number | null = null
    for (let i = filled.length - 1; i >= 0; i--) {
      if (filled[i] !== null) next = filled[i]
      else filled[i] = next
    }
    const allDated = filled.every((t) => t !== null)
    const tMin = allDated ? Math.min(...(filled as number[])) : 0
    const tMax = allDated ? Math.max(...(filled as number[])) : 0

    const values = numeric.map((p) => p.value_num as number)
    const bounds = [...values]
    if (refLow !== null) bounds.push(refLow)
    if (refHigh !== null) bounds.push(refHigh)
    let vMin = bounds.length ? Math.min(...bounds) : 0
    let vMax = bounds.length ? Math.max(...bounds) : 1
    if (vMin === vMax) {
      vMin -= 1
      vMax += 1
    }
    const pad = (vMax - vMin) * 0.08
    vMin -= pad
    vMax += pad

    const yFor = (v: number) => PAD_T + (1 - (v - vMin) / (vMax - vMin)) * plotH
    const xFor = (i: number) => {
      if (!allDated || tMax === tMin) {
        // Single date (or undated): spread evenly so stacked points stay readable.
        return numeric.length === 1 ? PAD_L + plotW / 2 : PAD_L + (i / (numeric.length - 1)) * plotW
      }
      return PAD_L + (((filled[i] as number) - tMin) / (tMax - tMin)) * plotW
    }

    const plotted = numeric.map((p, i) => ({
      point: p,
      x: xFor(i),
      y: yFor(p.value_num as number),
    }))

    // Tick precision follows the axis step so labels stay short and honest.
    const step = (vMax - vMin) / 3
    const decimals = step >= 10 ? 0 : step >= 1 ? 1 : step >= 0.1 ? 2 : step >= 0.01 ? 3 : 4
    const yTicks = [0, 1, 2, 3].map((k) => {
      const v = vMin + ((vMax - vMin) * k) / 3
      return { label: String(Number(v.toFixed(decimals))), y: yFor(v) }
    })

    const bandTop = refHigh !== null ? yFor(refHigh) : PAD_T
    const bandBottom = refLow !== null ? yFor(refLow) : plotBottom

    return { plotW, plotH, plotBottom, plotted, yTicks, bandTop, bandBottom, allDated, tMax, tMin }
  }, [numeric, width, refLow, refHigh])

  if (numeric.length === 0) {
    return (
      <div className="kd-card p-5 text-sm text-ink2">
        Only qualitative readings are recorded for this parameter — there is no numeric
        trend to plot. Every reading is listed below.
      </div>
    )
  }

  const active = geometry.plotted.find((pl) => pl.point.id === activeId) ?? null
  const line = geometry.plotted.map((pl) => `${pl.x.toFixed(1)},${pl.y.toFixed(1)}`).join(' ')
  const showBand = refLow !== null || refHigh !== null

  // Tooltip flips away from the nearest edge, and drops below the point when
  // the point sits high enough that an above-anchored card would cover the
  // parameter header.
  const xShift = !active ? '0' : active.x < 120 ? '0' : active.x > width - 120 ? '-100%' : '-50%'
  const yShift = active && active.y < PAD_T + geometry.plotH * 0.35 ? '14px' : 'calc(-100% - 10px)'
  const tooltipTransform = `translate(${xShift}, ${yShift})`

  const xLabels: { x: number; text: string; anchor: 'start' | 'middle' | 'end' }[] = []
  if (geometry.allDated && geometry.tMax > geometry.tMin) {
    const first = geometry.plotted[0]
    const lastPlotted = geometry.plotted[geometry.plotted.length - 1]
    xLabels.push({ x: first.x, text: fmtDate(first.point.observed_on), anchor: 'start' })
    xLabels.push({ x: lastPlotted.x, text: fmtDate(lastPlotted.point.observed_on), anchor: 'end' })
    const mid = geometry.plotted[Math.floor(geometry.plotted.length / 2)]
    if (
      geometry.plotted.length >= 3 &&
      mid.point.observed_on !== first.point.observed_on &&
      mid.point.observed_on !== lastPlotted.point.observed_on
    ) {
      xLabels.push({ x: mid.x, text: fmtDate(mid.point.observed_on), anchor: 'middle' })
    }
  } else if (geometry.plotted.length === 1) {
    xLabels.push({
      x: geometry.plotted[0].x,
      text: geometry.plotted[0].point.observed_on
        ? fmtDate(geometry.plotted[0].point.observed_on)
        : 'Undated',
      anchor: 'middle',
    })
  } else {
    xLabels.push({ x: PAD_L, text: 'Oldest', anchor: 'start' })
    xLabels.push({ x: width - PAD_R, text: 'Newest', anchor: 'end' })
  }

  return (
    <div className="kd-card p-4">
      <div
        className="relative rounded-xl outline-none focus-visible:ring-2 focus-visible:ring-sage/40"
        ref={wrapRef}
        tabIndex={0}
        role="group"
        aria-label={`Trend chart with ${numeric.length} numeric reading${
          numeric.length === 1 ? '' : 's'
        }. Use the Left and Right arrow keys to move between readings.`}
        onFocus={() =>
          setActiveId(
            (cur) => cur ?? geometry.plotted[geometry.plotted.length - 1]?.point.id ?? null,
          )
        }
        onBlur={() => setActiveId(null)}
        onKeyDown={(e) => {
          const ids = geometry.plotted.map((pl) => pl.point.id)
          if (ids.length === 0) return
          const cur = ids.indexOf(activeId ?? -1)
          let next = cur
          if (e.key === 'ArrowLeft') next = cur <= 0 ? 0 : cur - 1
          else if (e.key === 'ArrowRight') next = cur === -1 ? 0 : Math.min(ids.length - 1, cur + 1)
          else if (e.key === 'Home') next = 0
          else if (e.key === 'End') next = ids.length - 1
          else if (e.key === 'Escape') {
            setActiveId(null)
            return
          } else return
          e.preventDefault()
          setActiveId(ids[next])
        }}
      >
        <svg
          width={width}
          height={CHART_HEIGHT}
          viewBox={`0 0 ${width} ${CHART_HEIGHT}`}
          role="img"
          aria-label={`Trend chart with ${numeric.length} numeric reading${
            numeric.length === 1 ? '' : 's'
          }`}
          className="block max-w-full select-none"
        >
          {/* Y grid + labels */}
          {geometry.yTicks.map((t) => (
            <g key={t.label}>
              <line
                x1={PAD_L}
                x2={width - PAD_R}
                y1={t.y}
                y2={t.y}
                stroke="var(--kd-line)"
                strokeWidth="1"
                opacity="0.7"
              />
              <text
                x={PAD_L - 8}
                y={t.y + 3.5}
                textAnchor="end"
                fontSize="10"
                fill="var(--kd-ink3)"
                className="font-mono"
              >
                {t.label}
              </text>
            </g>
          ))}

          {/* Healthy reference band (one-sided when only one bound is known) */}
          {showBand && (
            <rect
              x={PAD_L}
              y={Math.min(geometry.bandTop, geometry.bandBottom)}
              width={geometry.plotW}
              height={Math.abs(geometry.bandBottom - geometry.bandTop)}
              fill="var(--kd-sage)"
              opacity="0.14"
            />
          )}
          {refHigh !== null && (
            <line
              x1={PAD_L}
              x2={width - PAD_R}
              y1={geometry.bandTop}
              y2={geometry.bandTop}
              stroke="var(--kd-sage)"
              strokeWidth="1"
              strokeDasharray="4 4"
              opacity="0.65"
            />
          )}
          {refLow !== null && (
            <line
              x1={PAD_L}
              x2={width - PAD_R}
              y1={geometry.bandBottom}
              y2={geometry.bandBottom}
              stroke="var(--kd-sage)"
              strokeWidth="1"
              strokeDasharray="4 4"
              opacity="0.65"
            />
          )}

          {/* Crosshair under the active point */}
          {active && (
            <line
              x1={active.x}
              x2={active.x}
              y1={PAD_T}
              y2={geometry.plotBottom}
              stroke="var(--kd-ink3)"
              strokeWidth="1"
              opacity="0.45"
            />
          )}

          {/* Trend line */}
          {geometry.plotted.length > 1 && (
            <polyline
              points={line}
              fill="none"
              stroke="var(--kd-sage)"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          )}

          {/* Readings */}
          {geometry.plotted.map((pl) => {
            const isActive = pl.point.id === activeId
            const tone = toneVar(pl.point.status)
            return (
              <circle
                key={pl.point.id}
                cx={pl.x}
                cy={pl.y}
                r={isActive ? 6 : 4}
                fill={tone}
                stroke="var(--kd-card)"
                strokeWidth="2"
                role="img"
                aria-label={`${fmtDate(pl.point.observed_on)}: ${pointValue(pl.point)}${
                  unit ? ` ${unit}` : ''
                }`}
                className="cursor-pointer"
                onMouseEnter={() => setActiveId(pl.point.id)}
                onMouseLeave={() => setActiveId((cur) => (cur === pl.point.id ? null : cur))}
              />
            )
          })}

          {/* X axis */}
          <line
            x1={PAD_L}
            x2={width - PAD_R}
            y1={geometry.plotBottom}
            y2={geometry.plotBottom}
            stroke="var(--kd-line)"
            strokeWidth="1"
          />
          {xLabels.map((l) => (
            <text
              key={`${l.text}-${l.x}`}
              x={l.x}
              y={CHART_HEIGHT - 10}
              textAnchor={l.anchor}
              fontSize="10"
              fill="var(--kd-ink3)"
            >
              {l.text}
            </text>
          ))}
        </svg>

        {active && (
          <div
            role="status"
            className="pointer-events-none absolute z-10 w-max max-w-[230px] rounded-xl border border-line bg-card px-3 py-2 text-xs shadow-lg"
            style={{
              left: `${active.x}px`,
              top: `${active.y}px`,
              transform: tooltipTransform,
            }}
          >
            <p className="font-medium">{fmtDate(active.point.observed_on)}</p>
            <p className="mt-0.5 font-mono text-sm font-semibold">
              {pointValue(active.point)}
              {unit && <span className="ml-1 font-sans text-xs text-ink2">{unit}</span>}
            </p>
            <p className="mt-0.5 text-ink2">{statusMeta(active.point.status).label}</p>
            {active.point.method && <p className="text-ink3">Method: {active.point.method}</p>}
            {active.point.document_title && (
              <p className="text-ink3">Source: {active.point.document_title}</p>
            )}
          </div>
        )}
      </div>

      {/* Legend */}
      <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[11px] text-ink3">
        {showBand && (
          <span className="inline-flex items-center gap-1.5">
            <span
              className="h-2.5 w-4 rounded-sm border"
              style={{
                backgroundColor: 'color-mix(in srgb, var(--kd-sage) 18%, transparent)',
                borderColor: 'color-mix(in srgb, var(--kd-sage) 45%, transparent)',
              }}
              aria-hidden="true"
            />
            Healthy range
            {refLow !== null && refHigh !== null
              ? ` ${fmtNum(refLow)}–${fmtNum(refHigh)}`
              : refHigh !== null
                ? ` ≤ ${fmtNum(refHigh)}`
                : ` ≥ ${fmtNum(refLow)}`}
            {unit ? ` ${unit}` : ''}
          </span>
        )}
        <span className="inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full" style={{ backgroundColor: 'var(--kd-sage)' }} aria-hidden="true" />
          Within range
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full" style={{ backgroundColor: 'var(--kd-warn)' }} aria-hidden="true" />
          Above
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full" style={{ backgroundColor: 'var(--kd-bad)' }} aria-hidden="true" />
          Below
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full" style={{ backgroundColor: 'var(--kd-ink3)' }} aria-hidden="true" />
          Not standardized
        </span>
        <span className="ml-auto">Hover a point, or Tab in and use ← → for exact values</span>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// All readings table (newest first)
// ---------------------------------------------------------------------------

function ReadingsTable({
  points,
  onOpenDoc,
}: {
  points: BiomarkerSeriesPoint[]
  onOpenDoc: (docId: string) => void
}) {
  const rows = useMemo(() => [...points].reverse(), [points])
  return (
    <div className="kd-card overflow-hidden">
      <div className="border-b border-line px-4 py-3">
        <h3 className="font-serif text-lg tracking-tight">All readings</h3>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[600px] text-left text-sm">
          <thead>
            <tr className="border-b border-line whitespace-nowrap text-[11px] uppercase tracking-[0.14em] text-ink3">
              <th className="px-3 py-2.5 font-medium">Date</th>
              <th className="px-3 py-2.5 font-medium">Value</th>
              <th className="px-3 py-2.5 font-medium">Unit</th>
              <th className="px-3 py-2.5 font-medium">Ref range</th>
              <th className="px-3 py-2.5 font-medium">Method</th>
              <th className="px-3 py-2.5 font-medium">Verified</th>
              <th className="px-3 py-2.5 font-medium">Status</th>
              <th className="px-3 py-2.5 font-medium">Source</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-line">
            {rows.map((p) => {
              const meta = statusMeta(p.status)
              return (
                <tr key={p.id} className="hover:bg-raised">
                  <td className="whitespace-nowrap px-3 py-2.5 text-ink2">
                    {fmtDate(p.observed_on)}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2.5 font-mono font-semibold">
                    {pointValue(p)}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2.5 text-ink2">{p.unit ?? '—'}</td>
                  <td className="whitespace-nowrap px-3 py-2.5 font-mono text-xs text-ink2">
                    {pointRange(p)}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2.5 text-ink2">{p.method ?? '—'}</td>
                  <td className="whitespace-nowrap px-3 py-2.5">
                    {p.verified ? (
                      <span className="kd-badge kd-badge-ok">Verified</span>
                    ) : (
                      <span className="kd-badge kd-badge-neutral">AI read</span>
                    )}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2.5">
                    <span className={`kd-badge ${meta.badgeClass}`}>{meta.label}</span>
                  </td>
                  <td className="max-w-[200px] px-3 py-2.5">
                    {p.document_id ? (
                      <button
                        className="inline-flex max-w-[190px] items-center gap-1.5 text-left text-xs font-medium text-sage hover:underline"
                        onClick={() => onOpenDoc(p.document_id as string)}
                        title={p.document_title ?? 'Open source document'}
                      >
                        <FileText size={13} className="shrink-0" />
                        <span className="truncate">{p.document_title ?? 'Open document'}</span>
                      </button>
                    ) : (
                      <span className="text-xs text-ink3">—</span>
                    )}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Main view
// ---------------------------------------------------------------------------

export function LabsView({ memberId, initialKey, firstName, onOpenDoc, onAskAboutLab }: Props) {
  const [params, setParams] = useState<BiomarkerParameterSummary[]>([])
  const [paramsLoading, setParamsLoading] = useState(true)
  const [paramsError, setParamsError] = useState<string | null>(null)

  const [selectedKey, setSelectedKey] = useState<string | null>(initialKey ?? null)
  const [series, setSeries] = useState<BiomarkerSeries | null>(null)
  const [seriesLoading, setSeriesLoading] = useState(false)
  const [seriesError, setSeriesError] = useState<string | null>(null)

  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState<Filter>('all')

  // Monotonic request ids — an out-of-order response (rapid parameter clicks)
  // must never overwrite newer state.
  const listReqRef = useRef(0)
  const seriesReqRef = useRef(0)
  const initialKeyRef = useRef(initialKey ?? null)

  // A new deep link (Overview → Lab Trends) re-selects without remounting.
  useEffect(() => {
    const next = initialKey ?? null
    if (next === initialKeyRef.current) return
    initialKeyRef.current = next
    setSelectedKey(next)
  }, [initialKey])

  const loadParams = useCallback(async () => {
    const req = ++listReqRef.current
    setParamsLoading(true)
    setParamsError(null)
    try {
      const rows = await listBiomarkerParameters(memberId)
      if (req !== listReqRef.current) return
      setParams(rows)
    } catch (err) {
      if (req !== listReqRef.current) return
      setParams([])
      setParamsError(err instanceof ApiError ? err.message : 'Could not load lab parameters.')
    } finally {
      if (req === listReqRef.current) setParamsLoading(false)
    }
  }, [memberId])

  useEffect(() => {
    void loadParams()
  }, [loadParams])

  useEffect(() => {
    if (!selectedKey) {
      seriesReqRef.current += 1
      setSeries(null)
      setSeriesError(null)
      setSeriesLoading(false)
      return
    }
    const req = ++seriesReqRef.current
    setSeriesLoading(true)
    setSeriesError(null)
    getBiomarkerSeries(memberId, selectedKey)
      .then((res) => {
        if (req !== seriesReqRef.current) return
        setSeries(res)
      })
      .catch((err: unknown) => {
        if (req !== seriesReqRef.current) return
        setSeries(null)
        setSeriesError(
          err instanceof ApiError && err.status === 404
            ? 'No readings for this parameter.'
            : 'Could not load this trend.',
        )
      })
      .finally(() => {
        if (req === seriesReqRef.current) setSeriesLoading(false)
      })
  }, [memberId, selectedKey])

  // Keep the deep link in sync with the visible parameter.
  const selectKey = useCallback((key: string) => {
    setSelectedKey(key)
    initialKeyRef.current = key
    window.history.replaceState({}, '', `/labs?key=${encodeURIComponent(key)}`)
  }, [])

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    return params.filter((p) => {
      if (filter === 'out_of_range' && p.out_of_range_count === 0) return false
      if (filter === 'multi' && p.count < 2) return false
      if (!q) return true
      return (
        p.display_name.toLowerCase().includes(q) ||
        p.key.toLowerCase().includes(q) ||
        (p.loinc_code ?? '').toLowerCase().includes(q)
      )
    })
  }, [params, search, filter])

  const outOfRange = useMemo(
    () => (series ? series.points.filter((p) => p.status === 'high' || p.status === 'low').length : 0),
    [series],
  )

  return (
    <div className="mx-auto flex max-w-7xl flex-col gap-5 px-4 pb-16 sm:px-6 lg:flex-row">
      {/* --------------------------------------------------------- directory */}
      <aside className="w-full shrink-0 lg:w-80" aria-label="Lab parameters">
        <div className="lg:sticky lg:top-28">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
              Parameters
            </h2>
            <span className="text-xs text-ink3">{filtered.length}</span>
          </div>

          <div className="relative">
            <Search
              size={14}
              className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink3"
              aria-hidden="true"
            />
            <input
              className="kd-input pl-8"
              placeholder="Search name, key, or LOINC…"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              aria-label="Search lab parameters"
            />
          </div>

          <div
            className="mb-2 mt-2 flex flex-wrap gap-1.5"
            role="group"
            aria-label="Filter parameters"
          >
            {FILTERS.map((f) => (
              <button
                key={f.key}
                type="button"
                className={`rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition ${
                  filter === f.key
                    ? 'border-sage/60 bg-raised text-ink'
                    : 'border-line text-ink3 hover:text-ink'
                }`}
                aria-pressed={filter === f.key}
                onClick={() => setFilter(f.key)}
              >
                {f.label}
              </button>
            ))}
          </div>

          <div className="max-h-80 space-y-2 overflow-y-auto pr-1 lg:max-h-[calc(100vh-260px)]">
            {paramsLoading && params.length === 0 && (
              <p className="flex items-center gap-2 px-1 py-3 text-sm text-ink3">
                <Loader2 size={14} className="animate-spin" /> Reading your local vault…
              </p>
            )}
            {paramsError && (
              <div
                role="alert"
                className="kd-card flex items-start gap-2 p-3 text-sm"
                style={{ color: 'var(--kd-bad)' }}
              >
                <AlertTriangle size={15} className="mt-0.5 shrink-0" />
                <span>{paramsError}</span>
              </div>
            )}
            {!paramsLoading && !paramsError && params.length === 0 && (
              <div className="kd-card p-4 text-sm text-ink2">
                No lab results saved yet{firstName ? ` for ${firstName}` : ''}. Drop a lab PDF
                and its parameters will appear here.
              </div>
            )}
            {!paramsError && params.length > 0 && filtered.length === 0 && (
              <p className="px-1 py-3 text-sm text-ink3">No parameters match this filter.</p>
            )}

            {filtered.map((p) => {
              const meta = statusMeta(p.latest_status)
              const active = p.key === selectedKey
              return (
                <button
                  key={p.key}
                  type="button"
                  onClick={() => selectKey(p.key)}
                  aria-current={active ? 'true' : undefined}
                  className={`kd-card block w-full p-3 text-left transition ${
                    active ? 'border-sage/60 bg-raised' : 'hover:border-sage/30'
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <span className="min-w-0 truncate text-sm font-medium">{p.display_name}</span>
                    <span className={`kd-badge shrink-0 ${meta.badgeClass}`}>{meta.label}</span>
                  </div>
                  <div className="mt-1.5 flex items-baseline gap-1.5">
                    {p.latest_value_text === null && p.latest_comparator && (
                      <span className="font-mono text-sm text-ink2">{p.latest_comparator}</span>
                    )}
                    <span className="font-mono text-lg font-semibold">
                      {p.latest_value_text ?? fmtNum(p.latest_value_num)}
                    </span>
                    {p.latest_unit && <span className="text-xs text-ink2">{p.latest_unit}</span>}
                  </div>
                  <div className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-ink3">
                    <span>
                      {p.count} reading{p.count === 1 ? '' : 's'}
                    </span>
                    <span>·</span>
                    <span>Last {fmtDate(p.last_seen)}</span>
                    {p.loinc_code && <span className="font-mono">· LOINC {p.loinc_code}</span>}
                  </div>
                </button>
              )
            })}
          </div>
        </div>
      </aside>

      {/* ------------------------------------------------------------ detail */}
      <section className="min-w-0 flex-1 space-y-4" aria-label="Trend detail">
        {!selectedKey && (
          <div className="kd-card p-8 text-center text-sm text-ink2">
            Pick a parameter on the left to see its trend over time.
          </div>
        )}

        {selectedKey && seriesLoading && !series && (
          <p className="flex items-center gap-2 text-sm text-ink3">
            <Loader2 size={14} className="animate-spin" /> Loading trend…
          </p>
        )}

        {seriesError && (
          <div
            role="alert"
            className="flex items-start gap-3 rounded-2xl border p-4"
            style={{ backgroundColor: 'var(--kd-bad-bg)', borderColor: 'var(--kd-bad-border)' }}
          >
            <AlertTriangle size={16} className="mt-0.5 shrink-0" style={{ color: 'var(--kd-bad)' }} />
            <p className="flex-1 text-sm" style={{ color: 'var(--kd-bad)' }}>
              {seriesError}
            </p>
          </div>
        )}

        {series && (
          <>
            <header className="kd-card p-5">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h1 className="font-serif text-2xl leading-tight tracking-tight">
                    {series.display_name}
                  </h1>
                  <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-ink2">
                    {series.loinc_code && (
                      <span className="kd-badge kd-badge-neutral font-mono">
                        LOINC {series.loinc_code}
                      </span>
                    )}
                    <span className="kd-badge kd-badge-neutral">
                      {series.points.length} reading{series.points.length === 1 ? '' : 's'}
                    </span>
                    {series.unit && <span className="kd-badge kd-badge-neutral">{series.unit}</span>}
                    <span
                      className={`kd-badge ${
                        outOfRange > 0 ? 'kd-badge-warn' : 'kd-badge-ok'
                      }`}
                    >
                      {outOfRange} out of range
                    </span>
                  </div>
                </div>
                <button
                  className="kd-btn kd-btn-ghost px-3 py-1.5 text-xs"
                  onClick={() =>
                    onAskAboutLab(
                      `How has my ${series.display_name} trended over time, and what should I ask my doctor about it?`,
                    )
                  }
                >
                  <Sparkles size={13} className="text-sage" /> Ask KinDesk about this trend
                </button>
              </div>
            </header>

            <TrendChart
              points={series.points}
              unit={series.unit}
              refLow={series.ref_low}
              refHigh={series.ref_high}
            />

            <ReadingsTable points={series.points} onOpenDoc={onOpenDoc} />
          </>
        )}
      </section>
    </div>
  )
}
