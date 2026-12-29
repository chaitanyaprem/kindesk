import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react'
import {
  AlertTriangle,
  Check,
  ChevronRight,
  Contrast,
  Copy,
  Download,
  FileText,
  Image as ImageIcon,
  KeyRound,
  Layers,
  Loader2,
  Lock,
  Maximize2,
  Pencil,
  Plus,
  RotateCcw,
  Search,
  Sun,
  Trash2,
  X,
  ZoomIn,
} from 'lucide-react'
import type {
  AnalysisOverview,
  BiomarkerRow,
  Condition,
  DocumentDetailResponse,
  DocumentRecord,
  DocumentSearchHit,
  Scenario,
  ScenarioMatchingDocument,
  ScenarioStatus,
  SseIngestEvent,
} from '../types'
import {
  ApiError,
  analyseSavedReports,
  attachDocumentToCondition,
  attachDocumentToScenario,
  bulkAttachDocumentsToScenario,
  createScenario,
  deleteDocument,
  deleteScenario,
  detachDocumentFromCondition,
  detachDocumentFromScenario,
  getAnalysisOverview,
  getDocument,
  getDocumentStatus,
  getFhirBundle,
  listConditions,
  listDocuments,
  listMatchingScenarioDocuments,
  listScenarios,
  originalFileUrl,
  pageUrl,
  patchBiomarker,
  patchDocument,
  patchMember,
  patchScenario,
  downloadDocumentFiles,
  reextractDocument,
  searchDocuments,
  streamGetSSE,
  unlockDocument,
  documentEventsUrl,
} from '../lib/api'
import { copyText, fmtDate, fmtNum, statusMeta } from '../lib/format'
import { DicomViewport } from './DicomViewport'

interface Props {
  memberId: string
  firstName: string
  formerNames?: string[]
  selectedDocId: string | null
  onSelectDoc: (docId: string | null) => void
  /** Deep-link pre-selection (the /reports?scenario_id=… query param). */
  initialScenarioId?: number | null
  /** Deep-link pre-selection (the /reports?condition_id=… query param). */
  initialConditionId?: number | null
  onUploadRequest: (kind: 'lab_pdf' | 'scan' | 'dicom') => void
  /** Bumped by App after an upload completes so lists/details refresh. */
  docsVersion: number
  onCountChanged: () => void
  onMemberUpdated?: () => void
  onAskAboutDoc: (question: string) => void
}

const IN_PROGRESS: Record<string, true> = { queued: true, processing: true, running: true }

type KindFilter = 'all' | 'lab_pdf' | 'prescription' | 'scan' | 'dicom' | 'vaccination_card'

const KIND_FILTERS: { key: KindFilter; label: string }[] = [
  { key: 'all', label: 'All' },
  { key: 'lab_pdf', label: 'Lab PDF' },
  { key: 'prescription', label: 'Prescription' },
  { key: 'scan', label: 'Scan' },
  { key: 'dicom', label: 'DICOM' },
  { key: 'vaccination_card', label: 'Vaccination card' },
]

/**
 * Compact kind filter. 'lab_pdf' is the UI label; the backend also matches the
 * 'lab' kind that PDF uploads without an explicit kind are stored as.
 */
function KindFilterPills({
  value,
  onChange,
}: {
  value: KindFilter
  onChange: (next: KindFilter) => void
}) {
  return (
    <div className="mb-2 flex flex-wrap gap-1.5" role="group" aria-label="Filter by document type">
      {KIND_FILTERS.map((f) => (
        <button
          key={f.key}
          type="button"
          className={`rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition ${
            value === f.key
              ? 'border-sage/60 bg-raised text-ink'
              : 'border-line text-ink3 hover:text-ink'
          }`}
          aria-pressed={value === f.key}
          onClick={() => onChange(f.key)}
        >
          {f.label}
        </button>
      ))}
    </div>
  )
}

/** Debounced full-text search box for the document sidebar. */
function DocumentSearchBox({
  value,
  onChange,
}: {
  value: string
  onChange: (next: string) => void
}) {
  return (
    <div className="relative mb-2">
      <Search
        size={13}
        className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-ink3"
      />
      <input
        type="text"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder="Search reports, notes, text…"
        aria-label="Search this member's documents"
        className="w-full rounded-lg border border-line bg-canvas py-1.5 pl-7 pr-7 text-xs text-ink outline-none focus:border-sage/60"
      />
      {value && (
        <button
          type="button"
          aria-label="Clear search"
          className="absolute right-1.5 top-1/2 -translate-y-1/2 rounded p-0.5 text-ink3 hover:text-ink"
          onClick={() => onChange('')}
        >
          <X size={12} />
        </button>
      )}
    </div>
  )
}

/**
 * FTS5 snippet renderer: matched terms arrive wrapped in plain [[ ]] markers
 * and are rendered as React <mark> nodes — never as HTML.
 */
function HighlightedSnippet({ text }: { text: string }) {
  const parts: ReactNode[] = []
  const pattern = /\[\[(.+?)\]\]/g
  let cursor = 0
  let key = 0
  let match: RegExpExecArray | null
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > cursor) parts.push(text.slice(cursor, match.index))
    parts.push(
      <mark key={key++} className="rounded bg-sage/25 px-0.5 text-ink">
        {match[1]}
      </mark>,
    )
    cursor = match.index + match[0].length
  }
  if (cursor < text.length) parts.push(text.slice(cursor))
  return <>{parts}</>
}

/** BM25 hits for the active query; clicking one opens that document. */
function SearchHitList({
  hits,
  selectedDocId,
  onSelect,
}: {
  hits: DocumentSearchHit[]
  selectedDocId: string | null
  onSelect: (docId: string) => void
}) {
  return (
    <ul className="space-y-2">
      {hits.map((hit) => (
        <li key={hit.document_id}>
          <button
            type="button"
            onClick={() => onSelect(hit.document_id)}
            className={`kd-card block w-full p-3 text-left transition ${
              hit.document_id === selectedDocId ? 'border-sage/60 bg-raised' : 'hover:border-sage/30'
            }`}
          >
            <p className="truncate text-sm font-medium">{hit.title ?? 'Untitled document'}</p>
            <p className="mt-0.5 text-[11px] text-ink3">
              {fmtDate(hit.report_date)} · {hit.kind ?? hit.modality ?? 'document'}
              {hit.provider_org ? ` · ${hit.provider_org}` : ''}
            </p>
            <p className="mt-1.5 text-xs leading-relaxed text-ink2">
              <HighlightedSnippet text={hit.snippet} />
            </p>
          </button>
        </li>
      ))}
    </ul>
  )
}

const STAGE_LABEL: Record<string, string> = {
  queued: 'Queued in your local vault',
  recovering: 'Recovering interrupted job',
  extracting: 'MedGemma 2 is reading the pages',
  normalizing: 'Normalizing biomarkers (LOINC · UCUM)',
  done: 'Done',
  failed: 'Extraction failed',
  not_analyzed: 'Saved, not analysed',
  awaiting_password: 'Waiting for the PDF password',
}

function isPdfDocument(doc: DocumentRecord): boolean {
  return doc.mime_type === 'application/pdf' || (doc.modality ?? '').toLowerCase() === 'pdf'
}

function isDicomDocument(doc: DocumentRecord): boolean {
  return (
    (doc.modality ?? '').toLowerCase() === 'dicom' ||
    doc.mime_type === 'application/dicom' ||
    (doc.kind ?? '').toLowerCase() === 'dicom'
  )
}

/**
 * Use the multi-page report + biomarker-table view for PDFs, multi-page image
 * documents (e.g. multi-page TIFF report scans), anything with extracted
 * biomarkers, or images tagged as lab_pdf / prescription. Only single-page
 * medical scans (X-ray / MRI / ultrasound) use the pan/contrast ScanViewport.
 */
function isReportView(
  doc: DocumentRecord,
  pageCount: number,
  biomarkerCount: number,
): boolean {
  if (isPdfDocument(doc)) return true
  if (pageCount > 1 || biomarkerCount > 0) return true
  const kind = (doc.kind ?? '').trim().toLowerCase()
  return kind === 'lab_pdf' || kind === 'lab' || kind === 'prescription'
}

/**
 * Reference-range cell text.
 * - When the extractor converted units (raw_unit ≠ unit), ref_low/ref_high are in
 *   `unit` — prefer them over the unconverted ref_text.
 * - One-sided bounds render as '≤ high' / '≥ low', never '— – 5.7'.
 */
function formatRefRange(b: BiomarkerRow): string {
  const hasBounds = b.ref_low != null || b.ref_high != null
  const rangeText =
    b.ref_low != null && b.ref_high != null
      ? `${fmtNum(b.ref_low)} – ${fmtNum(b.ref_high)}`
      : b.ref_high != null
        ? `≤ ${fmtNum(b.ref_high)}`
        : `≥ ${fmtNum(b.ref_low)}`
  const unitSuffix = b.unit ? ` ${b.unit}` : ''
  const unitConverted =
    !!b.raw_unit && !!b.unit && b.raw_unit.trim().toLowerCase() !== b.unit.trim().toLowerCase()
  if (unitConverted && hasBounds) return `${rangeText}${unitSuffix}`
  if (b.ref_text) return b.ref_text
  if (hasBounds) return `${rangeText}${unitSuffix}`
  return '—'
}

function DocStatusPill({ status }: { status: string }) {
  if (status === 'completed') return null
  if (IN_PROGRESS[status]) {
    return (
      <span className="kd-badge kd-badge-warn">
        <Loader2 size={10} className="animate-spin" /> Processing…
      </span>
    )
  }
  if (status === 'password_required') {
    return (
      <span className="kd-badge kd-badge-warn">
        <Lock size={10} /> Password required
      </span>
    )
  }
  if (status === 'failed') {
    return (
      <span className="kd-badge kd-badge-bad">
        <AlertTriangle size={10} /> Failed
      </span>
    )
  }
  if (status === 'not_analyzed') {
    return <span className="kd-badge kd-badge-neutral">Saved</span>
  }
  return <span className="kd-badge kd-badge-neutral">{status}</span>
}

// ---------------------------------------------------------------------------
// Inline editable biomarker value cell
// ---------------------------------------------------------------------------

function ValueCell({
  marker,
  memberId,
  onSaved,
}: {
  marker: BiomarkerRow
  memberId: string
  onSaved: (updated: BiomarkerRow) => void
}) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const aiOriginal = (() => {
    if (!marker.original_ai_value) return null
    try {
      const parsed = JSON.parse(marker.original_ai_value) as {
        value_num?: number | null
        value_text?: string | null
        unit?: string | null
      }
      const v = parsed.value_num ?? parsed.value_text
      return v === null || v === undefined ? null : `${v}${parsed.unit ? ` ${parsed.unit}` : ''}`
    } catch {
      return marker.original_ai_value
    }
  })()

  async function save() {
    const trimmed = draft.trim()
    if (!trimmed) {
      setError('Enter a value — empty is not allowed.')
      return
    }
    setSaving(true)
    setError(null)
    // Strict parse: optional comparator + exactly one number, nothing else.
    // Anything else ('Normal', 'Nil', 'Reactive'…) is stored as qualitative text.
    const parsed = /^\s*(<=|>=|<|>)?\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*$/.exec(trimmed)
    const body = parsed
      ? { value_num: Number(parsed[2]), comparator: parsed[1] ?? null, value_text: null }
      : { value_text: trimmed, value_num: null, comparator: null }
    try {
      const updated = await patchBiomarker(memberId, marker.id, body)
      onSaved(updated)
      setEditing(false)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Save failed')
    } finally {
      setSaving(false)
    }
  }

  if (editing) {
    return (
      <div className="flex flex-col gap-1">
        <div className="flex items-center gap-1.5">
          <input
            className="kd-input w-28 px-2 py-1 font-mono text-sm"
            value={draft}
            autoFocus
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') void save()
              if (e.key === 'Escape') setEditing(false)
            }}
            aria-label={`Edit value for ${marker.display_name}`}
          />
          <button
            className="kd-btn kd-btn-primary px-2.5 py-1 text-xs"
            onClick={() => void save()}
            disabled={saving}
            title="Save & verify"
          >
            {saving ? <Loader2 size={12} className="animate-spin" /> : <Check size={12} />}
          </button>
          <button
            className="kd-btn kd-btn-ghost px-1.5 py-1 text-xs"
            onClick={() => setEditing(false)}
            title="Cancel"
          >
            <X size={12} />
          </button>
        </div>
        {error && <p className="text-[11px]" style={{ color: 'var(--kd-bad)' }}>{error}</p>}
      </div>
    )
  }

  return (
    <button
      className="group/value flex flex-col items-start gap-0.5 text-left"
      onClick={() => {
        const base =
          fmtNum(marker.value_num) === '—' ? (marker.value_text ?? '') : fmtNum(marker.value_num)
        setDraft(marker.comparator ? `${marker.comparator} ${base}` : base)
        setError(null)
        setEditing(true)
      }}
      title="Click to verify or edit this value"
    >
      <span className="inline-flex items-center gap-1.5">
        <span className="font-mono text-sm font-semibold group-hover/value:text-sage">
          {marker.comparator ?? ''}
          {fmtNum(marker.value_num) === '—' ? marker.value_text ?? '—' : fmtNum(marker.value_num)}
          {marker.unit ? ` ${marker.unit}` : ''}
        </span>
        {marker.verified === 1 && (
          <span className="kd-badge kd-badge-ok px-1.5 py-0 text-[10px]">✓ Verified</span>
        )}
      </span>
      {aiOriginal && (
        <span className="text-[10px] text-ink3" title={`Original AI-extracted value: ${aiOriginal}`}>
          AI read: {aiOriginal}
        </span>
      )}
    </button>
  )
}

// ---------------------------------------------------------------------------
// Scan viewport (non-destructive zoom / pan / brightness / contrast / invert)
// ---------------------------------------------------------------------------

