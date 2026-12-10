import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type WheelEvent as ReactWheelEvent,
} from 'react'
import {
  Camera,
  ChevronLeft,
  ChevronRight,
  Contrast,
  Eye,
  EyeOff,
  Layers,
  Loader2,
  Move,
  Pause,
  Play,
  RotateCcw,
  RotateCw,
  Ruler,
  Sun,
  ZoomIn,
  ZoomOut,
} from 'lucide-react'
import type {
  DecodedDicomPixels,
  DicomInstanceMeta,
  DicomSeries,
  DicomStudyPayload,
} from '../types'
import { dicomSeriesThumbnailUrl, fetchDicomPixels, getDicomStudy } from '../lib/api'
import { fmtDate } from '../lib/format'

interface Props {
  memberId: string
  docId: string
}

type ToolMode = 'wl' | 'pan' | 'measure'

interface VirtualSlice {
  key: string
  instance: DicomInstanceMeta
  frame: number
}

interface MeasureSegment {
  x1: number
  y1: number
  x2: number
  y2: number
}

interface WlPreset {
  id: string
  label: string
  wc: number | null
  ww: number | null
}

const WL_PRESETS: WlPreset[] = [
  { id: 'default', label: 'Default', wc: null, ww: null },
  { id: 'auto', label: 'Auto fit', wc: null, ww: null },
  { id: 'brain', label: 'Brain (40/80)', wc: 40, ww: 80 },
  { id: 'soft', label: 'Soft tissue (40/400)', wc: 40, ww: 400 },
  { id: 'bone', label: 'Bone (400/1800)', wc: 400, ww: 1800 },
  { id: 'lung', label: 'Lung (-600/1500)', wc: -600, ww: 1500 },
  { id: 'spine', label: 'Spine (50/350)', wc: 50, ww: 350 },
]

const MAX_CACHE_SLICES = 60

function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B'
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

function buildVirtualSlices(series: DicomSeries | null): VirtualSlice[] {
  if (!series) return []
  const out: VirtualSlice[] = []
  for (const inst of series.instances) {
    const frames = Math.max(1, inst.num_frames || 1)
    for (let f = 0; f < frames; f++) {
      out.push({
        key: `${inst.id}:${f}`,
        instance: inst,
        frame: f,
      })
    }
  }
  return out
}

export function DicomViewport({ memberId, docId }: Props) {
  const [payload, setPayload] = useState<DicomStudyPayload | null>(null)
  const [loadingStudy, setLoadingStudy] = useState(true)
  const [studyError, setStudyError] = useState<string | null>(null)

  const [activeSeriesId, setActiveSeriesId] = useState<string | null>(null)
  const [sliceIndex, setSliceIndex] = useState(0)

  const [pixels, setPixels] = useState<DecodedDicomPixels | null>(null)
  const [loadingSlice, setLoadingSlice] = useState(false)
  const [sliceError, setSliceError] = useState<string | null>(null)

  // Viewer interactive state
  const [tool, setTool] = useState<ToolMode>('wl')
  const [wc, setWc] = useState<number | null>(null)
  const [ww, setWw] = useState<number | null>(null)
  const [presetId, setPresetId] = useState<string>('default')
  const [invert, setInvert] = useState(false)
  const [zoom, setZoom] = useState(1)
  const [rotation, setRotation] = useState(0)
  const [pan, setPan] = useState({ x: 0, y: 0 })
  const [showOverlay, setShowOverlay] = useState(true)
  const [playing, setPlaying] = useState(false)
  const [fps, setFps] = useState<6 | 12>(6)
  const [measure, setMeasure] = useState<MeasureSegment | null>(null)

  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const viewportRef = useRef<HTMLDivElement | null>(null)
  const cacheRef = useRef<Map<string, DecodedDicomPixels>>(new Map())
  const inflightRef = useRef<Map<string, Promise<DecodedDicomPixels>>>(new Map())
  const dragRef = useRef<{
    mode: ToolMode
    startX: number
    startY: number
    origWc: number
    origWw: number
    origPanX: number
    origPanY: number
  } | null>(null)

  // Clear pixel cache when switching study
  useEffect(() => {
    cacheRef.current.clear()
    inflightRef.current.clear()
    setPlaying(false)
    setMeasure(null)
  }, [memberId, docId])

  // Load study metadata + series + ordered instances
  useEffect(() => {
    let cancelled = false
    setLoadingStudy(true)
    setStudyError(null)
    setPayload(null)
    setActiveSeriesId(null)
    setPixels(null)
    void (async () => {
      try {
        const data = await getDicomStudy(memberId, docId)
        if (cancelled) return
        setPayload(data)
        const first = data.series[0] ?? null
        setActiveSeriesId(first?.id ?? null)
        setSliceIndex(0)
      } catch (err) {
        if (!cancelled) {
          setStudyError(err instanceof Error ? err.message : 'Failed to load DICOM study.')
        }
      } finally {
        if (!cancelled) setLoadingStudy(false)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [memberId, docId])

  const activeSeries = useMemo(
    () => payload?.series.find((s) => s.id === activeSeriesId) ?? payload?.series[0] ?? null,
    [payload, activeSeriesId],
  )

  const slices = useMemo(() => buildVirtualSlices(activeSeries), [activeSeries])
  const safeSliceIndex = slices.length > 0 ? Math.max(0, Math.min(sliceIndex, slices.length - 1)) : 0
  const activeSlice = slices[safeSliceIndex] ?? null

  const resetView = useCallback(() => {
    setWc(null)
    setWw(null)
    setPresetId('default')
    setInvert(false)
    setZoom(1)
    setRotation(0)
    setPan({ x: 0, y: 0 })
    setMeasure(null)
  }, [])

  // Reset per-series view when switching series
  function selectSeries(seriesId: string) {
    if (seriesId === activeSeriesId) return
    setPlaying(false)
    setActiveSeriesId(seriesId)
    setSliceIndex(0)
    resetView()
  }

  // Cached slice fetcher with bounded LRU
  const loadSlicePixels = useCallback(
    (slice: VirtualSlice): Promise<DecodedDicomPixels> => {
      const cached = cacheRef.current.get(slice.key)
      if (cached) {
        // Refresh LRU order
        cacheRef.current.delete(slice.key)
        cacheRef.current.set(slice.key, cached)
        return Promise.resolve(cached)
      }
      const existing = inflightRef.current.get(slice.key)
      if (existing) return existing
      const promise = fetchDicomPixels(memberId, docId, slice.instance.id, slice.frame)
        .then((decoded) => {
          cacheRef.current.set(slice.key, decoded)
          while (cacheRef.current.size > MAX_CACHE_SLICES) {
            const oldestKey = cacheRef.current.keys().next().value
            if (oldestKey !== undefined) cacheRef.current.delete(oldestKey)
            else break
          }
          return decoded
        })
        .finally(() => {
          inflightRef.current.delete(slice.key)
        })
      inflightRef.current.set(slice.key, promise)
      return promise
    },
    [memberId, docId],
  )

  // Fetch active slice + prefetch ±3 neighbors
  useEffect(() => {
    if (!activeSlice) {
      setPixels(null)
      return
    }
    let cancelled = false
    const cached = cacheRef.current.get(activeSlice.key)
    if (cached) {
      setPixels(cached)
      setLoadingSlice(false)
      setSliceError(null)
    } else {
      setLoadingSlice(true)
      setSliceError(null)
      void loadSlicePixels(activeSlice)
        .then((decoded) => {
          if (!cancelled) {
            setPixels(decoded)
            setLoadingSlice(false)
          }
        })
        .catch((err) => {
          if (!cancelled) {
            setSliceError(err instanceof Error ? err.message : 'Could not decode slice.')
            setLoadingSlice(false)
          }
        })
    }

    // Background prefetch of nearby slices for smooth wheel / cine scrolling
    const offsets = [1, -1, 2, -2, 3]
    for (const off of offsets) {
      const idx = safeSliceIndex + off
      if (idx >= 0 && idx < slices.length) {
        const neighbor = slices[idx]
        if (!cacheRef.current.has(neighbor.key) && !inflightRef.current.has(neighbor.key)) {
          void loadSlicePixels(neighbor).catch(() => undefined)
        }
      }
    }

    return () => {
      cancelled = true
    }
  }, [activeSlice, safeSliceIndex, slices, loadSlicePixels])

  // Cine loop playback
  useEffect(() => {
    if (!playing || slices.length <= 1) return
    const id = window.setInterval(() => {
      setSliceIndex((prev) => (prev + 1) % slices.length)
    }, Math.round(1000 / fps))
    return () => window.clearInterval(id)
  }, [playing, fps, slices.length])

  // Effective W/L values
  const effWc = wc ?? pixels?.windowCenter ?? 128
  const effWw = Math.max(1, ww ?? pixels?.windowWidth ?? 255)

  // Paint decoded pixels onto HTML5 <canvas> with real-time 16-bit W/L
  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas || !pixels || pixels.rows <= 0 || pixels.cols <= 0) return
    if (canvas.width !== pixels.cols) canvas.width = pixels.cols
    if (canvas.height !== pixels.rows) canvas.height = pixels.rows
    const ctx = canvas.getContext('2d')
    if (!ctx) return

    const imgData = ctx.createImageData(pixels.cols, pixels.rows)
    const dst = imgData.data
    const count = pixels.rows * pixels.cols

    if (pixels.format === 'rgb8' && pixels.rgb8) {
      const src = pixels.rgb8
      for (let i = 0, s = 0, d = 0; i < count; i++, s += 3, d += 4) {
        if (invert) {
          dst[d] = 255 - src[s]
          dst[d + 1] = 255 - src[s + 1]
          dst[d + 2] = 255 - src[s + 2]
        } else {
          dst[d] = src[s]
          dst[d + 1] = src[s + 1]
          dst[d + 2] = src[s + 2]
        }
        dst[d + 3] = 255
      }
    } else if (pixels.int16) {
      const src = pixels.int16
      const lo = effWc - effWw / 2
      const invScale = 255 / effWw
      const flip = (pixels.photometric === 'MONOCHROME1') !== invert
      for (let i = 0, d = 0; i < count; i++, d += 4) {
        let v = (src[i] - lo) * invScale
        if (v <= 0) v = 0
        else if (v >= 255) v = 255
        const u8 = flip ? 255 - (v | 0) : v | 0
        dst[d] = u8
        dst[d + 1] = u8
        dst[d + 2] = u8
        dst[d + 3] = 255
      }
    }
    ctx.putImageData(imgData, 0, 0)
  }, [pixels, effWc, effWw, invert])

  function applyPreset(id: string) {
    setPresetId(id)
    if (id === 'default') {
      setWc(null)
      setWw(null)
      return
    }
    if (id === 'auto' && pixels) {
      const center = Math.round((pixels.minVal + pixels.maxVal) / 2)
      const width = Math.max(1, Math.round(pixels.maxVal - pixels.minVal))
      setWc(center)
      setWw(width)
      return
    }
    const found = WL_PRESETS.find((p) => p.id === id)
    if (found && found.wc !== null && found.ww !== null) {
      setWc(found.wc)
      setWw(found.ww)
    }
  }

  function clientToImageCoords(clientX: number, clientY: number): { x: number; y: number } | null {
    const canvas = canvasRef.current
    if (!canvas || !pixels) return null
    const rect = canvas.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) return null
    const nx = (clientX - rect.left) / rect.width
    const ny = (clientY - rect.top) / rect.height
    return {
      x: Math.max(0, Math.min(pixels.cols, nx * pixels.cols)),
      y: Math.max(0, Math.min(pixels.rows, ny * pixels.rows)),
    }
  }

  function onPointerDown(e: ReactPointerEvent<HTMLDivElement>) {
    if (e.button !== 0 || !pixels) return
    e.currentTarget.setPointerCapture(e.pointerId)
    if (tool === 'measure') {
      const pt = clientToImageCoords(e.clientX, e.clientY)
      if (!pt) return
      setMeasure({ x1: pt.x, y1: pt.y, x2: pt.x, y2: pt.y })
      dragRef.current = {
        mode: 'measure',
        startX: e.clientX,
        startY: e.clientY,
        origWc: effWc,
        origWw: effWw,
        origPanX: pan.x,
        origPanY: pan.y,
      }
      return
    }
    dragRef.current = {
      mode: tool,
      startX: e.clientX,
      startY: e.clientY,
      origWc: effWc,
      origWw: effWw,
      origPanX: pan.x,
      origPanY: pan.y,
    }
  }

  function onPointerMove(e: ReactPointerEvent<HTMLDivElement>) {
    const drag = dragRef.current
    if (!drag) return
    if (drag.mode === 'wl') {
      const dx = e.clientX - drag.startX
      const dy = e.clientY - drag.startY
      const sens = Math.max(1, drag.origWw / 240)
      setPresetId('custom')
      setWw(Math.max(1, Math.round(drag.origWw + dx * sens * 2)))
      setWc(Math.round(drag.origWc + dy * sens * 1.5))
    } else if (drag.mode === 'pan') {
      setPan({
        x: drag.origPanX + (e.clientX - drag.startX),
        y: drag.origPanY + (e.clientY - drag.startY),
      })
    } else if (drag.mode === 'measure') {
      const pt = clientToImageCoords(e.clientX, e.clientY)
      if (pt) {
        setMeasure((prev) => (prev ? { ...prev, x2: pt.x, y2: pt.y } : null))
      }
    }
  }

  function onPointerUp() {
    dragRef.current = null
  }

  function onWheel(e: ReactWheelEvent<HTMLDivElement>) {
    if (slices.length <= 1) return
    e.preventDefault()
    const step = e.deltaY > 0 ? 1 : -1
    setSliceIndex((prev) => Math.max(0, Math.min(slices.length - 1, prev + step)))
  }

  function onKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    if (e.key === 'ArrowDown' || e.key === 'ArrowRight') {
      e.preventDefault()
      setSliceIndex((prev) => Math.min(slices.length - 1, prev + 1))
    } else if (e.key === 'ArrowUp' || e.key === 'ArrowLeft') {
      e.preventDefault()
      setSliceIndex((prev) => Math.max(0, prev - 1))
    } else if (e.key === ' ') {
      if (slices.length > 1) {
        e.preventDefault()
        setPlaying((p) => !p)
      }
    } else if (e.key.toLowerCase() === 'r') {
      e.preventDefault()
      resetView()
    }
  }

  function downloadSnapshotPng() {
    const canvas = canvasRef.current
    if (!canvas) return
    const url = canvas.toDataURL('image/png')
    const a = document.createElement('a')
    a.href = url
    const sLabel = (activeSeries?.series_description || activeSeries?.modality || 'slice')
      .replace(/[^A-Za-z0-9_-]+/g, '_')
      .slice(0, 32)
    a.download = `${sLabel}_slice_${safeSliceIndex + 1}.png`
    a.click()
  }

  // Measurement readout in mm (if PixelSpacing present) else px
  const measureLabel = useMemo(() => {
    if (!measure || !activeSlice) return null
    const dx = measure.x2 - measure.x1
    const dy = measure.y2 - measure.y1
    const pxDist = Math.hypot(dx, dy)
    if (pxDist < 2) return null
    const py = activeSlice.instance.pixel_spacing_y ?? activeSeries?.pixel_spacing_y
    const px = activeSlice.instance.pixel_spacing_x ?? activeSeries?.pixel_spacing_x
    if (py && px && py > 0 && px > 0) {
      const mm = Math.hypot(dx * px, dy * py)
      return mm >= 100 ? `${(mm / 10).toFixed(2)} cm` : `${mm.toFixed(1)} mm`
    }
    return `${pxDist.toFixed(0)} px`
  }, [measure, activeSlice, activeSeries])

  if (loadingStudy) {
    return (
      <div className="kd-card flex min-h-80 items-center justify-center gap-2 p-8 text-sm text-ink3">
        <Loader2 size={18} className="animate-spin text-sage" />
        Loading DICOM study…
      </div>
    )
  }

  if (studyError || !payload) {
    return (
      <div
        role="alert"
        className="rounded-2xl border p-5 text-sm"
        style={{ backgroundColor: 'var(--kd-bad-bg)', borderColor: 'var(--kd-bad-border)' }}
      >
        <p className="font-semibold" style={{ color: 'var(--kd-bad)' }}>
          Could not open DICOM study
        </p>
        <p className="mt-1 text-ink2">{studyError ?? 'Unknown error.'}</p>
      </div>
    )
  }

  const { study, series } = payload
  const cursorClass =
    tool === 'pan'
      ? 'cursor-grab active:cursor-grabbing'
      : tool === 'measure'
        ? 'cursor-crosshair'
        : 'cursor-ns-resize'

  return (
    <div className="space-y-4">
      {/* Study summary strip */}
      <div className="kd-card p-4">
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-xs text-ink2">
          <span className="inline-flex items-center gap-1.5 font-medium text-ink">
            <Layers size={14} className="text-sage" />
            {study.modalities.length > 0 ? study.modalities.join(' / ') : 'DICOM'} Study
          </span>
          {study.body_part && <span>Body part: {study.body_part}</span>}
          <span>
            {study.series_count} series · {payload.document.page_count ?? study.instance_count} slices
          </span>
          <span>{formatBytes(study.total_bytes)}</span>
          {study.study_date && <span>Exam date: {fmtDate(study.study_date)}</span>}
          {study.institution_name && <span className="truncate">{study.institution_name}</span>}
        </div>
      </div>

      {/* Main viewer card: series strip + interactive 2D slice stack */}
      <div className="kd-card overflow-hidden p-4 sm:p-5">
        {/* Series picker strip */}
        {series.length > 0 && (
          <div className="mb-4">
            <div className="mb-2 flex items-center justify-between">
              <h2 className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
                Series ({series.length})
              </h2>
              <span className="text-[11px] text-ink3">
                Scroll wheel or arrow keys to step through slices
              </span>
            </div>
            <div
              className="flex gap-2 overflow-x-auto pb-1.5"
              role="listbox"
              aria-label="DICOM series"
            >
              {series.map((s) => {
                const selected = s.id === activeSeries?.id
                return (
                  <button
                    key={s.id}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    onClick={() => selectSeries(s.id)}
                    className={`flex w-52 shrink-0 items-center gap-2.5 rounded-xl border p-2 text-left transition ${
                      selected
                        ? 'border-sage bg-raised shadow-sm'
                        : 'border-line bg-canvas/50 hover:border-sage/40'
                    }`}
                  >
                    <img
                      src={dicomSeriesThumbnailUrl(memberId, docId, s.id)}
                      alt={s.series_description ?? s.modality ?? 'DICOM series'}
                      className="h-12 w-12 shrink-0 rounded-lg border border-line bg-black object-contain"
                      loading="lazy"
                    />
                    <div className="min-w-0 flex-1">
                      <p className="truncate text-xs font-medium text-ink">
                        {s.series_number != null ? `#${s.series_number} · ` : ''}
                        {s.series_description ?? s.modality ?? 'Series'}
                      </p>
                      <p className="mt-0.5 text-[11px] text-ink3">
                        {s.modality ?? 'OT'} · {s.slice_count} slice{s.slice_count === 1 ? '' : 's'}
                      </p>
                      {s.rows && s.cols && (
                        <p className="text-[10px] font-mono text-ink3">
                          {s.cols}×{s.rows}
                          {s.slice_thickness ? ` · ${s.slice_thickness}mm` : ''}
                        </p>
                      )}
                    </div>
                  </button>
                )
              })}
            </div>
          </div>
        )}

        {/* Interactive Toolbar */}
        <div className="mb-3 flex flex-wrap items-center gap-1.5 rounded-xl border border-line bg-raised/60 p-2 text-xs">
          {/* Tool modes */}
          <div className="flex overflow-hidden rounded-lg border border-line bg-canvas">
            <button
              type="button"
              className={`inline-flex items-center gap-1 px-2.5 py-1 text-[11px] font-medium transition ${
                tool === 'wl' ? 'bg-sage/20 text-ink' : 'text-ink3 hover:text-ink'
              }`}
              onClick={() => setTool('wl')}
              title="Drag horizontally for Window Width, vertically for Window Center"
            >
              <Sun size={12} /> W/L
            </button>
            <button
              type="button"
              className={`inline-flex items-center gap-1 border-l border-line px-2.5 py-1 text-[11px] font-medium transition ${
                tool === 'pan' ? 'bg-sage/20 text-ink' : 'text-ink3 hover:text-ink'
              }`}
              onClick={() => setTool('pan')}
              title="Drag to pan the zoomed slice"
            >
              <Move size={12} /> Pan
            </button>
            <button
              type="button"
              className={`inline-flex items-center gap-1 border-l border-line px-2.5 py-1 text-[11px] font-medium transition ${
                tool === 'measure' ? 'bg-sage/20 text-ink' : 'text-ink3 hover:text-ink'
              }`}
              onClick={() => setTool('measure')}
              title="Click and drag on the slice to measure distance"
            >
              <Ruler size={12} /> Measure
            </button>
          </div>

          {/* W/L Presets */}
          {pixels?.format !== 'rgb8' && (
            <select
              aria-label="Window/Level preset"
              className="kd-input w-auto py-1 text-[11px]"
              value={presetId}
              onChange={(e) => applyPreset(e.target.value)}
            >
              {presetId === 'custom' && (
                <option value="custom">
                  Custom ({Math.round(effWc)}/{Math.round(effWw)})
                </option>
              )}
              {WL_PRESETS.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.label}
                </option>
              ))}
            </select>
          )}

          {/* Zoom controls */}
          <div className="flex items-center gap-0.5 rounded-lg border border-line bg-canvas px-1">
            <button
              type="button"
              className="p-1 text-ink2 hover:text-ink"
              aria-label="Zoom out"
              onClick={() => setZoom((z) => Math.max(0.5, Number((z - 0.25).toFixed(2))))}
            >
              <ZoomOut size={13} />
            </button>
            <span className="min-w-10 text-center font-mono text-[11px] text-ink2">
              {Math.round(zoom * 100)}%
            </span>
            <button
              type="button"
              className="p-1 text-ink2 hover:text-ink"
              aria-label="Zoom in"
              onClick={() => setZoom((z) => Math.min(5, Number((z + 0.25).toFixed(2))))}
            >
              <ZoomIn size={13} />
            </button>
          </div>

          <button
            type="button"
            className={`kd-btn px-2 py-1 text-[11px] ${invert ? 'kd-btn-primary' : 'kd-btn-ghost'}`}
            onClick={() => setInvert((v) => !v)}
            title="Invert grayscale"
          >
            <Contrast size={12} /> Invert
          </button>

          <button
            type="button"
            className="kd-btn kd-btn-ghost px-2 py-1 text-[11px]"
            onClick={() => setRotation((r) => (r + 90) % 360)}
            title="Rotate 90° clockwise"
          >
            <RotateCw size={12} /> Rotate
          </button>

          {measure && (
            <button
              type="button"
              className="kd-btn kd-btn-ghost px-2 py-1 text-[11px]"
              onClick={() => setMeasure(null)}
            >
              Clear ruler
            </button>
          )}

          <button
            type="button"
            className="kd-btn kd-btn-ghost px-2 py-1 text-[11px]"
            onClick={() => setShowOverlay((v) => !v)}
            title="Toggle DICOM corner annotations"
          >
            {showOverlay ? <Eye size={12} /> : <EyeOff size={12} />} HUD
          </button>

          <button
            type="button"
            className="kd-btn kd-btn-ghost px-2 py-1 text-[11px]"
            onClick={resetView}
            title="Reset Window/Level, zoom, rotation, and pan (R)"
          >
            <RotateCcw size={12} /> Reset
          </button>

          <button
            type="button"
            className="kd-btn kd-btn-ghost ml-auto px-2 py-1 text-[11px]"
            onClick={downloadSnapshotPng}
            disabled={!pixels}
            title="Save current windowed slice as PNG"
          >
            <Camera size={12} /> Save PNG
          </button>
        </div>

        {/* Viewport canvas stage */}
        <div
          ref={viewportRef}
          tabIndex={0}
          role="region"
          aria-label="DICOM 2D slice viewport"
          onWheel={onWheel}
          onKeyDown={onKeyDown}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={onPointerUp}
          onPointerCancel={onPointerUp}
          className={`relative flex h-[62vh] min-h-[380px] max-h-[760px] w-full select-none items-center justify-center overflow-hidden rounded-xl border border-line bg-black outline-none focus:ring-2 focus:ring-sage/50 ${cursorClass}`}
        >
          {pixels ? (
            <div
              className="relative flex items-center justify-center"
              style={{
                transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom}) rotate(${rotation}deg)`,
                transformOrigin: 'center center',
              }}
            >
              <canvas
                ref={canvasRef}
                className="block max-h-[60vh] max-w-full object-contain"
                style={{ imageRendering: zoom >= 2 ? 'pixelated' : 'auto' }}
              />
              {/* Ruler measurement overlay */}
              {measure && pixels && (
                <svg
                  className="pointer-events-none absolute inset-0 h-full w-full"
                  viewBox={`0 0 ${pixels.cols} ${pixels.rows}`}
                  preserveAspectRatio="none"
                >
                  <line
                    x1={measure.x1}
                    y1={measure.y1}
                    x2={measure.x2}
                    y2={measure.y2}
                    stroke="#4ade80"
                    strokeWidth={Math.max(1.5, Math.max(pixels.cols, pixels.rows) / 260)}
                  />
                  <circle
                    cx={measure.x1}
                    cy={measure.y1}
                    r={Math.max(2.5, Math.max(pixels.cols, pixels.rows) / 150)}
                    fill="#4ade80"
                  />
                  <circle
                    cx={measure.x2}
                    cy={measure.y2}
                    r={Math.max(2.5, Math.max(pixels.cols, pixels.rows) / 150)}
                    fill="#4ade80"
                  />
                </svg>
              )}
            </div>
          ) : loadingSlice ? (
            <div className="flex items-center gap-2 text-xs text-white/75">
              <Loader2 size={16} className="animate-spin" /> Decoding slice…
            </div>
          ) : sliceError ? (
            <p className="max-w-sm px-4 text-center text-xs text-red-300">{sliceError}</p>
          ) : (
            <p className="text-xs text-white/60">No slices in this series.</p>
          )}

          {/* Subtle loading indicator while scrubbing uncached slices */}
          {loadingSlice && pixels && (
            <div className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 rounded-full bg-black/70 p-2 text-white/80">
              <Loader2 size={14} className="animate-spin" />
            </div>
          )}

          {/* Measurement pill */}
          {measureLabel && (
            <div className="pointer-events-none absolute left-1/2 top-3 -translate-x-1/2 rounded-full border border-emerald-400/50 bg-black/80 px-3 py-0.5 font-mono text-xs font-semibold text-emerald-300">
              {measureLabel}
            </div>
          )}

          {/* Radiology corner HUD overlays */}
          {showOverlay && activeSeries && activeSlice && (
            <>
              <div className="pointer-events-none absolute left-3 top-2.5 max-w-[48%] space-y-0.5 font-mono text-[11px] leading-tight text-white/85 drop-shadow">
                <p className="truncate font-semibold">
                  {activeSeries.modality ?? 'DICOM'} ·{' '}
                  {activeSeries.series_description ?? `Series ${activeSeries.series_number ?? ''}`}
                </p>
                {study.study_date && <p className="text-white/70">{fmtDate(study.study_date)}</p>}
                {study.institution_name && (
                  <p className="truncate text-white/65">{study.institution_name}</p>
                )}
              </div>

              <div className="pointer-events-none absolute right-3 top-2.5 space-y-0.5 text-right font-mono text-[11px] leading-tight text-white/85 drop-shadow">
                {pixels && (
                  <p>
                    {pixels.cols}×{pixels.rows}
                  </p>
                )}
                {activeSlice.instance.slice_location != null && (
                  <p className="text-white/70">
                    Loc: {activeSlice.instance.slice_location.toFixed(1)} mm
                  </p>
                )}
                {activeSlice.instance.slice_thickness != null && (
                  <p className="text-white/70">
                    Thick: {activeSlice.instance.slice_thickness} mm
                  </p>
                )}
              </div>

              <div className="pointer-events-none absolute bottom-2.5 left-3 space-y-0.5 font-mono text-[11px] leading-tight text-white/85 drop-shadow">
                {pixels?.format !== 'rgb8' && (
                  <p>
                    WC: {Math.round(effWc)} · WW: {Math.round(effWw)}
                  </p>
                )}
                <p className="text-white/70">
                  Zoom: {Math.round(zoom * 100)}%
                  {rotation ? ` · ${rotation}°` : ''}
                  {invert ? ' · INV' : ''}
                </p>
              </div>

              <div className="pointer-events-none absolute bottom-2.5 right-3 text-right font-mono text-[11px] leading-tight text-white/85 drop-shadow">
                <p className="font-semibold">
                  Slice {safeSliceIndex + 1} / {slices.length}
                </p>
                {activeSlice.instance.instance_number != null && (
                  <p className="text-white/70">IM #{activeSlice.instance.instance_number}</p>
                )}
              </div>
            </>
          )}
        </div>

        {/* Slice Scrubber + Cine Controls */}
        {slices.length > 1 && (
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <button
              type="button"
              className="kd-btn kd-btn-outline px-2.5 py-1 text-xs"
              onClick={() => setPlaying((p) => !p)}
              aria-label={playing ? 'Pause cine playback' : 'Play cine loop'}
            >
              {playing ? <Pause size={13} /> : <Play size={13} />}
              {playing ? 'Pause' : 'Play'}
            </button>
            <button
              type="button"
              className="kd-btn kd-btn-ghost px-2 py-1 font-mono text-[11px]"
              onClick={() => setFps((f) => (f === 6 ? 12 : 6))}
              title="Toggle cine playback speed"
            >
              {fps} fps
            </button>
            <button
              type="button"
              className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
              disabled={safeSliceIndex <= 0}
              aria-label="Previous slice"
              onClick={() => setSliceIndex((i) => Math.max(0, i - 1))}
            >
              <ChevronLeft size={14} />
            </button>
            <input
              type="range"
              min={0}
              max={slices.length - 1}
              value={safeSliceIndex}
              aria-label="Slice position"
              onChange={(e) => {
                setPlaying(false)
                setSliceIndex(Number(e.target.value))
              }}
              className="min-w-36 flex-1 accent-[var(--kd-sage)]"
            />
            <button
              type="button"
              className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
              disabled={safeSliceIndex >= slices.length - 1}
              aria-label="Next slice"
              onClick={() => setSliceIndex((i) => Math.min(slices.length - 1, i + 1))}
            >
              <ChevronRight size={14} />
            </button>
            <span className="min-w-20 text-right font-mono text-xs text-ink2">
              {safeSliceIndex + 1} / {slices.length}
            </span>
          </div>
        )}
      </div>
    </div>
  )
}