function ScanViewport({
  memberId,
  docId,
  pageKey,
}: {
  memberId: string
  docId: string
  pageKey: string
}) {
  const [zoom, setZoom] = useState(1)
  const [brightness, setBrightness] = useState(1)
  const [contrast, setContrast] = useState(1)
  const [invert, setInvert] = useState(false)
  const [pan, setPan] = useState({ x: 0, y: 0 })
  const [fullscreen, setFullscreen] = useState(false)
  const dragRef = useRef<{ startX: number; startY: number; baseX: number; baseY: number } | null>(null)

  const reset = () => {
    setZoom(1)
    setBrightness(1)
    setContrast(1)
    setInvert(false)
    setPan({ x: 0, y: 0 })
  }

  // Escape closes the fullscreen overlay.
  useEffect(() => {
    if (!fullscreen) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setFullscreen(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [fullscreen])

  const filter = `brightness(${brightness}) contrast(${contrast})${invert ? ' invert(1)' : ''}`
  const src = pageUrl(memberId, docId, 1)

  function onPointerDown(e: ReactPointerEvent<HTMLDivElement>) {
    if (zoom <= 1) return
    dragRef.current = { startX: e.clientX, startY: e.clientY, baseX: pan.x, baseY: pan.y }
    e.currentTarget.setPointerCapture(e.pointerId)
  }
  function onPointerMove(e: ReactPointerEvent<HTMLDivElement>) {
    const d = dragRef.current
    if (!d) return
    setPan({ x: d.baseX + (e.clientX - d.startX), y: d.baseY + (e.clientY - d.startY) })
  }
  function onPointerUp(e: ReactPointerEvent<HTMLDivElement>) {
    dragRef.current = null
    if (e.currentTarget.hasPointerCapture(e.pointerId)) {
      e.currentTarget.releasePointerCapture(e.pointerId)
    }
  }

  const image = (
    <img
      key={pageKey}
      src={src}
      alt="Medical scan page 1"
      draggable={false}
      className="max-h-full max-w-full select-none object-contain transition-transform duration-75"
      style={{
        transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})`,
        filter,
        cursor: zoom > 1 ? (dragRef.current ? 'grabbing' : 'grab') : 'default',
      }}
    />
  )

  const sliders = (
    <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-xs text-ink2">
      <label className="flex items-center gap-2">
        <ZoomIn size={13} className="text-ink3" /> Zoom
        <input
          type="range"
          min={50}
          max={300}
          step={5}
          value={Math.round(zoom * 100)}
          onChange={(e) => setZoom(Number(e.target.value) / 100)}
          className="w-28 accent-[var(--kd-sage)]"
        />
        <span className="w-10 font-mono text-[11px]">{Math.round(zoom * 100)}%</span>
      </label>
      <label className="flex items-center gap-2">
        <Sun size={13} className="text-ink3" /> Brightness
        <input
          type="range"
          min={50}
          max={200}
          step={5}
          value={Math.round(brightness * 100)}
          onChange={(e) => setBrightness(Number(e.target.value) / 100)}
          className="w-24 accent-[var(--kd-sage)]"
        />
        <span className="w-10 font-mono text-[11px]">{Math.round(brightness * 100)}%</span>
      </label>
      <label className="flex items-center gap-2">
        <Contrast size={13} className="text-ink3" /> Contrast
        <input
          type="range"
          min={50}
          max={200}
          step={5}
          value={Math.round(contrast * 100)}
          onChange={(e) => setContrast(Number(e.target.value) / 100)}
          className="w-24 accent-[var(--kd-sage)]"
        />
        <span className="w-10 font-mono text-[11px]">{Math.round(contrast * 100)}%</span>
      </label>
      <button
        className={`kd-btn px-3 py-1 text-xs ${invert ? 'kd-btn-primary' : 'kd-btn-outline'}`}
        onClick={() => setInvert((v) => !v)}
        title="Invert radiograph"
      >
        Invert
      </button>
      <button className="kd-btn kd-btn-outline px-3 py-1 text-xs" onClick={reset}>
        <RotateCcw size={12} /> Reset
      </button>
      <button
        className="kd-btn kd-btn-outline px-3 py-1 text-xs"
        onClick={() => setFullscreen(true)}
        title="Fullscreen lightbox"
      >
        <Maximize2 size={12} /> Fullscreen
      </button>
    </div>
  )

  return (
    <div className="space-y-3">
      <div
        className="relative flex h-[55vh] min-h-72 items-center justify-center overflow-hidden rounded-xl border border-line bg-backdrop"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={onPointerUp}
        onPointerCancel={onPointerUp}
      >
        {image}
        {zoom > 1 && (
          <span className="absolute bottom-2 left-2 rounded-full bg-canvas/80 px-2 py-0.5 text-[10px] text-ink3">
            Drag to pan
          </span>
        )}
      </div>
      {sliders}

      {fullscreen && (
        <div
          className="fixed inset-0 z-50 flex flex-col bg-black/90 p-4"
          role="dialog"
          aria-label="Fullscreen scan view"
        >
          <div className="flex justify-end">
            <button
              className="kd-btn kd-btn-ghost px-3 py-1.5 text-xs text-white hover:bg-white/10 hover:text-white"
              onClick={() => setFullscreen(false)}
            >
              <X size={14} /> Close
            </button>
          </div>
          <div
            className="flex min-h-0 flex-1 items-center justify-center overflow-hidden"
            onPointerDown={onPointerDown}
            onPointerMove={onPointerMove}
            onPointerUp={onPointerUp}
            onPointerCancel={onPointerUp}
          >
            {image}
          </div>
          <div className="mt-3 flex justify-center text-white [&_span]:text-white/70 [&_label]:text-white/80">
            {sliders}
          </div>
        </div>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Clinical episodes / scenarios (P5)
// ---------------------------------------------------------------------------

const SCENARIO_STATUS_OPTIONS: { value: ScenarioStatus; label: string }[] = [
  { value: 'active', label: 'Active' },
  { value: 'monitoring', label: 'Monitoring' },
  { value: 'resolved', label: 'Resolved' },
  { value: 'archived', label: 'Archived' },
]

const SCENARIO_COLORS = ['#5f8f76', '#c08552', '#5b7fa6', '#8a6fa8', '#b0605f', '#4d8a8a']

function ScenarioDot({ color }: { color: string | null }) {
  return (
    <span
      className="h-2 w-2 shrink-0 rounded-full"
      style={{ backgroundColor: color ?? 'var(--kd-sage)' }}
    />
  )
}

/** Sidebar episodes bar: one filter pill per episode (color dot + doc count). */
function ScenarioBar({
  scenarios,
  activeId,
  onSelect,
  onManage,
}: {
  scenarios: Scenario[]
  activeId: number | null
  onSelect: (id: number | null) => void
  onManage: () => void
}) {
  return (
    <div className="mb-2">
      <div className="mb-1 flex items-center justify-between">
        <h3 className="text-[10px] font-semibold uppercase tracking-[0.18em] text-ink3">
          Episodes
        </h3>
        <button
          type="button"
          className="inline-flex items-center gap-1 rounded-full border border-line px-2 py-0.5 text-[10px] font-medium text-ink3 transition hover:text-ink"
          onClick={onManage}
        >
          <Plus size={10} /> Episode
        </button>
      </div>
      {scenarios.length === 0 ? (
        <p className="text-[11px] text-ink3">
          No episodes yet — group reports into a clinical episode.
        </p>
      ) : (
        <div className="flex flex-wrap gap-1.5" role="group" aria-label="Filter by episode">
          <button
            type="button"
            aria-pressed={activeId === null}
            onClick={() => onSelect(null)}
            className={`rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition ${
              activeId === null
                ? 'border-sage/60 bg-raised text-ink'
                : 'border-line text-ink3 hover:text-ink'
            }`}
          >
            All
          </button>
          {scenarios.map((s) => (
            <button
              key={s.id}
              type="button"
              aria-pressed={activeId === s.id}
              onClick={() => onSelect(activeId === s.id ? null : s.id)}
              title={s.title}
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition ${
                activeId === s.id
                  ? 'border-sage/60 bg-raised text-ink'
                  : 'border-line text-ink3 hover:text-ink'
              }`}
            >
              <ScenarioDot color={s.color} />
              <span className="max-w-28 truncate">{s.title}</span>
              <span className="text-[10px] text-ink3">{s.document_count}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

/** Sidebar conditions bar: one filter pill per long-term condition (doc count). */
function ConditionBar({
  conditions,
  activeId,
  onSelect,
}: {
  conditions: Condition[]
  activeId: number | null
  onSelect: (id: number | null) => void
}) {
  if (conditions.length === 0) return null
  return (
    <div className="mb-2">
      <div className="mb-1 flex items-center justify-between">
        <h3 className="text-[10px] font-semibold uppercase tracking-[0.18em] text-ink3">
          Conditions
        </h3>
        {activeId !== null && (
          <button
            type="button"
            className="inline-flex items-center gap-1 rounded-full border border-line px-2 py-0.5 text-[10px] font-medium text-ink3 transition hover:text-ink"
            onClick={() => onSelect(null)}
          >
            <X size={10} /> Clear
          </button>
        )}
      </div>
      <div className="flex flex-wrap gap-1.5" role="group" aria-label="Filter by condition">
        {conditions.map((c) => (
          <button
            key={c.id}
            type="button"
            aria-pressed={activeId === c.id}
            onClick={() => onSelect(activeId === c.id ? null : c.id)}
            title={c.name}
            className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition ${
              activeId === c.id
                ? 'border-sage/60 bg-raised text-ink'
                : 'border-line text-ink3 hover:text-ink'
            }`}
          >
            <span className="max-w-28 truncate">{c.name}</span>
            <span className="text-[10px] text-ink3">{c.document_count}</span>
          </button>
        ))}
      </div>
    </div>
  )
}

/** Episode manager: create, edit (title / status / dates / color) and delete. */
function ScenarioManagerModal({
  memberId,
  scenarios,
  conditions,
  onClose,
  onChanged,
}: {
  memberId: string
  scenarios: Scenario[]
  conditions: Condition[]
  onClose: () => void
  onChanged: () => Promise<void> | void
}) {
  const [editingId, setEditingId] = useState<number | null>(null)
  const [title, setTitle] = useState('')
  const [description, setDescription] = useState('')
  const [status, setStatus] = useState<ScenarioStatus>('active')
  const [startedOn, setStartedOn] = useState('')
  const [endedOn, setEndedOn] = useState('')
  const [color, setColor] = useState('')
  const [conditionId, setConditionId] = useState<number | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null)
  const [busyId, setBusyId] = useState<number | null>(null)

  // Date-range preview & bulk attach for existing reports within [startedOn, endedOn]
  const [matchingDocs, setMatchingDocs] = useState<ScenarioMatchingDocument[]>([])
  const [matchingLoading, setMatchingLoading] = useState(false)
  const [matchingError, setMatchingError] = useState<string | null>(null)
  const [selectedDocIds, setSelectedDocIds] = useState<string[]>([])

  const isoDateRe = /^\d{4}-\d{2}-\d{2}$/
  const validStart = isoDateRe.test(startedOn.trim()) ? startedOn.trim() : null
  const validEnd = isoDateRe.test(endedOn.trim()) ? endedOn.trim() : null
  const hasDateRange = Boolean(validStart || validEnd)
  const invertedRange = Boolean(validStart && validEnd && validStart > validEnd)

  useEffect(() => {
    if (!hasDateRange) {
      setMatchingDocs([])
      setSelectedDocIds([])
      setMatchingError(null)
      setMatchingLoading(false)
      return
    }
    if (invertedRange) {
      setMatchingDocs([])
      setSelectedDocIds([])
      setMatchingError('Start date must not be after end date.')
      setMatchingLoading(false)
      return
    }
    let cancelled = false
    setMatchingLoading(true)
    setMatchingError(null)
    const timer = window.setTimeout(() => {
      void listMatchingScenarioDocuments(memberId, {
        startedOn: validStart,
        endedOn: validEnd,
        scenarioId: editingId,
      })
        .then((res) => {
          if (cancelled) return
          setMatchingDocs(res.documents)
          // Pre-check all matching reports not yet attached so users just uncheck unrelated ones.
          setSelectedDocIds(
            res.documents.filter((d) => !d.already_attached).map((d) => d.id),
          )
        })
        .catch((err) => {
          if (!cancelled) {
            setMatchingDocs([])
            setSelectedDocIds([])
            setMatchingError(
              err instanceof Error ? err.message : 'Could not check matching reports.',
            )
          }
        })
        .finally(() => {
          if (!cancelled) setMatchingLoading(false)
        })
    }, 180)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [memberId, validStart, validEnd, hasDateRange, invertedRange, editingId])

  function toggleMatchDoc(docId: string) {
    setSelectedDocIds((prev) =>
      prev.includes(docId) ? prev.filter((id) => id !== docId) : [...prev, docId],
    )
  }

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  function resetForm() {
    setEditingId(null)
    setTitle('')
    setDescription('')
    setStatus('active')
    setStartedOn('')
    setEndedOn('')
    setColor('')
    setConditionId(null)
    setMatchingDocs([])
    setSelectedDocIds([])
    setMatchingError(null)
    setError(null)
  }

  function startEdit(s: Scenario) {
    setEditingId(s.id)
    setTitle(s.title)
    setDescription(s.description ?? '')
    setStatus((s.status as ScenarioStatus) ?? 'active')
    setStartedOn(s.started_on ?? '')
    setEndedOn(s.ended_on ?? '')
    setColor(s.color ?? '')
    setConditionId(s.condition_id ?? null)
    setError(null)
  }

  async function save(e: React.FormEvent) {
    e.preventDefault()
    const trimmed = title.trim()
    if (!trimmed) {
      setError('Episode title cannot be blank.')
      return
    }
    if (invertedRange) {
      setError('Start date must not be after end date.')
      return
    }
    setSaving(true)
    setError(null)
    const body = {
      title: trimmed,
      description: description.trim() || null,
      status,
      started_on: startedOn.trim() || null,
      ended_on: endedOn.trim() || null,
      color: color || null,
      condition_id: conditionId,
    }
    try {
      const saved =
        editingId === null
          ? await createScenario(memberId, body)
          : await patchScenario(memberId, editingId, body)
      if (selectedDocIds.length > 0) {
        await bulkAttachDocumentsToScenario(memberId, saved.id, selectedDocIds)
      }
      resetForm()
      await onChanged()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save the episode.')
    } finally {
      setSaving(false)
    }
  }

  async function remove(id: number) {
    setBusyId(id)
    setError(null)
    try {
      await deleteScenario(memberId, id)
      if (editingId === id) resetForm()
      setConfirmDeleteId(null)
      await onChanged()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not delete the episode.')
    } finally {
      setBusyId(null)
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/55 p-4 backdrop-blur-sm sm:p-8"
      role="dialog"
      aria-modal="true"
      aria-label="Episode manager"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className="kd-card w-full max-w-lg p-6 shadow-2xl">
        <div className="flex items-center justify-between">
          <h1 className="font-serif text-2xl tracking-tight">Episodes</h1>
          <button
            className="kd-btn kd-btn-ghost px-2.5"
            onClick={onClose}
            aria-label="Close episode manager"
          >
            <X size={17} />
          </button>
        </div>
        <p className="mt-1 text-xs text-ink3">
          Group reports, prescriptions and scans into one clinical episode.
        </p>

        <ul className="mt-4 space-y-2" aria-label="Existing episodes">
          {scenarios.length === 0 && <li className="text-sm text-ink3">No episodes yet.</li>}
          {scenarios.map((s) => (
            <li key={s.id} className="rounded-xl border border-line bg-raised/50 p-3">
              <div className="flex items-start gap-2">
                <span className="mt-1.5">
                  <ScenarioDot color={s.color} />
                </span>
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium">{s.title}</p>
                  {s.condition_name && (
                    <span className="kd-badge kd-badge-neutral mt-1 inline-flex max-w-full items-center gap-1 text-[10px]">
                      <span className="truncate">{s.condition_name}</span>
                    </span>
                  )}
                  <p className="mt-0.5 text-[11px] text-ink3">
                    {s.status} · {s.document_count} doc{s.document_count === 1 ? '' : 's'}
                    {s.started_on ? ` · from ${fmtDate(s.started_on)}` : ''}
                    {s.ended_on ? ` to ${fmtDate(s.ended_on)}` : ''}
                  </p>
                </div>
                {confirmDeleteId === s.id ? (
                  <span className="flex items-center gap-1">
                    <button
                      className="kd-btn kd-btn-danger px-2 py-0.5 text-[10px]"
                      disabled={busyId === s.id}
                      onClick={() => void remove(s.id)}
                    >
                      {busyId === s.id ? <Loader2 size={10} className="animate-spin" /> : 'Delete?'}
                    </button>
                    <button
                      className="kd-btn kd-btn-ghost px-1 py-0.5 text-[10px]"
                      onClick={() => setConfirmDeleteId(null)}
                      aria-label="Cancel delete"
                    >
                      <X size={10} />
                    </button>
                  </span>
                ) : (
                  <span className="flex items-center gap-1">
                    <button
                      className="rounded p-1 text-ink3 hover:text-ink"
                      title="Edit episode"
                      aria-label={`Edit ${s.title}`}
                      onClick={() => startEdit(s)}
                    >
                      <Pencil size={13} />
                    </button>
                    <button
                      className="rounded p-1 text-ink3 hover:text-[var(--kd-bad)]"
                      title="Delete episode"
                      aria-label={`Delete ${s.title}`}
                      onClick={() => setConfirmDeleteId(s.id)}
                    >
                      <Trash2 size={13} />
                    </button>
                  </span>
                )}
              </div>
            </li>
          ))}
        </ul>

        <form onSubmit={save} className="mt-5 space-y-3 border-t border-line pt-4">
          <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
            {editingId === null ? 'New episode' : 'Edit episode'}
          </p>
          <div>
            <label htmlFor="kd-scn-title" className="mb-1 block text-xs font-medium text-ink2">
              Title
            </label>
            <input
              id="kd-scn-title"
              className="kd-input"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              placeholder="e.g. Thyroid workup 2026"
              disabled={saving}
            />
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <div>
              <label htmlFor="kd-scn-status" className="mb-1 block text-xs font-medium text-ink2">
                Status
              </label>
              <select
                id="kd-scn-status"
                className="kd-input"
                value={status}
                onChange={(e) => setStatus(e.target.value as ScenarioStatus)}
                disabled={saving}
              >
                {SCENARIO_STATUS_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="kd-scn-start" className="mb-1 block text-xs font-medium text-ink2">
                Started
              </label>
              <input
                id="kd-scn-start"
                className="kd-input"
                placeholder="YYYY-MM-DD"
                value={startedOn}
                onChange={(e) => setStartedOn(e.target.value)}
                disabled={saving}
              />
            </div>
            <div>
              <label htmlFor="kd-scn-end" className="mb-1 block text-xs font-medium text-ink2">
                Ended
              </label>
              <input
                id="kd-scn-end"
                className="kd-input"
                placeholder="YYYY-MM-DD"
                value={endedOn}
                onChange={(e) => setEndedOn(e.target.value)}
                disabled={saving}
              />
            </div>
          </div>

          {conditions.length > 0 && (
            <div>
              <label htmlFor="kd-scn-condition" className="mb-1 block text-xs font-medium text-ink2">
                Part of long-term condition{' '}
                <span className="font-normal text-ink3">(optional)</span>
              </label>
              <select
                id="kd-scn-condition"
                className="kd-input"
                value={conditionId === null ? '' : String(conditionId)}
                onChange={(e) => setConditionId(e.target.value === '' ? null : Number(e.target.value))}
                disabled={saving}
              >
                <option value="">None</option>
                {conditions.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
              </select>
            </div>
          )}

          {hasDateRange && (
            <div className="rounded-xl border border-line bg-raised/40 p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-xs font-medium text-ink2">
                  Reports in this date range
                  {!matchingLoading && !matchingError && (
                    <span className="ml-1 font-normal text-ink3">
                      ({matchingDocs.length} found
                      {selectedDocIds.length > 0 ? ` · ${selectedDocIds.length} to attach` : ''})
                    </span>
                  )}
                </span>
                {matchingDocs.some((d) => !d.already_attached) && (
                  <div className="flex items-center gap-2 text-[11px]">
                    <button
                      type="button"
                      className="text-sage hover:underline"
                      disabled={saving}
                      onClick={() =>
                        setSelectedDocIds(
                          matchingDocs.filter((d) => !d.already_attached).map((d) => d.id),
                        )
                      }
                    >
                      Select all
                    </button>
                    <span className="text-ink3">·</span>
                    <button
                      type="button"
                      className="text-ink3 hover:text-ink hover:underline"
                      disabled={saving}
                      onClick={() => setSelectedDocIds([])}
                    >
                      None
                    </button>
                  </div>
                )}
              </div>

              {matchingLoading ? (
                <p className="mt-2 flex items-center gap-1.5 text-xs text-ink3">
                  <Loader2 size={12} className="animate-spin" /> Finding dated reports…
                </p>
              ) : matchingError ? (
                <p className="mt-2 text-xs" style={{ color: 'var(--kd-bad)' }}>
                  {matchingError}
                </p>
              ) : matchingDocs.length === 0 ? (
                <p className="mt-1.5 text-[11px] text-ink3">
                  No dated reports found between {validStart ?? 'start'} and {validEnd ?? 'present'}.
                </p>
              ) : (
                <ul
                  className="mt-2 max-h-40 space-y-1.5 overflow-y-auto pr-1"
                  aria-label="Matching reports in date range"
                >
                  {matchingDocs.map((d) => {
                    const checked = d.already_attached || selectedDocIds.includes(d.id)
                    return (
                      <li key={d.id}>
                        <label
                          className={`flex items-start gap-2 rounded-lg border px-2.5 py-1.5 text-xs transition ${
                            d.already_attached
                              ? 'border-line/60 bg-canvas/40 text-ink3'
                              : checked
                                ? 'cursor-pointer border-sage/50 bg-canvas text-ink'
                                : 'cursor-pointer border-line bg-canvas/60 text-ink2 hover:border-sage/30'
                          }`}
                        >
                          <input
                            type="checkbox"
                            className="mt-0.5 accent-[var(--kd-sage)]"
                            checked={checked}
                            disabled={saving || d.already_attached}
                            onChange={() => toggleMatchDoc(d.id)}
                          />
                          <span className="min-w-0 flex-1">
                            <span className="block truncate font-medium">
                              {d.title ?? 'Untitled document'}
                            </span>
                            <span className="block text-[10px] text-ink3">
                              {fmtDate(d.report_date)} · {d.kind ?? d.modality ?? 'document'}
                              {d.provider_org ? ` · ${d.provider_org}` : ''}
                            </span>
                          </span>
                          {d.already_attached && (
                            <span className="kd-badge kd-badge-neutral shrink-0 text-[10px]">
                              Attached
                            </span>
                          )}
                        </label>
                      </li>
                    )
                  })}
                </ul>
              )}
            </div>
          )}
          <div>
            <span className="mb-1 block text-xs font-medium text-ink2">Color</span>
            <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Episode color">
              <button
                type="button"
                aria-pressed={color === ''}
                onClick={() => setColor('')}
                className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${
                  color === '' ? 'border-sage/60 bg-raised text-ink' : 'border-line text-ink3'
                }`}
              >
                Default
              </button>
              {SCENARIO_COLORS.map((c) => (
                <button
                  key={c}
                  type="button"
                  aria-label={`Color ${c}`}
                  aria-pressed={color === c}
                  onClick={() => setColor(c)}
                  className={`h-5 w-5 rounded-full border-2 ${
                    color === c ? 'border-ink' : 'border-transparent'
                  }`}
                  style={{ backgroundColor: c }}
                />
              ))}
            </div>
          </div>
          <div>
            <label htmlFor="kd-scn-desc" className="mb-1 block text-xs font-medium text-ink2">
              Description <span className="font-normal text-ink3">(optional)</span>
            </label>
            <textarea
              id="kd-scn-desc"
              className="kd-input min-h-16"
              rows={2}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="e.g. Endocrinology follow-up after an abnormal TSH"
              disabled={saving}
            />
          </div>
          {error && (
            <p role="alert" className="kd-badge kd-badge-bad w-full justify-center whitespace-normal py-2">
              {error}
            </p>
          )}
          <div className="flex justify-end gap-2">
            {editingId !== null && (
              <button
                type="button"
                className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                onClick={resetForm}
                disabled={saving}
              >
                Cancel edit
              </button>
            )}
            <button type="submit" className="kd-btn kd-btn-primary px-3 py-1 text-xs" disabled={saving}>
              {saving ? <Loader2 size={12} className="animate-spin" /> : <Check size={12} />}{' '}
              {editingId === null ? 'Create episode' : 'Save episode'}
              {selectedDocIds.length > 0
                ? ` (+${selectedDocIds.length} report${selectedDocIds.length === 1 ? '' : 's'})`
                : ''}
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}

/** Document header: attached episode tags + a compact attach/detach picker. */
function DocumentScenarioTags({
  scenarios,
  attachedIds,
  busyId,
  onToggle,
  onManage,
}: {
  scenarios: Scenario[]
  attachedIds: number[]
  busyId: number | null
  onToggle: (scenarioId: number, attached: boolean) => void
  onManage: () => void
}) {
  const [open, setOpen] = useState(false)
  const attached = scenarios.filter((s) => attachedIds.includes(s.id))

  return (
    <div className="mt-3 flex flex-wrap items-center gap-1.5">
      <span className="text-[10px] font-semibold uppercase tracking-[0.18em] text-ink3">
        Episodes
      </span>
      {attached.length === 0 && (
        <span className="text-[11px] text-ink3">Not grouped into an episode</span>
      )}
      {attached.map((s) => (
        <span key={s.id} className="kd-badge kd-badge-neutral inline-flex items-center gap-1.5">
          <ScenarioDot color={s.color} />
          <span className="max-w-40 truncate">{s.title}</span>
          <button
            type="button"
            className="rounded p-0.5 text-ink3 hover:text-[var(--kd-bad)]"
            aria-label={`Detach ${s.title}`}
            disabled={busyId === s.id}
            onClick={() => onToggle(s.id, true)}
          >
            {busyId === s.id ? <Loader2 size={10} className="animate-spin" /> : <X size={10} />}
          </button>
        </span>
      ))}
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="inline-flex items-center gap-1 rounded-full border border-line px-2 py-0.5 text-[11px] font-medium text-ink3 transition hover:text-ink"
      >
        <Plus size={11} /> Episode
      </button>
      {open && (
        <div
          className="w-full rounded-xl border border-line bg-raised/50 p-2"
          role="group"
          aria-label="Attach or detach episodes"
        >
          {scenarios.length === 0 ? (
            <p className="px-1 py-1 text-[11px] text-ink3">
              No episodes yet —{' '}
              <button type="button" className="underline" onClick={onManage}>
                create one
              </button>
              .
            </p>
          ) : (
            <div className="flex flex-wrap gap-1.5">
              {scenarios.map((s) => {
                const on = attachedIds.includes(s.id)
                return (
                  <button
                    key={s.id}
                    type="button"
                    aria-pressed={on}
                    disabled={busyId === s.id}
                    onClick={() => onToggle(s.id, on)}
                    title={s.title}
                    className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition disabled:opacity-60 ${
                      on
                        ? 'border-sage/60 bg-raised text-ink'
                        : 'border-line text-ink3 hover:text-ink'
                    }`}
                  >
                    <ScenarioDot color={s.color} />
                    <span className="max-w-40 truncate">{s.title}</span>
                    {on && <Check size={10} />}
                  </button>
                )
              })}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

/** Document header: linked long-term conditions + one-click attach/detach. */
function DocumentConditionTags({
  conditions,
  attachedIds,
  busyId,
  onToggle,
}: {
  conditions: Condition[]
  attachedIds: number[]
  busyId: number | null
  onToggle: (conditionId: number, attached: boolean) => void
}) {
  const attached = conditions.filter((c) => attachedIds.includes(c.id))

  return (
    <div className="mt-3 flex flex-wrap items-center gap-1.5">
      <span className="text-[10px] font-semibold uppercase tracking-[0.18em] text-ink3">
        Conditions
      </span>
      {attached.map((c) => (
        <span key={c.id} className="kd-badge kd-badge-neutral inline-flex items-center gap-1.5">
          <span className="max-w-40 truncate">{c.name}</span>
          <button
            type="button"
            className="rounded p-0.5 text-ink3 hover:text-[var(--kd-bad)]"
            aria-label={`Unlink ${c.name}`}
            disabled={busyId === c.id}
            onClick={() => onToggle(c.id, true)}
          >
            {busyId === c.id ? <Loader2 size={10} className="animate-spin" /> : <X size={10} />}
          </button>
        </span>
      ))}
      {conditions.length === 0 ? (
        <span className="text-[11px] text-ink3">No long-term conditions for this member yet</span>
      ) : (
        conditions.map((c) => {
          const on = attachedIds.includes(c.id)
          if (on) return null
          return (
            <button
              key={c.id}
              type="button"
              aria-pressed={on}
              disabled={busyId === c.id}
              onClick={() => onToggle(c.id, on)}
              title={c.name}
              className="inline-flex items-center gap-1 rounded-full border border-line px-2 py-0.5 text-[11px] font-medium text-ink3 transition hover:text-ink disabled:opacity-60"
            >
              <Plus size={11} />
              <span className="max-w-40 truncate">{c.name}</span>
            </button>
          )
        })
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Sidebar grouping (Month | Year | Flat)
// ---------------------------------------------------------------------------

type ReportsGroupBy = 'month' | 'year' | 'flat'

const GROUP_BY_KEY = 'kindesk.reportsGroupBy'

const GROUP_BY_MODES: { key: ReportsGroupBy; label: string }[] = [
  { key: 'month', label: 'Month' },
  { key: 'year', label: 'Year' },
  { key: 'flat', label: 'Flat' },
]

const MONTH_LABELS = [
  'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
  'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
]

interface DocGroup {
  key: string
  label: string
  docs: DocumentRecord[]
}

/** Persisted grouping mode; anything unrecognized falls back to Month. */
function readReportsGroupBy(): ReportsGroupBy {
  const stored = localStorage.getItem(GROUP_BY_KEY)
  const known = GROUP_BY_MODES.find((mode) => mode.key === stored)
  return known ? known.key : 'month'
}

/** Leading ISO date (YYYY-MM-DD…) — the only shape grouping and labels trust. */
const ISO_DATE_PREFIX = /^\d{4}-\d{2}-\d{2}/

/**
 * Effective report date: the stored/extraction report_date, falling back to
 * the DICOM StudyDate. Non-ISO strings (legacy "12 May 2025") count as
 * undated so month buckets and labels never render NaN.
 */
function effectiveReportDate(
  doc: Pick<DocumentRecord, 'report_date' | 'study_date'>,
): string | null {
  const candidate = doc.report_date ?? doc.study_date ?? null
  return candidate && ISO_DATE_PREFIX.test(candidate) ? candidate.slice(0, 10) : null
}

/** Bucket documents by report_date, newest bucket first, undated last. */
function groupDocuments(docs: DocumentRecord[], mode: 'month' | 'year'): DocGroup[] {
  const buckets = new Map<string, DocGroup>()
  const undated: DocumentRecord[] = []
  for (const doc of docs) {
    const date = effectiveReportDate(doc)
    if (!date) {
      undated.push(doc)
      continue
    }
    const key = mode === 'month' ? date.slice(0, 7) : date.slice(0, 4)
    let bucket = buckets.get(key)
    if (!bucket) {
      const monthIndex = Number(key.slice(5, 7)) - 1
      bucket = {
        key,
        label:
          mode === 'month'
            ? `${MONTH_LABELS[monthIndex] ?? key.slice(5, 7)} ${key.slice(0, 4)}`
            : key,
        docs: [],
      }
      buckets.set(key, bucket)
    }
    bucket.docs.push(doc)
  }
  const groups = [...buckets.values()].sort((a, b) => (a.key < b.key ? 1 : -1))
  if (undated.length > 0) groups.push({ key: 'undated', label: 'Undated', docs: undated })
  return groups
}

function SidebarDocRow({
  doc,
  selected,
  onSelect,
  confirmDeleteId,
  deleting,
  onRequestDelete,
  onCancelDelete,
  onDeleteConfirmed,
}: {
  doc: DocumentRecord
  selected: boolean
  onSelect: (docId: string) => void
  confirmDeleteId: string | null
  deleting: boolean
  onRequestDelete: (docId: string) => void
  onCancelDelete: () => void
  onDeleteConfirmed: (doc: DocumentRecord) => void
}) {
  const eff = effectiveReportDate(doc)
  return (
    <div
      className={`kd-card group relative cursor-pointer p-3 transition ${
        selected ? 'border-sage/60 bg-raised' : 'hover:border-sage/30'
      }`}
      onClick={() => onSelect(doc.id)}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') onSelect(doc.id)
      }}
    >
      <div className="flex items-start gap-2.5">
        <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-canvas text-ink2">
          {isDicomDocument(doc) ? (
            <Layers size={15} />
          ) : isPdfDocument(doc) ? (
            <FileText size={15} />
          ) : (
            <ImageIcon size={15} />
          )}
        </span>
        <div className="min-w-0 flex-1">
          <p className="truncate pr-6 text-sm font-medium">{doc.title ?? 'Untitled document'}</p>
          <p className="mt-0.5 text-[11px] text-ink3">
            {eff ? fmtDate(eff) : `Uploaded ${fmtDate(doc.created_at)}`} · {doc.modality ?? doc.kind ?? 'document'}
          </p>
          <div className="mt-1.5">
            <DocStatusPill status={doc.status} />
          </div>
        </div>
      </div>
      {/* Delete with inline confirmation */}
      <div className="absolute right-2 top-2">
        {confirmDeleteId === doc.id ? (
          <div className="flex items-center gap-1" onClick={(e) => e.stopPropagation()}>
            <button
              className="kd-btn kd-btn-danger px-2 py-0.5 text-[10px]"
              disabled={deleting}
              onClick={() => onDeleteConfirmed(doc)}
            >
              {deleting ? <Loader2 size={10} className="animate-spin" /> : 'Delete?'}
            </button>
            <button className="kd-btn kd-btn-ghost px-1 py-0.5 text-[10px]" onClick={onCancelDelete}>
              <X size={10} />
            </button>
          </div>
        ) : (
          <button
            className="rounded p-1 text-ink3 opacity-0 transition hover:text-[var(--kd-bad)] group-hover:opacity-100"
            title="Delete document"
            onClick={(e) => {
              e.stopPropagation()
              onRequestDelete(doc.id)
            }}
          >
            <Trash2 size={13} />
          </button>
        )}
      </div>
    </div>
  )
}

function AnalysisWaitingBanner({
  overview,
  loading,
  queueing,
  onCheckAgain,
  onAnalyse,
}: {
  overview: AnalysisOverview
  loading: boolean
  queueing: boolean
  onCheckAgain: () => void
  onAnalyse: () => void
}) {
  if (overview.waiting <= 0) return null
  const { waiting, ready, reason, model } = overview
  const label =
    waiting === 1
      ? 'Analyse'
      : ready === waiting
        ? 'Analyse all'
        : `Analyse ${ready} of ${waiting}`
  const reasonText =
    reason === 'needs_vision'
      ? waiting === 1
        ? 'It is a photo or scanned page, which needs a server that can read pictures.'
        : 'They are photos or scanned pages, which need a server that can read pictures.'
      : reason === 'files_pending'
        ? 'The files are still on another device. They arrive when it is unlocked on the same network.'
        : reason === 'model_missing'
          ? `The AI server is running, but the model ${model ?? ''} is not installed on it.`
          : 'No AI server is reachable. You can still read the reports.'
  return (
    <div className="kd-card mb-4 p-4 text-sm" role="status">
      <p className="font-semibold">
        {waiting === 1
          ? '1 report is waiting to be analysed'
          : `${waiting} reports are waiting to be analysed`}
      </p>
      {ready > 0 ? (
        <p className="mt-1 text-ink2">
          Your AI server is available. This can take several minutes per report.
          {ready < waiting && reason === 'needs_vision' && (
            <>
              {' '}
              {waiting - ready === 1
                ? 'The other one is a photo or scanned page, which needs a server that can read pictures.'
                : 'The others are photos or scanned pages, which need a server that can read pictures.'}
            </>
          )}
          {ready < waiting && reason === 'files_pending' && (
            <>
              {' '}
              {waiting - ready === 1
                ? 'The files of the other one are still on another device.'
                : 'The files of the others are still on another device.'}
            </>
          )}
        </p>
      ) : (
        <p className="mt-1 text-ink2">{reasonText}</p>
      )}
      <div className="mt-3 flex flex-wrap items-center gap-2">
        {ready > 0 && (
          <button
            type="button"
            className="kd-btn kd-btn-primary px-3 py-1 text-xs"
            disabled={queueing}
            onClick={onAnalyse}
          >
            {queueing ? <Loader2 size={12} className="animate-spin" /> : null}
            {label}
          </button>
        )}
        <button
          type="button"
          className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
          disabled={loading}
          onClick={onCheckAgain}
        >
          Check again
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Main view
// ---------------------------------------------------------------------------

export function ReportsStudioView(props: Props) {
  const {
    memberId,
    firstName,
    formerNames,
    selectedDocId,
    onSelectDoc,
    initialScenarioId,
    initialConditionId,
    onUploadRequest,
    docsVersion,
    onCountChanged,
    onMemberUpdated,
    onAskAboutDoc,
  } = props

  const [docs, setDocs] = useState<DocumentRecord[]>([])
  const [listLoading, setListLoading] = useState(true)
  const [detail, setDetail] = useState<DocumentDetailResponse | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [liveStage, setLiveStage] = useState<string | null>(null)
  const [liveProgress, setLiveProgress] = useState<number | null>(null)

  // Sidebar delete confirmation
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)
  const [deleting, setDeleting] = useState(false)

  // One-click re-extraction
  const [reextracting, setReextracting] = useState(false)
  const [analysis, setAnalysis] = useState<AnalysisOverview | null>(null)
  const [analysisLoading, setAnalysisLoading] = useState(false)
  const [analysisQueueing, setAnalysisQueueing] = useState(false)

  // PDF unlock form
  const [unlockPw, setUnlockPw] = useState('')
  const [unlockError, setUnlockError] = useState<string | null>(null)
  const [unlocking, setUnlocking] = useState(false)

  // Source-document viewer
  const [activePage, setActivePage] = useState(1)
  const [layout, setLayout] = useState<'top' | 'side' | 'hide'>('top')
  const [lightbox, setLightbox] = useState(false)

  // FHIR drawer (lazy fetch on first open)
  const [fhirLoaded, setFhirLoaded] = useState(false)
  const [fhirData, setFhirData] = useState<unknown>(null)
  const [fhirError, setFhirError] = useState<string | null>(null)

  // Monotonic request ids — out-of-order responses (member switch, rapid doc
  // changes) must never overwrite newer state.
  const listReqRef = useRef(0)
  const detailReqRef = useRef(0)
  const fhirReqRef = useRef(0)
  const analysisReqRef = useRef(0)
  const hadInProgressRef = useRef(false)

  // Visible alert banner for delete / re-extract failures.
  const [actionError, setActionError] = useState<string | null>(null)
  const [savingFormerName, setSavingFormerName] = useState(false)

  // Sidebar kind filter (server-side ?kind=… filter, so counts stay honest).
  const [kindFilter, setKindFilter] = useState<KindFilter>('all')

  // Clinical episodes (P5): sidebar filter pills, manager modal, per-doc tags.
  const [scenarios, setScenarios] = useState<Scenario[]>([])
  const [scenariosLoaded, setScenariosLoaded] = useState(false)
  const [scenarioFilter, setScenarioFilter] = useState<number | null>(initialScenarioId ?? null)
  const initialScenarioRef = useRef(initialScenarioId ?? null)
  const [scenarioManagerOpen, setScenarioManagerOpen] = useState(false)
  const [scenarioBusyId, setScenarioBusyId] = useState<number | null>(null)
  const scenReqRef = useRef(0)

  // Long-term conditions (Phase B): sidebar filter pills + per-doc link tags.
  const [conditions, setConditions] = useState<Condition[]>([])
  const [conditionsLoaded, setConditionsLoaded] = useState(false)
  const [conditionFilter, setConditionFilter] = useState<number | null>(
    initialConditionId ?? null,
  )
  const initialConditionRef = useRef(initialConditionId ?? null)
  const [conditionBusyId, setConditionBusyId] = useState<number | null>(null)
  const condReqRef = useRef(0)

  // Sidebar grouping (Month | Year | Flat), persisted per browser.
  const [groupBy, setGroupBy] = useState<ReportsGroupBy>(readReportsGroupBy)
  const [openGroupKeys, setOpenGroupKeys] = useState<string[]>([])
  const docGroups = useMemo(
    () => (groupBy === 'flat' ? [] : groupDocuments(docs, groupBy)),
    [docs, groupBy],
  )
  const selectedGroupKey =
    docGroups.find((group) => group.docs.some((d) => d.id === selectedDocId))?.key ?? null

  // Full-text search: debounced server-side BM25, strictly member-scoped.
  const [searchQuery, setSearchQuery] = useState('')
  const [searchHits, setSearchHits] = useState<DocumentSearchHit[]>([])
  const [searchLoading, setSearchLoading] = useState(false)
  const [searchError, setSearchError] = useState<string | null>(null)
  const searchReqRef = useRef(0)
  const activeQuery = searchQuery.trim()

  // Inline "Edit details" form (title / report date / kind / notes).
  const [editing, setEditing] = useState(false)
  const [editTitle, setEditTitle] = useState('')
  const [editReportDate, setEditReportDate] = useState('')
  const [editKind, setEditKind] = useState('')
  const [editNotes, setEditNotes] = useState('')
  const [savingEdit, setSavingEdit] = useState(false)
  const [editError, setEditError] = useState<string | null>(null)

  // Inline quick "Set date" control for documents without a usable report date.
  const [quickDateOpen, setQuickDateOpen] = useState(false)
  const [quickDateValue, setQuickDateValue] = useState('')
  const [quickDateSaving, setQuickDateSaving] = useState(false)
  const [quickDateError, setQuickDateError] = useState<string | null>(null)

  // Member switch: drop stale vault state and invalidate every in-flight load.
  useEffect(() => {
    listReqRef.current += 1
    detailReqRef.current += 1
    fhirReqRef.current += 1
    analysisReqRef.current += 1
    hadInProgressRef.current = false
    setAnalysis(null)
    setAnalysisLoading(false)
    setAnalysisQueueing(false)
    setDocs([])
    setListLoading(true)
    setDetail(null)
    setDetailLoading(false)
    setDetailError(null)
    setLiveStage(null)
    setLiveProgress(null)
    setConfirmDeleteId(null)
    setActivePage(1)
    setLightbox(false)
    setUnlockPw('')
    setUnlockError(null)
    setFhirLoaded(false)
    setFhirData(null)
    setFhirError(null)
    setActionError(null)
    setEditing(false)
    setEditError(null)
    setScenarios([])
    setScenariosLoaded(false)
    setScenarioFilter(initialScenarioRef.current)
    setScenarioManagerOpen(false)
    setScenarioBusyId(null)
    scenReqRef.current += 1
    setConditions([])
    setConditionsLoaded(false)
    setConditionFilter(initialConditionRef.current)
    setConditionBusyId(null)
    condReqRef.current += 1
    searchReqRef.current += 1
    setSearchQuery('')
    setSearchHits([])
    setSearchLoading(false)
    setSearchError(null)
  }, [memberId])

  // Debounced search: only the newest request may write hits, so a slow reply
  // for an old query can never overwrite the current results.
  useEffect(() => {
    if (!activeQuery) {
      searchReqRef.current += 1
      setSearchHits([])
      setSearchLoading(false)
      setSearchError(null)
      return
    }
    const req = ++searchReqRef.current
    setSearchLoading(true)
    const timer = window.setTimeout(() => {
      void (async () => {
        try {
          const res = await searchDocuments(memberId, activeQuery)
          if (req !== searchReqRef.current) return
          setSearchHits(res.hits)
          setSearchError(null)
        } catch (err) {
          if (req !== searchReqRef.current) return
          setSearchHits([])
          setSearchError(err instanceof Error ? err.message : 'Search failed.')
        } finally {
          if (req === searchReqRef.current) setSearchLoading(false)
        }
      })()
    }, 250)
    return () => window.clearTimeout(timer)
  }, [activeQuery, memberId])

  const loadList = useCallback(async () => {
    const req = ++listReqRef.current
    setListLoading(true)
    try {
      const res = await listDocuments(memberId, {
        kind: kindFilter === 'all' ? undefined : kindFilter,
        scenarioId: scenarioFilter ?? undefined,
        conditionId: conditionFilter ?? undefined,
      })
      if (req !== listReqRef.current) return
      setDocs(res)
    } catch {
      /* keep previous list */
    } finally {
      if (req === listReqRef.current) setListLoading(false)
    }
  }, [memberId, kindFilter, scenarioFilter, conditionFilter])

  const loadAnalysis = useCallback(async () => {
    const req = ++analysisReqRef.current
    setAnalysisLoading(true)
    try {
      const res = await getAnalysisOverview(memberId)
      if (req !== analysisReqRef.current) return
      setAnalysis(res)
    } catch {
      if (req !== analysisReqRef.current) return
      setAnalysis(null)
    } finally {
      if (req === analysisReqRef.current) setAnalysisLoading(false)
    }
  }, [memberId])

  const loadScenarios = useCallback(async () => {
    const req = ++scenReqRef.current
    try {
      const rows = await listScenarios(memberId)
      if (req !== scenReqRef.current) return
      setScenarios(rows)
      setScenariosLoaded(true)
    } catch {
      /* episodes are optional chrome — the document list is unaffected */
    }
  }, [memberId])

  useEffect(() => {
    void loadScenarios()
  }, [loadScenarios, docsVersion])

  const loadConditions = useCallback(async () => {
    const req = ++condReqRef.current
    try {
      const rows = await listConditions(memberId)
      if (req !== condReqRef.current) return
      setConditions(rows)
      setConditionsLoaded(true)
    } catch {
      /* conditions are optional chrome — an empty list disables the UI */
    }
  }, [memberId])

  useEffect(() => {
    void loadConditions()
  }, [loadConditions, docsVersion])

  // A deleted condition must never keep filtering the list (the server would 404).
  useEffect(() => {
    if (!conditionsLoaded) return
    if (conditionFilter !== null && !conditions.some((c) => c.id === conditionFilter)) {
      setConditionFilter(null)
    }
  }, [conditions, conditionsLoaded, conditionFilter])

  // A new deep link (/reports?condition_id=…) re-selects without remounting.
  useEffect(() => {
    const next = initialConditionId ?? null
    if (next === initialConditionRef.current) return
    initialConditionRef.current = next
    setConditionFilter(next)
  }, [initialConditionId])

  // A deleted episode must never keep filtering the list (the server would 404).
  // Until the episode list has answered, a deep-linked id is not stale yet.
  useEffect(() => {
    if (!scenariosLoaded) return
    if (scenarioFilter !== null && !scenarios.some((s) => s.id === scenarioFilter)) {
      setScenarioFilter(null)
    }
  }, [scenarios, scenariosLoaded, scenarioFilter])

  // A new deep link (/reports?scenario_id=…) re-selects without remounting.
  useEffect(() => {
    const next = initialScenarioId ?? null
    if (next === initialScenarioRef.current) return
    initialScenarioRef.current = next
    setScenarioFilter(next)
  }, [initialScenarioId])

  // Default open state: the two most recent groups, refreshed whenever the
  // list or the grouping mode changes.
  useEffect(() => {
    setOpenGroupKeys(docGroups.slice(0, 2).map((group) => group.key))
  }, [docGroups])

  // The selected document must never stay hidden inside a collapsed group.
  useEffect(() => {
    if (!selectedGroupKey) return
    setOpenGroupKeys((prev) =>
      prev.includes(selectedGroupKey) ? prev : [...prev, selectedGroupKey],
    )
  }, [selectedGroupKey])

  const loadDetail = useCallback(
    async (docId: string) => {
      const req = ++detailReqRef.current
      // Any FHIR fetch belongs to the outgoing document — cancel it.
      fhirReqRef.current += 1
      setDetailLoading(true)
      setDetailError(null)
      try {
        const res = await getDocument(memberId, docId)
        if (req !== detailReqRef.current) return null
        setDetail(res)
        setActivePage(1)
        setFhirLoaded(false)
        setFhirData(null)
        setFhirError(null)
        return res
      } catch (err) {
        if (req !== detailReqRef.current) return null
        setDetailError(err instanceof Error ? err.message : 'Failed to load document.')
        setDetail(null)
        return null
      } finally {
        if (req === detailReqRef.current) setDetailLoading(false)
      }
    },
    [memberId],
  )

  useEffect(() => {
    void loadList()
  }, [loadList, docsVersion])

  useEffect(() => {
    void loadAnalysis()
  }, [loadAnalysis, docsVersion])

  const hasInProgressDoc = docs.some((d) => IN_PROGRESS[d.status])
  useEffect(() => {
    if (hasInProgressDoc) {
      hadInProgressRef.current = true
      const timer = window.setInterval(() => {
        void loadList()
      }, 5000)
      return () => window.clearInterval(timer)
    }
    if (hadInProgressRef.current) {
      hadInProgressRef.current = false
      void loadAnalysis()
    }
  }, [hasInProgressDoc, loadList, loadAnalysis])

  useEffect(() => {
    if (!selectedDocId) {
      setDetail(null)
      return
    }
    void loadDetail(selectedDocId)
  }, [selectedDocId, loadDetail, docsVersion])

  // A different document closes the inline edit form and the quick date
  // setter — drafts never cross documents.
  useEffect(() => {
    setEditing(false)
    setEditError(null)
    setQuickDateOpen(false)
    setQuickDateValue('')
    setQuickDateError(null)
  }, [selectedDocId, memberId])

  // Live processing: SSE subscription + status-poll fallback while in flight.
  const docStatus = detail?.document.status ?? null
  useEffect(() => {
    if (!selectedDocId || docStatus === null || !IN_PROGRESS[docStatus]) {
      setLiveStage(null)
      setLiveProgress(null)
      return
    }
    const controller = new AbortController()
    let settled = false
    const finish = async () => {
      if (settled) return
      settled = true
      controller.abort()
      await Promise.all([loadDetail(selectedDocId), loadList(), loadAnalysis()])
      onCountChanged()
    }

    void (async () => {
      try {
        await streamGetSSE(
          documentEventsUrl(memberId, selectedDocId),
          (ev) => {
            const data = ev.data as SseIngestEvent
            if (data.stage) setLiveStage(STAGE_LABEL[data.stage] ?? data.stage)
            if (typeof data.progress === 'number') setLiveProgress(data.progress)
            if (['completed', 'failed', 'not_analyzed', 'password_required'].includes(ev.event)) void finish()
          },
          controller.signal,
        )
      } catch {
        /* aborted or transient — polling below covers us */
      }
    })()

    const poll = window.setInterval(async () => {
      if (settled) return
      try {
        const s = await getDocumentStatus(memberId, selectedDocId)
        if (s.job) {
          if (s.job.stage) setLiveStage(STAGE_LABEL[s.job.stage] ?? s.job.stage)
          if (typeof s.job.progress === 'number') setLiveProgress(s.job.progress)
        }
        if (!IN_PROGRESS[String(s.document.status)]) void finish()
      } catch {
        /* transient */
      }
    }, 4000)

    return () => {
      settled = true
      controller.abort()
      window.clearInterval(poll)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedDocId, docStatus])

  // Files of a report added on another device arrive after its records do.
  const filesState = detail?.files.state ?? null
  const filesPending = filesState === 'waiting' || filesState === 'held_back'
  const [filesError, setFilesError] = useState<string | null>(null)
  useEffect(() => {
    setFilesError(null)
    if (!selectedDocId || !filesPending) return
    let stopped = false
    const poll = window.setInterval(async () => {
      try {
        const res = await getDocument(memberId, selectedDocId)
        if (stopped) return
        setDetail((prev) =>
          prev && prev.document.id === res.document.id
            ? { ...prev, files: res.files, pages: res.pages }
            : prev,
        )
      } catch {
        /* transient */
      }
    }, 5000)
    return () => {
      stopped = true
      window.clearInterval(poll)
    }
  }, [memberId, selectedDocId, filesPending])

  const onDownloadFiles = async () => {
    if (!detail) return
    const docId = detail.document.id
    setFilesError(null)
    try {
      const files = await downloadDocumentFiles(memberId, docId)
      setDetail((prev) => (prev && prev.document.id === docId ? { ...prev, files } : prev))
    } catch (err) {
      setFilesError(err instanceof Error ? err.message : 'Could not start the download.')
    }
  }

  // Escape closes the page-zoom lightbox.
  useEffect(() => {
    if (!lightbox) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setLightbox(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [lightbox])

  async function onDeleteConfirmed(doc: DocumentRecord) {
    setDeleting(true)
    setActionError(null)
    try {
      await deleteDocument(memberId, doc.id)
      setConfirmDeleteId(null)
      if (selectedDocId === doc.id) onSelectDoc(null)
      await Promise.all([loadList(), onCountChanged()])
    } catch (err) {
      setActionError(
        `Could not delete “${doc.title ?? 'document'}”: ${err instanceof Error ? err.message : 'delete failed.'}`,
      )
    } finally {
      setDeleting(false)
    }
  }

  async function onUnlock(e: React.FormEvent) {
    e.preventDefault()
    if (!detail || !unlockPw) return
    setUnlocking(true)
    setUnlockError(null)
    const pw = unlockPw
    setUnlockPw('') // RAM-only: never retain the password in component state
    try {
      await unlockDocument(memberId, detail.document.id, pw)
      await Promise.all([loadDetail(detail.document.id), loadList()])
      onCountChanged()
    } catch (err) {
      setUnlockError(
        err instanceof ApiError && err.passwordRequired
          ? 'Invalid PDF password — please try again.'
          : err instanceof Error
            ? err.message
            : 'Unlock failed.',
      )
    } finally {
      setUnlocking(false)
    }
  }

  function onMarkerSaved(updated: BiomarkerRow) {
    setDetail((prev) =>
      prev
        ? {
            ...prev,
            biomarkers: prev.biomarkers.map((b) =>
              b.id === updated.id
                ? // PATCH response omits enrichment — keep the previous-value context.
                  { ...updated, previous_value: updated.previous_value ?? b.previous_value }
                : b,
            ),
          }
        : prev,
    )
    // Refresh the FHIR export while its drawer is showing, so verified edits land.
    const fhirDocId = detail?.document.id
    if (fhirDocId && (fhirLoaded || fhirData !== null)) void fetchFhir(fhirDocId)
    onCountChanged()
  }

  async function fetchFhir(docId: string) {
    const req = ++fhirReqRef.current
    setFhirLoaded(true)
    setFhirError(null)
    try {
      const data = await getFhirBundle(memberId, docId)
      if (req !== fhirReqRef.current) return
      setFhirData(data)
    } catch (err) {
      if (req !== fhirReqRef.current) return
      setFhirError(err instanceof Error ? err.message : 'FHIR export failed.')
      setFhirLoaded(false)
    }
  }

  async function onLoadFhir(open: boolean) {
    if (!open || !detail || fhirLoaded) return
    await fetchFhir(detail.document.id)
  }

  function downloadFhir() {
    const blob = new Blob([JSON.stringify(fhirData, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `${detail?.document.title?.replace(/[^\w.-]+/g, '_') || 'document'}.fhir-r4.json`
    a.click()
    URL.revokeObjectURL(url)
  }

  const doc = detail?.document ?? null
  /** ISO report date (report_date → DICOM study_date); null when undated. */
  const effReportDate = doc ? effectiveReportDate(doc) : null
  const pageCount = doc?.page_count ?? detail?.pages.length ?? 0
  const dicomMode = doc ? isDicomDocument(doc) : false
  const reportMode = doc ? !dicomMode && isReportView(doc, pageCount, detail?.biomarkers.length ?? 0) : false

  /** Attach/detach the open document to an episode; sidebar counts refresh at once. */
  async function toggleDocScenario(scenarioId: number, attached: boolean) {
    if (!doc) return
    setScenarioBusyId(scenarioId)
    setActionError(null)
    try {
      if (attached) await detachDocumentFromScenario(memberId, scenarioId, doc.id)
      else await attachDocumentToScenario(memberId, scenarioId, doc.id)
      const current = doc.scenario_ids ?? []
      const next = attached
        ? current.filter((id) => id !== scenarioId)
        : [...current, scenarioId].sort((a, b) => a - b)
      setDetail((prev) =>
        prev ? { ...prev, document: { ...prev.document, scenario_ids: next } } : prev,
      )
      await Promise.all([loadScenarios(), loadConditions(), loadList()])
    } catch (err) {
      setActionError(
        `Could not update the episode: ${err instanceof Error ? err.message : 'request failed.'}`,
      )
    } finally {
      setScenarioBusyId(null)
    }
  }

  /** Attach/detach the open document to a long-term condition; counts refresh at once. */
  async function toggleDocCondition(conditionId: number, attached: boolean) {
    if (!doc) return
    setConditionBusyId(conditionId)
    setActionError(null)
    try {
      if (attached) await detachDocumentFromCondition(memberId, conditionId, doc.id)
      else await attachDocumentToCondition(memberId, conditionId, doc.id)
      const current = doc.condition_ids ?? []
      const next = attached
        ? current.filter((id) => id !== conditionId)
        : [...current, conditionId].sort((a, b) => a - b)
      setDetail((prev) =>
        prev ? { ...prev, document: { ...prev.document, condition_ids: next } } : prev,
      )
      await Promise.all([loadConditions(), loadList()])
    } catch (err) {
      setActionError(
        `Could not update the condition: ${err instanceof Error ? err.message : 'request failed.'}`,
      )
    } finally {
      setConditionBusyId(null)
    }
  }

  async function onReextract() {
    if (!doc) return
    const firstAnalysis = doc.status === 'not_analyzed'
    setReextracting(true)
    setActionError(null)
    try {
      await reextractDocument(memberId, doc.id)
      // Reload detail & list so the live progress banner + SSE/poll kicks in.
      await Promise.all([loadDetail(doc.id), loadList(), loadAnalysis()])
    } catch (err) {
      setActionError(
        `${firstAnalysis ? 'Analysis' : 'Re-extraction'} could not start: ${err instanceof Error ? err.message : 'request failed.'}`,
      )
    } finally {
      setReextracting(false)
    }
  }

  async function onAnalyseSaved() {
    if (!analysis || analysis.ready === 0 || analysisQueueing) return
    setAnalysisQueueing(true)
    setActionError(null)
    try {
      await analyseSavedReports(memberId)
      const tasks: Promise<unknown>[] = [loadAnalysis(), loadList()]
      if (doc && doc.status === 'not_analyzed') tasks.push(loadDetail(doc.id))
      await Promise.all(tasks)
    } catch (err) {
      setActionError(
        `Analysis could not start: ${err instanceof Error ? err.message : 'request failed.'}`,
      )
      void loadAnalysis()
    } finally {
      setAnalysisQueueing(false)
    }
  }

  function openEdit() {
    if (!doc) return
    setEditTitle(doc.title ?? '')
    // The date input needs YYYY-MM-DD; non-ISO legacy strings start empty.
    const isoDate =
      doc.report_date && ISO_DATE_PREFIX.test(doc.report_date)
        ? doc.report_date.slice(0, 10)
        : doc.study_date && ISO_DATE_PREFIX.test(doc.study_date)
          ? doc.study_date.slice(0, 10)
          : ''
    setEditReportDate(isoDate)
    setEditKind(doc.kind ?? '')
    setEditNotes(doc.notes ?? '')
    setEditError(null)
    setEditing(true)
  }

  async function saveEdit(e: React.FormEvent) {
    e.preventDefault()
    if (!doc) return
    setSavingEdit(true)
    setEditError(null)
    try {
      await patchDocument(memberId, doc.id, {
        title: editTitle,
        report_date: editReportDate.trim() || null,
        kind: editKind.trim() || null,
        notes: editNotes.trim() || null,
      })
      setEditing(false)
      // Refresh both panes: the sidebar item must show the new title/kind.
      await Promise.all([loadDetail(doc.id), loadList()])
      onCountChanged()
    } catch (err) {
      setEditError(err instanceof Error ? err.message : 'Could not save the changes.')
    } finally {
      setSavingEdit(false)
    }
  }

  /** Inline quick date setter for undated documents (detail metadata bar). */
  async function saveQuickDate() {
    if (!doc) return
    const value = quickDateValue.trim()
    if (!value) {
      setQuickDateError('Pick a date first.')
      return
    }
    setQuickDateSaving(true)
    setQuickDateError(null)
    try {
      await patchDocument(memberId, doc.id, { report_date: value })
      setQuickDateOpen(false)
      await Promise.all([loadDetail(doc.id), loadList()])
      onCountChanged()
    } catch (err) {
      setQuickDateError(err instanceof Error ? err.message : 'Could not save the date.')
    } finally {
      setQuickDateSaving(false)
    }
  }

  async function saveExtractedAsFormerName() {
    const alias = doc?.extracted_patient_name?.trim()
    if (!doc || !alias || savingFormerName) return
    setSavingFormerName(true)
    setActionError(null)
    try {
      const nextFormer = Array.from(new Set([...(formerNames ?? []), alias]))
      await patchMember(memberId, { former_names: nextFormer })
      await Promise.all([loadDetail(doc.id), loadList()])
      onMemberUpdated?.()
    } catch (err) {
      setActionError(err instanceof Error ? err.message : 'Could not save the previous name.')
    } finally {
      setSavingFormerName(false)
    }
  }

  return (
    <div className="mx-auto flex max-w-7xl gap-5 px-4 pb-16 sm:px-6">
      {/* ------------------------------------------------------------- sidebar */}
      <aside className="hidden w-72 shrink-0 md:block" aria-label="Saved items">
        <div className="sticky top-28">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
              Saved items
            </h2>
            <span className="text-xs text-ink3">
              {activeQuery ? searchHits.length : docs.length}
            </span>
          </div>
          {!activeQuery && (
            <div
              className="mb-2 flex items-center gap-1"
              role="group"
              aria-label="Group saved items"
            >
              {GROUP_BY_MODES.map((mode) => (
                <button
                  key={mode.key}
                  type="button"
                  aria-pressed={groupBy === mode.key}
                  onClick={() => {
                    setGroupBy(mode.key)
                    localStorage.setItem(GROUP_BY_KEY, mode.key)
                  }}
                  className={`rounded-full px-2 py-0.5 text-[10px] uppercase tracking-[0.14em] transition ${
                    groupBy === mode.key ? 'kd-tab-active' : 'text-ink3 hover:text-ink2'
                  }`}
                >
                  {mode.label}
                </button>
              ))}
            </div>
          )}
          <DocumentSearchBox value={searchQuery} onChange={setSearchQuery} />
          {!activeQuery && <KindFilterPills value={kindFilter} onChange={setKindFilter} />}
          {!activeQuery && (
            <ScenarioBar
              scenarios={scenarios}
              activeId={scenarioFilter}
              onSelect={setScenarioFilter}
              onManage={() => setScenarioManagerOpen(true)}
            />
          )}
          {!activeQuery && (
            <ConditionBar
              conditions={conditions}
              activeId={conditionFilter}
              onSelect={setConditionFilter}
            />
          )}
          <div className="max-h-[calc(100vh-190px)] space-y-2 overflow-y-auto pr-1">
            {activeQuery && (
              <>
                {searchLoading && searchHits.length === 0 && (
                  <p className="flex items-center gap-2 px-1 py-3 text-sm text-ink3">
                    <Loader2 size={14} className="animate-spin" /> Searching…
                  </p>
                )}
                {searchError && (
                  <p role="alert" className="px-1 py-2 text-xs" style={{ color: 'var(--kd-bad)' }}>
                    {searchError}
                  </p>
                )}
                {!searchLoading && !searchError && searchHits.length === 0 && (
                  <p className="px-1 py-3 text-sm text-ink3">No matches for “{activeQuery}”.</p>
                )}
                {searchHits.length > 0 && (
                  <SearchHitList
                    hits={searchHits}
                    selectedDocId={selectedDocId}
                    onSelect={onSelectDoc}
                  />
                )}
              </>
            )}
            {!activeQuery && (
              <>
            {listLoading && docs.length === 0 && (
              <p className="flex items-center gap-2 px-1 py-3 text-sm text-ink3">
                <Loader2 size={14} className="animate-spin" /> Loading vault…
              </p>
            )}
            {!listLoading && docs.length === 0 && (
              <div className="kd-card p-4 text-sm text-ink2">
                Nothing saved yet.
                <div className="mt-3 flex flex-col gap-2">
                  <button className="kd-btn kd-btn-primary w-full py-1.5 text-xs" onClick={() => onUploadRequest('lab_pdf')}>
                    Add Lab PDF
                  </button>
                  <button className="kd-btn kd-btn-outline w-full py-1.5 text-xs" onClick={() => onUploadRequest('scan')}>
                    Add Medical Scan
                  </button>
                  <button className="kd-btn kd-btn-outline w-full py-1.5 text-xs" onClick={() => onUploadRequest('dicom')}>
                    Add DICOM Study
                  </button>
                </div>
              </div>
            )}
            {groupBy === 'flat'
              ? docs.map((d) => (
                  <SidebarDocRow
                    key={d.id}
                    doc={d}
                    selected={d.id === selectedDocId}
                    onSelect={onSelectDoc}
                    confirmDeleteId={confirmDeleteId}
                    deleting={deleting}
                    onRequestDelete={setConfirmDeleteId}
                    onCancelDelete={() => setConfirmDeleteId(null)}
                    onDeleteConfirmed={(doc) => void onDeleteConfirmed(doc)}
                  />
                ))
              : docGroups.map((group) => {
                  const open = openGroupKeys.includes(group.key)
                  return (
                    <div key={group.key} className="space-y-2">
                      <button
                        type="button"
                        aria-expanded={open}
                        onClick={() =>
                          setOpenGroupKeys((prev) =>
                            prev.includes(group.key)
                              ? prev.filter((key) => key !== group.key)
                              : [...prev, group.key],
                          )
                        }
                        className="flex w-full items-center justify-between gap-2 px-1 py-1 text-left text-[11px] uppercase tracking-[0.14em] text-ink3 transition hover:text-ink2"
                      >
                        <span className="flex items-center gap-1.5">
                          <ChevronRight
                            size={12}
                            className={open ? 'rotate-90 transition' : 'transition'}
                          />
                          {group.label}
                        </span>
                        <span className="rounded-full bg-canvas px-1.5 py-0.5 text-[10px] tracking-normal">
                          {group.docs.length}
                        </span>
                      </button>
                      {open &&
                        group.docs.map((d) => (
                          <SidebarDocRow
                            key={d.id}
                            doc={d}
                            selected={d.id === selectedDocId}
                            onSelect={onSelectDoc}
                            confirmDeleteId={confirmDeleteId}
                            deleting={deleting}
                            onRequestDelete={setConfirmDeleteId}
                            onCancelDelete={() => setConfirmDeleteId(null)}
                            onDeleteConfirmed={(doc) => void onDeleteConfirmed(doc)}
                          />
                        ))}
                    </div>
                  )
                })}
              </>
            )}
          </div>
        </div>
      </aside>

      {/* ------------------------------------------------------------ detail */}
      <section className="min-w-0 flex-1" aria-label="Document studio">
        {actionError && (
          <div
            role="alert"
            className="mb-4 flex items-start gap-3 rounded-2xl border p-4"
            style={{ backgroundColor: 'var(--kd-bad-bg)', borderColor: 'var(--kd-bad-border)' }}
          >
            <AlertTriangle size={16} className="mt-0.5 shrink-0" style={{ color: 'var(--kd-bad)' }} />
            <p className="flex-1 text-sm" style={{ color: 'var(--kd-bad)' }}>{actionError}</p>
            <button
              className="rounded p-0.5 hover:opacity-70"
              style={{ color: 'var(--kd-bad)' }}
              aria-label="Dismiss"
              onClick={() => setActionError(null)}
            >
              <X size={14} />
            </button>
          </div>
        )}

        {analysis && (
          <AnalysisWaitingBanner
            overview={analysis}
            loading={analysisLoading}
            queueing={analysisQueueing}
            onCheckAgain={() => void loadAnalysis()}
            onAnalyse={() => void onAnalyseSaved()}
          />
        )}

        {/* Mobile document picker — the sidebar column is hidden below md */}
        <div className="mb-4 md:hidden" aria-label="Saved items">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
              Saved items
            </h2>
            <span className="text-xs text-ink3">
              {activeQuery ? searchHits.length : docs.length}
            </span>
          </div>
          <DocumentSearchBox value={searchQuery} onChange={setSearchQuery} />
          {!activeQuery && <KindFilterPills value={kindFilter} onChange={setKindFilter} />}
          {activeQuery ? (
            searchLoading && searchHits.length === 0 ? (
              <p className="flex items-center gap-2 px-1 py-2 text-sm text-ink3">
                <Loader2 size={14} className="animate-spin" /> Searching…
              </p>
            ) : searchError ? (
              <p role="alert" className="px-1 py-2 text-xs" style={{ color: 'var(--kd-bad)' }}>
                {searchError}
              </p>
            ) : searchHits.length === 0 ? (
              <p className="kd-card px-4 py-3 text-sm text-ink2">No matches for “{activeQuery}”.</p>
            ) : (
              <SearchHitList
                hits={searchHits}
                selectedDocId={selectedDocId}
                onSelect={onSelectDoc}
              />
            )
          ) : listLoading && docs.length === 0 ? (
            <p className="flex items-center gap-2 px-1 py-2 text-sm text-ink3">
              <Loader2 size={14} className="animate-spin" /> Loading vault…
            </p>
          ) : docs.length === 0 ? (
            <p className="kd-card px-4 py-3 text-sm text-ink2">Nothing saved yet — add a report below.</p>
          ) : (
            <ul className="flex snap-x gap-2 overflow-x-auto pb-2">
              {docs.map((d) => {
                const eff = effectiveReportDate(d)
                return (
                <li
                  key={d.id}
                  className={`w-44 shrink-0 snap-start rounded-xl border p-3 transition ${
                    d.id === selectedDocId ? 'border-sage/60 bg-raised' : 'border-line'
                  }`}
                >
                  <button className="flex w-full items-start gap-2 text-left" onClick={() => onSelectDoc(d.id)}>
                    <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-canvas text-ink2">
                      {isDicomDocument(d) ? (
                        <Layers size={13} />
                      ) : isPdfDocument(d) ? (
                        <FileText size={13} />
                      ) : (
                        <ImageIcon size={13} />
                      )}
                    </span>
                    <span className="min-w-0">
                      <span className="block truncate text-xs font-medium">
                        {d.title ?? 'Untitled document'}
                      </span>
                      <span className="mt-0.5 block text-[10px] text-ink3">
                        {eff ? fmtDate(eff) : `Uploaded ${fmtDate(d.created_at)}`}
                      </span>
                    </span>
                  </button>
                  <div className="mt-1.5 flex items-center justify-between gap-1">
                    <DocStatusPill status={d.status} />
                    {confirmDeleteId === d.id ? (
                      <span className="flex items-center gap-1">
                        <button
                          className="kd-btn kd-btn-danger px-2 py-0.5 text-[10px]"
                          disabled={deleting}
                          onClick={() => void onDeleteConfirmed(d)}
                        >
                          {deleting ? <Loader2 size={10} className="animate-spin" /> : 'Delete?'}
                        </button>
                        <button
                          className="kd-btn kd-btn-ghost px-1 py-0.5 text-[10px]"
                          onClick={() => setConfirmDeleteId(null)}
                          aria-label="Cancel delete"
                        >
                          <X size={10} />
                        </button>
                      </span>
                    ) : (
                      <button
                        className="rounded p-1 text-ink3 hover:text-[var(--kd-bad)]"
                        title="Delete document"
                        aria-label={`Delete ${d.title ?? 'document'}`}
                        onClick={() => setConfirmDeleteId(d.id)}
                      >
                        <Trash2 size={13} />
                      </button>
                    )}
                  </div>
                </li>
                )
              })}
            </ul>
          )}
        </div>
        {!doc ? (
          <div className="kd-card flex min-h-96 flex-col items-center justify-center gap-3 p-10 text-center">
            {detailLoading ? (
              <>
                <Loader2 size={22} className="animate-spin text-sage" />
                <p className="text-sm text-ink3">Opening from the local vault…</p>
              </>
            ) : detailError ? (
              <p role="alert" className="kd-badge kd-badge-bad">{detailError}</p>
            ) : (
              <>
                <FileText size={26} className="text-ink3" />
                <p className="max-w-sm text-sm text-ink2">
                  Select a saved report or scan from the timeline — or add a new one below.
                </p>
                <div className="flex flex-wrap justify-center gap-2">
                  <button className="kd-btn kd-btn-primary px-4 py-2 text-xs" onClick={() => onUploadRequest('lab_pdf')}>
                    Add Lab PDF
                  </button>
                  <button className="kd-btn kd-btn-outline px-4 py-2 text-xs" onClick={() => onUploadRequest('scan')}>
                    Add Medical Scan
                  </button>
                  <button className="kd-btn kd-btn-outline px-4 py-2 text-xs" onClick={() => onUploadRequest('dicom')}>
                    Add DICOM Study
                  </button>
                </div>
              </>
            )}
          </div>
        ) : (
          <div className="space-y-4">
            {/* Header actions */}
            <div className="flex flex-wrap items-center gap-2">
              <button className="kd-btn kd-btn-primary px-4 py-2 text-xs" onClick={() => onUploadRequest('lab_pdf')}>
                Add Lab PDF
              </button>
              <button className="kd-btn kd-btn-outline px-4 py-2 text-xs" onClick={() => onUploadRequest('scan')}>
                Add Medical Scan
              </button>
              <button className="kd-btn kd-btn-outline px-4 py-2 text-xs" onClick={() => onUploadRequest('dicom')}>
                Add DICOM Study
              </button>
            </div>

            {/* Metadata bar */}
            <div className="kd-card p-5">
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span className="kd-badge kd-badge-neutral uppercase tracking-wide">
                  {doc.kind ?? doc.modality ?? 'document'}
                </span>
                {doc.modality && doc.kind && (
                  <span className="kd-badge kd-badge-neutral">{doc.modality}</span>
                )}
                {effReportDate ? (
                  <span className="text-ink3">{fmtDate(effReportDate)}</span>
                ) : (
                  <>
                    <span className="kd-badge kd-badge-warn">No report date</span>
                    <span className="text-ink3">Uploaded {fmtDate(doc.created_at)}</span>
                    {quickDateOpen ? (
                      <span className="inline-flex items-center gap-1.5">
                        <input
                          type="date"
                          className="kd-input px-2 py-1 text-xs"
                          aria-label="Report date"
                          value={quickDateValue}
                          onChange={(e) => setQuickDateValue(e.target.value)}
                          disabled={quickDateSaving}
                        />
                        <button
                          type="button"
                          className="kd-btn kd-btn-primary px-2 py-0.5 text-[11px]"
                          disabled={quickDateSaving}
                          onClick={() => void saveQuickDate()}
                        >
                          {quickDateSaving ? <Loader2 size={10} className="animate-spin" /> : 'Save'}
                        </button>
                        <button
                          type="button"
                          className="kd-btn kd-btn-ghost px-2 py-0.5 text-[11px]"
                          disabled={quickDateSaving}
                          onClick={() => {
                            setQuickDateOpen(false)
                            setQuickDateError(null)
                          }}
                        >
                          Cancel
                        </button>
                      </span>
                    ) : (
                      <button
                        type="button"
                        className="kd-btn kd-btn-ghost px-2 py-0.5 text-[11px]"
                        onClick={() => {
                          setQuickDateValue('')
                          setQuickDateError(null)
                          setQuickDateOpen(true)
                        }}
                      >
                        Set date
                      </button>
                    )}
                    {quickDateError && (
                      <span role="alert" className="text-[11px]" style={{ color: 'var(--kd-bad)' }}>
                        {quickDateError}
                      </span>
                    )}
                  </>
                )}
                {doc.llm_tier_used && (
                  <span className="kd-badge kd-badge-ok">via {doc.llm_tier_used}</span>
                )}
                {doc.provider_org && <span className="text-ink3">· {doc.provider_org}</span>}
                <div className="ml-auto flex items-center gap-2">
                  <a
                    className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                    href={originalFileUrl(memberId, doc.id)}
                    download
                    title={
                      dicomMode
                        ? 'Download all original DICOM slices as a .zip archive'
                        : 'Download the file exactly as it was uploaded'
                    }
                  >
                    <Download size={12} /> {dicomMode ? 'Download .zip' : 'Download original'}
                  </a>
                  <button
                    className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                    onClick={() => (editing ? setEditing(false) : openEdit())}
                    aria-expanded={editing}
                  >
                    <Pencil size={12} /> {editing ? 'Close editor' : 'Edit details'}
                  </button>
                  {!dicomMode &&
                    (doc.status === 'completed' ||
                      doc.status === 'failed' ||
                      doc.status === 'not_analyzed') && (
                    <button
                      className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                      disabled={reextracting}
                      onClick={() => void onReextract()}
                      title={
                        doc.status === 'not_analyzed'
                          ? 'Read this report with your AI server'
                          : 'Re-run extraction from the stored pages'
                      }
                    >
                      {reextracting ? (
                        <Loader2 size={12} className="animate-spin" />
                      ) : (
                        <RotateCcw size={12} />
                      )}
                      {doc.status === 'not_analyzed' ? 'Analyse now' : 'Re-extract'}
                    </button>
                  )}
                  <button
                    className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                    onClick={() =>
                      onAskAboutDoc(
                        `Please explain this document in plain English: "${doc.title ?? 'my recent report'}"${
                          doc.report_date ? ` (${fmtDate(doc.report_date)})` : ''
                        }. What should I know and what should I ask my doctor?`,
                      )
                    }
                  >
                    Ask KinDesk about this
                  </button>
                </div>
              </div>
              <h1 className="mt-2 font-serif text-2xl leading-snug tracking-tight">
                {doc.title ?? 'Untitled document'}
              </h1>
              <DocumentScenarioTags
                scenarios={scenarios}
                attachedIds={doc.scenario_ids ?? []}
                busyId={scenarioBusyId}
                onToggle={(id, attached) => void toggleDocScenario(id, attached)}
                onManage={() => setScenarioManagerOpen(true)}
              />
              <DocumentConditionTags
                conditions={conditions}
                attachedIds={doc.condition_ids ?? []}
                busyId={conditionBusyId}
                onToggle={(id, attached) => void toggleDocCondition(id, attached)}
              />
              {doc.notes && !editing && (
                <p className="mt-2 whitespace-pre-wrap text-sm leading-relaxed text-ink2">
                  {doc.notes}
                </p>
              )}
              {editing && (
                <form onSubmit={saveEdit} className="mt-4 space-y-3 border-t border-line pt-4">
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <div>
                      <label htmlFor="kd-edit-title" className="mb-1 block text-xs font-medium text-ink2">
                        Title
                      </label>
                      <input
                        id="kd-edit-title"
                        className="kd-input"
                        value={editTitle}
                        onChange={(e) => setEditTitle(e.target.value)}
                        disabled={savingEdit}
                      />
                    </div>
                    <div>
                      <label htmlFor="kd-edit-date" className="mb-1 block text-xs font-medium text-ink2">
                        Report date
                      </label>
                      <input
                        id="kd-edit-date"
                        type="date"
                        className="kd-input"
                        value={editReportDate}
                        onChange={(e) => setEditReportDate(e.target.value)}
                        disabled={savingEdit}
                      />
                    </div>
                  </div>
                  <div>
                    <label htmlFor="kd-edit-kind" className="mb-1 block text-xs font-medium text-ink2">
                      Document type
                    </label>
                    <input
                      id="kd-edit-kind"
                      className="kd-input"
                      list="kd-kind-suggestions"
                      placeholder="lab_pdf · prescription · scan"
                      value={editKind}
                      onChange={(e) => setEditKind(e.target.value)}
                      disabled={savingEdit}
                    />
                    <datalist id="kd-kind-suggestions">
                      <option value="lab_pdf" />
                      <option value="prescription" />
                      <option value="scan" />
                      <option value="dicom" />
                      <option value="vaccination_card" />
                      <option value="lab" />
                    </datalist>
                  </div>
                  <div>
                    <label htmlFor="kd-edit-notes" className="mb-1 block text-xs font-medium text-ink2">
                      Notes
                    </label>
                    <textarea
                      id="kd-edit-notes"
                      className="kd-input min-h-16"
                      rows={3}
                      value={editNotes}
                      onChange={(e) => setEditNotes(e.target.value)}
                      disabled={savingEdit}
                      placeholder="Household notes — e.g. fasting sample, doctor asked for a repeat"
                    />
                  </div>
                  {editError && (
                    <p role="alert" className="kd-badge kd-badge-bad w-full justify-center whitespace-normal py-2">
                      {editError}
                    </p>
                  )}
                  <div className="flex justify-end gap-2">
                    <button
                      type="button"
                      className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                      disabled={savingEdit}
                      onClick={() => setEditing(false)}
                    >
                      Cancel
                    </button>
                    <button
                      type="submit"
                      className="kd-btn kd-btn-primary px-3 py-1 text-xs"
                      disabled={savingEdit}
                    >
                      {savingEdit ? <Loader2 size={12} className="animate-spin" /> : <Check size={12} />}{' '}
                      Save changes
                    </button>
                  </div>
                </form>
              )}
            </div>

            {/* Patient mismatch banner (non-blocking) */}
            {doc.patient_mismatch === 1 && (
              <div
                className="flex items-start gap-3 rounded-2xl border p-4"
                role="alert"
                style={{ backgroundColor: 'var(--kd-warn-bg)', borderColor: 'var(--kd-warn-border)' }}
              >
                <AlertTriangle size={17} className="mt-0.5 shrink-0" style={{ color: 'var(--kd-warn)' }} />
                <div className="text-sm">
                  <p className="font-semibold" style={{ color: 'var(--kd-warn)' }}>
                    Patient name mismatch — double-check this document
                  </p>
                  <p className="mt-1 leading-relaxed text-ink2">
                    {doc.patient_mismatch_note ??
                      `The name printed on this report (${doc.extracted_patient_name ?? 'unknown'}) does not match ${firstName}'s name.`}{' '}
                    Access is not blocked — shared surnames are common — but please confirm this
                    belongs to the right family member before acting on its results.
                  </p>
                  {doc.extracted_patient_name && doc.extracted_patient_name.trim() && (
                    <div className="mt-2.5 flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        className="kd-btn kd-btn-outline px-3 py-1 text-xs"
                        disabled={savingFormerName}
                        onClick={() => void saveExtractedAsFormerName()}
                      >
                        {savingFormerName ? (
                          <Loader2 size={12} className="animate-spin" />
                        ) : (
                          <Check size={12} />
                        )}{' '}
                        Same person — save “{doc.extracted_patient_name.trim()}” as a previous name
                      </button>
                    </div>
                  )}
                </div>
              </div>
            )}

            {/* Partial-extraction warning (non-blocking, completed docs) */}
            {doc.status === 'completed' && doc.error_message && (
              <div
                className="flex items-start gap-3 rounded-2xl border p-4"
                role="alert"
                style={{ backgroundColor: 'var(--kd-warn-bg)', borderColor: 'var(--kd-warn-border)' }}
              >
                <AlertTriangle size={17} className="mt-0.5 shrink-0" style={{ color: 'var(--kd-warn)' }} />
                <div className="text-sm">
                  <p className="font-semibold" style={{ color: 'var(--kd-warn)' }}>
                    Partial extraction warning
                  </p>
                  <p className="mt-1 leading-relaxed text-ink2">{doc.error_message}</p>
                </div>
              </div>
            )}

            {/* Password-protected PDF inline unlock */}
            {doc.status === 'password_required' && (
              <form onSubmit={onUnlock} className="kd-card border-[var(--kd-warn-border)] p-5">
                <p className="flex items-center gap-2 font-serif text-lg">
                  <KeyRound size={17} style={{ color: 'var(--kd-warn)' }} />
                  This PDF is password-protected
                </p>
                <p className="mt-1 text-sm text-ink2">
                  Enter the password to decrypt it{' '}
                  <strong>strictly in RAM</strong> — the password is never written to the database,
                  logs, or disk.
                </p>
                <div className="mt-3 flex max-w-md gap-2">
                  <div className="relative flex-1">
                    <Lock size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink3" />
                    <input
                      type="password"
                      className="kd-input pl-9"
                      placeholder="PDF password"
                      value={unlockPw}
                      onChange={(e) => setUnlockPw(e.target.value)}
                      autoComplete="off"
                      aria-label="PDF password"
                    />
                  </div>
                  <button type="submit" className="kd-btn kd-btn-primary" disabled={!unlockPw || unlocking}>
                    {unlocking ? <Loader2 size={14} className="animate-spin" /> : <Lock size={14} />}
                    Unlock in RAM
                  </button>
                </div>
                {unlockError && (
                  <p role="alert" className="kd-badge kd-badge-bad mt-3">
                    {unlockError}
                  </p>
                )}
              </form>
            )}

            {/* Live processing banner */}
            {IN_PROGRESS[doc.status] && (
              <div className="kd-card p-5" style={{ borderColor: 'var(--kd-warn-border)' }} aria-live="polite">
                <p className="flex items-center gap-2 text-sm font-medium">
                  <Loader2 size={15} className="animate-spin" style={{ color: 'var(--kd-warn)' }} />
                  {liveStage ?? STAGE_LABEL[doc.status] ?? 'Processing in your local vault…'}
                </p>
                <div className="mt-3 h-1.5 w-full overflow-hidden rounded-full bg-raised">
                  <div
                    className="h-full rounded-full transition-all duration-500"
                    style={{
                      width: `${liveProgress ?? 10}%`,
                      backgroundColor: 'var(--kd-sage)',
                    }}
                  />
                </div>
                <p className="mt-2 text-xs text-ink3">
                  MedGemma 2 extracts everything locally — the panel will refresh automatically
                  when it finishes.
                </p>
              </div>
            )}

            {/* Failed state */}
            {doc.status === 'failed' && (
              <div
                className="rounded-2xl border p-4 text-sm"
                role="alert"
                style={{ backgroundColor: 'var(--kd-bad-bg)', borderColor: 'var(--kd-bad-border)' }}
              >
                <p className="font-semibold" style={{ color: 'var(--kd-bad)' }}>
                  Extraction failed
                </p>
                <p className="mt-1 text-ink2">{doc.error_message ?? 'Unknown error — try uploading again.'}</p>
              </div>
            )}

            {/* Saved but not analysed (no LLM server reachable) */}
            {doc.status === 'not_analyzed' && (
              <div className="kd-card p-4 text-sm" role="status">
                <p className="font-semibold">Saved, not analysed</p>
                <p className="mt-1 text-ink2">
                  You can read this report, but no AI server that can read it was reachable, so its
                  values were not extracted. Start one and choose Analyse now, or add details by
                  hand.
                </p>
              </div>
            )}

            {/* Files still on another household device */}
            {detail && filesPending && (
              <div className="kd-card flex flex-wrap items-center gap-3 p-4 text-sm" role="status">
                <div className="min-w-0 flex-1">
                  <p className="font-semibold">
                    {filesState === 'held_back' ? 'Large scan not downloaded' : 'Waiting for files'}
                  </p>
                  <p className="mt-1 text-ink2">
                    {filesState === 'held_back'
                      ? `This scan${
                          detail.files.missing_bytes
                            ? ` (${Math.round(detail.files.missing_bytes / (1024 * 1024))} MB)`
                            : ''
                        } is on another device. Download it to view it here.`
                      : `${detail.files.total - detail.files.missing} of ${detail.files.total} files are on this device. The rest arrive when a device that has them is unlocked on the same network.`}
                  </p>
                  {filesError && (
                    <p role="alert" className="mt-1" style={{ color: 'var(--kd-bad)' }}>
                      {filesError}
                    </p>
                  )}
                </div>
                {filesState === 'held_back' && (
                  <button
                    className="kd-btn kd-btn-outline px-3 py-1.5 text-xs"
                    onClick={() => void onDownloadFiles()}
                  >
                    <Download size={13} /> Download
                  </button>
                )}
              </div>
            )}

            {/* =================================================== LAB / REPORT MODE */}
            {reportMode && (doc.status === 'completed' || doc.status === 'not_analyzed') && (
              <>
                {/* Plain-English summary */}
                {doc.status === 'completed' && (
                <div
                  className="rounded-2xl border p-5"
                  style={{
                    backgroundColor: 'color-mix(in srgb, var(--kd-sage) 7%, var(--kd-card))',
                    borderColor: 'color-mix(in srgb, var(--kd-sage) 30%, var(--kd-line))',
                  }}
                >
                  <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-sage">
                    Plain-English Summary
                  </p>
                  <p className="mt-2 text-[15px] leading-relaxed">
                    {doc.summary ?? 'Summary pending — finish processing to see the plain-English walkthrough.'}
                  </p>
                </div>
                )}

                {/* Source document pages */}
                {pageCount > 0 && (
                  <div className="kd-card p-5">
                    <div className="flex flex-wrap items-center gap-2">
                      <h2 className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
                        Source document ({pageCount} page{pageCount === 1 ? '' : 's'})
                      </h2>
                      <div className="ml-auto flex flex-wrap items-center gap-1.5">
                        {pageCount <= 8 ? (
                          Array.from({ length: pageCount }, (_, i) => i + 1).map((n) => (
                            <button
                              key={n}
                              className={`rounded-full border px-2.5 py-0.5 text-xs font-medium transition ${
                                n === activePage
                                  ? 'border-sage/60 bg-raised text-ink'
                                  : 'border-line text-ink3 hover:text-ink'
                              }`}
                              onClick={() => {
                                setActivePage(n)
                                setLayout('top')
                              }}
                            >
                              Page {n}
                            </button>
                          ))
                        ) : (
                          <div className="flex items-center gap-1.5">
                            <button
                              className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                              disabled={activePage <= 1}
                              onClick={() => setActivePage((p) => Math.max(1, p - 1))}
                            >
                              Prev
                            </button>
                            <select
                              className="kd-input px-2 py-1 text-xs"
                              value={activePage}
                              aria-label="Source document page"
                              onChange={(e) => {
                                setActivePage(Number(e.target.value))
                                setLayout('top')
                              }}
                            >
                              {Array.from({ length: pageCount }, (_, i) => i + 1).map((n) => (
                                <option key={n} value={n}>
                                  Page {n} of {pageCount}
                                </option>
                              ))}
                            </select>
                            <button
                              className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                              disabled={activePage >= pageCount}
                              onClick={() => setActivePage((p) => Math.min(pageCount, p + 1))}
                            >
                              Next
                            </button>
                          </div>
                        )}
                        <button
                          className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                          onClick={() => setLightbox(true)}
                          title="Zoom page"
                        >
                          <ZoomIn size={13} /> Zoom
                        </button>
                        <div className="flex overflow-hidden rounded-full border border-line">
                          {(
                            [
                              ['top', 'Top'],
                              ['side', 'Side-by-side'],
                              ['hide', 'Hide'],
                            ] as const
                          ).map(([key, label]) => (
                            <button
                              key={key}
                              className={`px-2.5 py-1 text-[11px] font-medium transition ${
                                layout === key ? 'bg-raised text-ink' : 'text-ink3 hover:text-ink'
                              }`}
                              onClick={() => setLayout(key)}
                            >
                              {label}
                            </button>
                          ))}
                        </div>
                      </div>
                    </div>

                    {layout !== 'hide' && (
                      <div
                        className={
                          layout === 'side'
                            ? 'mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2'
                            : 'mt-4'
                        }
                      >
                        {(layout === 'side' && pageCount > 4
                          ? [activePage, activePage + 1].filter((n) => n <= pageCount)
                          : layout === 'side'
                            ? Array.from({ length: pageCount }, (_, i) => i + 1)
                            : [activePage]
                        ).map((n) => (
                          <figure key={n} className="overflow-hidden rounded-xl border border-line bg-backdrop">
                            <img
                              key={detail?.files.missing}
                              src={pageUrl(memberId, doc.id, n)}
                              alt={`Source document page ${n}`}
                              className="mx-auto max-h-[70vh] w-auto max-w-full object-contain"
                              loading="lazy"
                            />
                          </figure>
                        ))}
                      </div>
                    )}
                  </div>
                )}

                {/* Extracted biomarkers table */}
                {doc.status === 'completed' && (
                <>
                <div className="kd-card p-5">
                  <h2 className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
                    Extracted biomarkers · click any value to verify or edit
                  </h2>
                  {detail && detail.biomarkers.length > 0 ? (
                    <div className="mt-3 overflow-x-auto">
                      <table className="w-full min-w-[640px] border-collapse text-sm">
                        <thead>
                          <tr className="border-b border-line text-left text-[11px] uppercase tracking-wide text-ink3">
                            <th className="py-2 pr-3 font-medium">Biomarker</th>
                            <th className="py-2 pr-3 font-medium">Value</th>
                            <th className="py-2 pr-3 font-medium">Reference</th>
                            <th className="py-2 pr-3 font-medium">Previous</th>
                            <th className="py-2 font-medium">Status</th>
                          </tr>
                        </thead>
                        <tbody>
                          {detail.biomarkers.map((b) => {
                            const meta = statusMeta(b.status)
                            return (
                              <tr key={b.id} className="border-b border-line/60 align-top last:border-0">
                                <td className="py-2.5 pr-3">
                                  <span className="block font-medium">{b.display_name ?? b.raw_name ?? 'Unknown'}</span>
                                  <span className="mt-0.5 flex flex-wrap items-center gap-1.5 text-[10px] text-ink3">
                                    {b.loinc_code && (
                                      <span className="font-mono" title="LOINC code">
                                        LOINC {b.loinc_code}
                                      </span>
                                    )}
                                    {b.method && (
                                      <span className="rounded bg-raised px-1" title="Assay method">
                                        {b.method}
                                      </span>
                                    )}
                                    {b.page_num != null && (
                                      <span className="rounded bg-raised px-1 font-mono">p.{b.page_num}</span>
                                    )}
                                  </span>
                                </td>
                                <td className="py-2.5 pr-3">
                                  <ValueCell marker={b} memberId={memberId} onSaved={onMarkerSaved} />
                                </td>
                                <td className="py-2.5 pr-3 font-mono text-xs text-ink2">
                                  {formatRefRange(b)}
                                </td>
                                <td className="py-2.5 pr-3 font-mono text-xs text-ink3">
                                  {b.previous_value ? (
                                    <div>
                                      <span>
                                        {b.previous_value.value_num != null
                                          ? `${b.previous_value.comparator ?? ''}${fmtNum(b.previous_value.value_num)}${b.previous_value.unit ? ` ${b.previous_value.unit}` : ''}`
                                          : (b.previous_value.value_text ?? '—')}
                                      </span>
                                      {b.previous_value.observed_on && (
                                        <span className="block text-[10px] text-ink3/80">
                                          {fmtDate(b.previous_value.observed_on)}
                                        </span>
                                      )}
                                    </div>
                                  ) : (
                                    '—'
                                  )}
                                </td>
                                <td className="py-2.5">
                                  <span className={`kd-badge ${meta.badgeClass}`}>{meta.label}</span>
                                </td>
                              </tr>
                            )
                          })}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <p className="mt-3 text-sm text-ink3">No biomarkers extracted from this document.</p>
                  )}
                </div>

                {/* Raw HL7 FHIR R4 bundle drawer */}
                <details
                  key={doc.id}
                  className="kd-card group p-0"
                  onToggle={(e) => void onLoadFhir((e.currentTarget as HTMLDetailsElement).open)}
                >
                  <summary className="flex cursor-pointer select-none items-center gap-2 p-5 text-sm font-medium">
                    Raw HL7 FHIR R4 Bundle
                    <span className="text-xs font-normal text-ink3">(Portable Clinical Export)</span>
                    <span className="kd-badge kd-badge-neutral ml-auto font-mono text-[10px]">JSON · LOINC</span>
                  </summary>
                  <div className="border-t border-line p-5 pt-4">
                    {fhirError && <p role="alert" className="kd-badge kd-badge-bad mb-3">{fhirError}</p>}
                    {fhirData ? (
                      <>
                        <pre className="max-h-96 overflow-auto rounded-xl bg-backdrop p-4 font-mono text-[11px] leading-relaxed text-ink2">
                          {JSON.stringify(fhirData, null, 2)}
                        </pre>
                        <div className="mt-3 flex gap-2">
                          <button
                            className="kd-btn kd-btn-outline px-3 py-1.5 text-xs"
                            onClick={() => void copyText(JSON.stringify(fhirData, null, 2))}
                          >
                            <Copy size={13} /> Copy JSON
                          </button>
                          <button className="kd-btn kd-btn-outline px-3 py-1.5 text-xs" onClick={downloadFhir}>
                            <Download size={13} /> Download .json
                          </button>
                        </div>
                      </>
                    ) : (
                      !fhirError && (
                        <p className="flex items-center gap-2 text-sm text-ink3">
                          <Loader2 size={14} className="animate-spin" /> Building the FHIR R4 Bundle…
                        </p>
                      )
                    )}
                  </div>
                </details>
                {detail?.structured_notes && detail.structured_notes.length > 0 && (
                  <div className="kd-card p-5">
                    <h2 className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
                      Structured clinical notes
                    </h2>
                    <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
                      {detail.structured_notes.map((note, i) => (
                        <div key={`${note.title}-${i}`} className="rounded-xl border border-line bg-raised/50 p-3.5">
                          <p className="text-sm font-semibold text-sage">{note.title}</p>
                          <p className="mt-1 text-sm leading-relaxed text-ink2">{note.note}</p>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
                </>
                )}
              </>
            )}

            {/* ================================================= DICOM MODE */}
            {dicomMode && doc.status === 'completed' && !filesPending && (
              <DicomViewport key={doc.id} memberId={memberId} docId={doc.id} />
            )}

            {/* ================================================== SCAN MODE */}
            {!reportMode && !dicomMode && (
              <>
                {!filesPending && (
                <div className="kd-card p-5">
                  <h2 className="mb-3 text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
                    {doc.modality ?? 'Medical scan'} viewer
                  </h2>
                  <ScanViewport
                    key={doc.id}
                    memberId={memberId}
                    docId={doc.id}
                    pageKey={`${doc.id}-${doc.updated_at}`}
                  />
                </div>
                )}

                <div
                  className="rounded-2xl border p-5"
                  style={{
                    backgroundColor: 'color-mix(in srgb, var(--kd-sage) 7%, var(--kd-card))',
                    borderColor: 'color-mix(in srgb, var(--kd-sage) 30%, var(--kd-line))',
                  }}
                >
                  <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-sage">
                    Plain-English Visual Walkthrough (MedGemma 2)
                  </p>
                  <p className="mt-2 text-[15px] leading-relaxed">
                    {doc.summary ??
                      (IN_PROGRESS[doc.status]
                        ? 'MedGemma 2 is examining the image locally…'
                        : 'No walkthrough available for this scan.')}
                  </p>
                </div>

                {detail?.structured_notes && detail.structured_notes.length > 0 && (
                  <div className="kd-card p-5">
                    <h2 className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
                      Structured visual notes
                    </h2>
                    <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2">
                      {detail.structured_notes.map((note, i) => (
                        <div key={`${note.title}-${i}`} className="rounded-xl border border-line bg-raised/50 p-3.5">
                          <p className="text-sm font-semibold text-sage">{note.title}</p>
                          <p className="mt-1 text-sm leading-relaxed text-ink2">{note.note}</p>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {doc.reasoning_trace && (
                  <details key={doc.id} className="kd-card p-0">
                    <summary className="cursor-pointer select-none p-5 text-sm font-medium">
                      MedGemma 2 step-by-step reasoning trace (&lt;|think|&gt;)
                    </summary>
                    <pre className="overflow-x-auto whitespace-pre-wrap border-t border-line p-5 font-mono text-[11px] leading-relaxed text-ink3">
                      {doc.reasoning_trace}
                    </pre>
                  </details>
                )}
              </>
            )}
          </div>
        )}
      </section>

      {/* Episode manager (create / edit / delete) */}
      {scenarioManagerOpen && (
        <ScenarioManagerModal
          memberId={memberId}
          scenarios={scenarios}
          conditions={conditions}
          onClose={() => setScenarioManagerOpen(false)}
          onChanged={async () => {
            await Promise.all([loadScenarios(), loadConditions(), loadList()])
            if (selectedDocId) await loadDetail(selectedDocId)
          }}
        />
      )}

      {/* Page zoom lightbox */}
      {lightbox && doc && (
        <div
          className="fixed inset-0 z-50 flex flex-col bg-black/90 p-4"
          role="dialog"
          aria-label="Page zoom"
          onClick={() => setLightbox(false)}
        >
          <div className="flex justify-end">
            <button className="kd-btn kd-btn-ghost px-3 py-1.5 text-xs text-white hover:bg-white/10 hover:text-white">
              <X size={14} /> Close
            </button>
          </div>
          <div className="flex min-h-0 flex-1 items-center justify-center" onClick={(e) => e.stopPropagation()}>
            <img
              src={pageUrl(memberId, doc.id, activePage)}
              alt={`Page ${activePage} enlarged`}
              className="max-h-full max-w-full object-contain"
            />
          </div>
          {pageCount > 1 && (
            <div className="mt-3 flex flex-wrap justify-center gap-2" onClick={(e) => e.stopPropagation()}>
              {Array.from({ length: pageCount }, (_, i) => i + 1).map((n) => (
                <button
                  key={n}
                  className={`rounded-full px-3 py-1 text-xs font-medium ${
                    n === activePage ? 'bg-white text-black' : 'bg-white/15 text-white'
                  }`}
                  onClick={() => setActivePage(n)}
                >
                  {n}
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
