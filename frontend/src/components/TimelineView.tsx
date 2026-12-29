import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import {
  AlertTriangle,
  ChevronRight,
  FileText,
  FolderOpen,
  HeartPulse,
  Loader2,
  Pill,
  Stethoscope,
  Syringe,
  type LucideIcon,
} from 'lucide-react'
import type {
  Condition,
  ConditionSummary,
  ConditionTrackedMarker,
  ConditionTrackedMarkerPoint,
  ProfileTab,
  Scenario,
  TimelineEvent,
  TimelineEventType,
  TimelineParams,
  TimelineResponse,
} from '../types'
import { getConditionSummary, getTimeline, listScenarios, patchDocument } from '../lib/api'
import { fmtDate, fmtNum, statusMeta } from '../lib/format'

interface Props {
  memberId: string
  firstName: string
  /** Deep-link pre-selection (the /timeline?year=… query param). */
  initialYear?: string | null
  /** Deep-link pre-selection (the /timeline?scenario_id=… query param). */
  initialScenarioId?: number | null
  /** Deep-link pre-selection (the /timeline?condition_id=… query param). */
  initialConditionId?: number | null
  onOpenDoc: (docId: string) => void
  onOpenScenario: (scenarioId: number) => void
  onOpenLabTrend: (key: string) => void
  onOpenProfile: (tab: ProfileTab, itemId: number | null) => void
  /** Fired after a timeline-side write (setting a missing report date). */
  onDataChanged?: () => void
}

type TypeFilter = 'all' | TimelineEventType
type GroupBy = 'month' | 'year' | 'flat'

const TYPE_FILTERS: { key: TypeFilter; label: string }[] = [
  { key: 'all', label: 'All' },
  { key: 'document', label: 'Reports & Scans' },
  { key: 'condition', label: 'Conditions' },
  { key: 'medication', label: 'Medications' },
  { key: 'allergy', label: 'Allergies' },
  { key: 'scenario', label: 'Episodes' },
  { key: 'immunization', label: 'Vaccinations' },
]

const GROUP_BY_KEY = 'kindesk.timelineGroupBy'

const GROUP_MODES: { key: GroupBy; label: string }[] = [
  { key: 'month', label: 'By Month' },
  { key: 'year', label: 'By Year' },
  { key: 'flat', label: 'Flat' },
]

const MONTH_NAMES = [
  'January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December',
]

const TYPE_META: Record<
  TimelineEventType,
  { label: string; icon: LucideIcon; node: string }
> = {
  document: {
    label: 'Report',
    icon: FileText,
    node: 'border-sage/60 bg-sage/10 text-sage',
  },
  scenario: {
    label: 'Episode',
    icon: FolderOpen,
    node: 'border-[var(--kd-warn-border)] bg-[var(--kd-warn-bg)] text-[var(--kd-warn)]',
  },
  condition: {
    label: 'Condition',
    icon: Stethoscope,
    node: 'border-line bg-raised text-ink2',
  },
  medication: {
    label: 'Medication',
    icon: Pill,
    node: 'border-sage/40 bg-canvas text-sage',
  },
  allergy: {
    label: 'Allergy',
    icon: AlertTriangle,
    node: 'border-[var(--kd-bad-border)] bg-[var(--kd-bad-bg)] text-[var(--kd-bad)]',
  },
  vital: {
    label: 'Vitals',
    icon: HeartPulse,
    node: 'border-line bg-canvas text-ink2',
  },
  immunization: {
    label: 'Vaccination',
    icon: Syringe,
    node: 'border-sage/40 bg-raised text-sage',
  },
}

const STATUS_TONE: Record<string, string> = {
  active: 'kd-badge-ok',
  completed: 'kd-badge-ok',
  mild: 'kd-badge-ok',
  remission: 'kd-badge-warn',
  monitoring: 'kd-badge-warn',
  suspected: 'kd-badge-warn',
  moderate: 'kd-badge-warn',
  severe: 'kd-badge-bad',
  failed: 'kd-badge-bad',
  not_analyzed: 'kd-badge-neutral',
  // immunization statuses
  scheduled: 'kd-badge-neutral',
  skipped: 'kd-badge-warn',
  contraindicated: 'kd-badge-bad',
}

const PILL_CLS =
  'rounded-full border px-2.5 py-0.5 text-[11px] font-medium transition'
const PILL_ON = 'border-sage/60 bg-raised text-ink'
const PILL_OFF = 'border-line text-ink3 hover:text-ink'

interface TimelineGroup {
  key: string
  label: string
  events: TimelineEvent[]
}

interface TimelineSection {
  year: string
  groups: TimelineGroup[]
}

/** Dated events bucketed by year, then by month when grouping by month. */
function buildSections(events: TimelineEvent[], mode: GroupBy): TimelineSection[] {
  if (mode === 'flat') return []
  const sections: TimelineSection[] = []
  const sectionByYear = new Map<string, TimelineSection>()
  for (const event of events) {
    // Undated events render in their own section below the rail.
    const date = event.event_date
    if (!date) continue
    const year = date.slice(0, 4)
    let section = sectionByYear.get(year)
    if (!section) {
      section = { year, groups: [] }
      sectionByYear.set(year, section)
      sections.push(section)
    }
    const key = mode === 'month' ? date.slice(0, 7) : year
    let group = section.groups.find((candidate) => candidate.key === key)
    if (!group) {
      const monthIndex = Number(date.slice(5, 7)) - 1
      group = {
        key,
        label:
          mode === 'month'
            ? `${MONTH_NAMES[monthIndex] ?? date.slice(5, 7)} ${year}`
            : year,
        events: [],
      }
      section.groups.push(group)
    }
    group.events.push(event)
  }
  return sections
}

function readGroupBy(): GroupBy {
  const stored = localStorage.getItem(GROUP_BY_KEY)
  const known = GROUP_MODES.find((mode) => mode.key === stored)
  return known ? known.key : 'month'
}

function markerLabel(marker: NonNullable<TimelineEvent['meta']['abnormal_markers']>[number]): string {
  const value = marker.value_num != null ? fmtNum(marker.value_num) : (marker.value_text ?? '')
  const unit = marker.unit ? ` ${marker.unit}` : ''
  const arrow = marker.status === 'high' ? ' ↑' : marker.status === 'low' ? ' ↓' : ''
  return `${marker.display_name ?? marker.key ?? 'Marker'} ${value}${unit}${arrow}`.trim()
}

const CONDITION_STATUS_LABEL: Record<string, string> = {
  active: 'In progress',
  remission: 'Remission',
  resolved: 'Resolved',
  suspected: 'Suspected',
}

const CONDITION_COURSE_LABEL: Record<string, string> = {
  chronic: 'Chronic',
  recurrent: 'Recurrent',
  acute: 'Acute',
}

/** "Since 2019" while ongoing, "2019 → 2024" once resolved. */
function conditionSpan(condition: Condition): string {
  const from = condition.diagnosed_on ? condition.diagnosed_on.slice(0, 4) : null
  const to = condition.resolved_on ? condition.resolved_on.slice(0, 4) : null
  if (from && to) return `${from} → ${to}`
  if (from) return `Since ${from}`
  if (to) return `→ ${to}`
  return '—'
}

function countLabel(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`
}

/** One pinned long-term condition in the strip above the rail. */
function ConditionCard({
  condition,
  active,
  onToggle,
}: {
  condition: Condition
  active: boolean
  onToggle: () => void
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onToggle}
      title={active ? 'Exit this lens' : `Show only ${condition.name} history`}
      className={`kd-card block w-full p-3 text-left transition ${
        active ? 'border-sage/60 bg-raised' : 'hover:border-sage/40'
      }`}
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <span className={`kd-badge ${STATUS_TONE[condition.status] ?? 'kd-badge-neutral'}`}>
          {CONDITION_STATUS_LABEL[condition.status] ?? condition.status}
        </span>
        <span className="kd-badge kd-badge-neutral">
          {CONDITION_COURSE_LABEL[condition.course] ?? condition.course}
        </span>
        <span className="text-xs text-ink3">{conditionSpan(condition)}</span>
      </div>
      <p className="mt-1.5 text-sm font-semibold text-ink">{condition.name}</p>
      <p className="mt-1 text-[11px] text-ink3">
        {countLabel(condition.document_count, 'doc', 'docs')} ·{' '}
        {countLabel(condition.medication_count, 'med', 'meds')} ·{' '}
        {countLabel(condition.scenario_count, 'episode', 'episodes')}
      </p>
    </button>
  )
}

/** Compact inline trend of one pinned marker's newest readings. */
function MarkerSparkline({ points }: { points: ConditionTrackedMarkerPoint[] }) {
  const values = points
    .map((point) => point.value_num)
    .filter((value): value is number => value != null)
  if (values.length < 2) return null
  const w = 96
  const h = 28
  const min = Math.min(...values)
  const max = Math.max(...values)
  const span = max - min || 1
  const coords = values.map((value, i) => {
    const x = (i / (values.length - 1)) * (w - 6) + 3
    const y = h - 4 - ((value - min) / span) * (h - 8)
    return `${x.toFixed(1)},${y.toFixed(1)}`
  })
  const last = coords[coords.length - 1].split(',')
  return (
    <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`} aria-hidden="true" className="shrink-0">
      <polyline
        points={coords.join(' ')}
        fill="none"
        stroke="var(--kd-sage)"
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
        opacity="0.85"
      />
      <circle cx={last[0]} cy={last[1]} r="2.6" fill="var(--kd-sage)" />
    </svg>
  )
}

/** Latest reading + trend of one pinned lab key; opens its Lab Trends chart. */
function MarkerPill({
  marker,
  onOpen,
}: {
  marker: ConditionTrackedMarker
  onOpen: (key: string) => void
}) {
  const latest =
    marker.latest_value_num != null ? fmtNum(marker.latest_value_num) : (marker.latest_value_text ?? '')
  const unit = marker.unit ? ` ${marker.unit}` : ''
  const tone = statusMeta(marker.latest_status)
  return (
    <button
      type="button"
      onClick={() => onOpen(marker.key)}
      title={`Open the ${marker.display_name} trend`}
      className="kd-card flex items-center justify-between gap-3 p-3 text-left transition hover:border-sage/60"
    >
      <span className="min-w-0">
        <span className="block truncate text-xs font-medium text-ink2">
          {marker.display_name}
        </span>
        {marker.point_count === 0 ? (
          <span className="mt-0.5 block text-xs text-ink3">no readings yet</span>
        ) : (
          <>
            <span className="mt-0.5 block text-sm font-semibold text-ink">
              {`${latest}${unit}`.trim() || '—'}
            </span>
            <span className="mt-1 flex flex-wrap items-center gap-1.5">
              <span className={`kd-badge ${tone.badgeClass}`}>{tone.label}</span>
              {marker.latest_observed_on && (
                <span className="text-[11px] text-ink3">{fmtDate(marker.latest_observed_on)}</span>
              )}
            </span>
          </>
        )}
      </span>
      {marker.point_count > 0 && <MarkerSparkline points={marker.points} />}
    </button>
  )
}

/** Everything linked to one condition while the Condition Lens is on. */
function ConditionLensBanner({
  condition,
  summary,
  loading,
  error,
  onExit,
  onEdit,
  onOpenScenario,
  onOpenLabTrend,
}: {
  condition: Condition | null
  summary: ConditionSummary | null
  loading: boolean
  error: string | null
  onExit: () => void
  onEdit: () => void
  onOpenScenario: (scenarioId: number) => void
  onOpenLabTrend: (key: string) => void
}) {
  return (
    <section className="kd-card mt-4 p-5" aria-labelledby="timeline-lens-heading">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="text-[11px] uppercase tracking-[0.14em] text-ink3">Condition lens</p>
          <h2 id="timeline-lens-heading" className="font-serif text-xl text-ink">
            {condition?.name ?? 'Condition'}
          </h2>
          {condition && (
            <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
              <span className={`kd-badge ${STATUS_TONE[condition.status] ?? 'kd-badge-neutral'}`}>
                {CONDITION_STATUS_LABEL[condition.status] ?? condition.status}
              </span>
              <span className="kd-badge kd-badge-neutral">
                {CONDITION_COURSE_LABEL[condition.course] ?? condition.course}
              </span>
              <span className="text-xs text-ink3">
                {condition.diagnosed_on ? fmtDate(condition.diagnosed_on) : '—'} →{' '}
                {condition.resolved_on ? fmtDate(condition.resolved_on) : 'ongoing'}
              </span>
              {condition.icd10 && (
                <span className="kd-badge kd-badge-neutral">ICD-10 {condition.icd10}</span>
              )}
            </div>
          )}
          {condition?.notes && (
            <p className="mt-2 max-w-2xl text-sm text-ink2">{condition.notes}</p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className="kd-btn kd-btn-outline px-3 py-1 text-xs"
            onClick={onExit}
          >
            Exit lens (Show all history)
          </button>
          <button
            type="button"
            className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
            onClick={onEdit}
          >
            Edit in Profile
          </button>
        </div>
      </div>

      {error && (
        <p
          role="alert"
          className="kd-badge kd-badge-bad mt-3 w-full justify-center whitespace-normal py-2"
        >
          {error}
        </p>
      )}

      {loading ? (
        <p className="mt-3 flex items-center gap-2 text-sm text-ink3">
          <Loader2 size={14} className="animate-spin" /> Loading linked records…
        </p>
      ) : summary ? (
        <div className="mt-4 space-y-4">
          {summary.medications.length > 0 && (
            <div>
              <h3 className="text-[11px] uppercase tracking-[0.14em] text-ink3">Medications</h3>
              <div className="mt-2 flex flex-wrap gap-1.5">
                {summary.medications.map((medication) => (
                  <span key={medication.id} className="inline-flex items-center gap-1">
                    <span className="kd-badge kd-badge-neutral">
                      {medication.name}
                      {medication.dose ? ` · ${medication.dose}` : ''}
                    </span>
                    <span
                      className={`kd-badge ${medication.active ? 'kd-badge-ok' : 'kd-badge-neutral'}`}
                    >
                      {medication.active ? 'Active' : 'Stopped'}
                    </span>
                  </span>
                ))}
              </div>
            </div>
          )}

          {summary.scenarios.length > 0 && (
            <div>
              <h3 className="text-[11px] uppercase tracking-[0.14em] text-ink3">Episodes</h3>
              <div className="mt-2 flex flex-wrap gap-1.5">
                {summary.scenarios.map((scenario) => (
                  <button
                    key={scenario.id}
                    type="button"
                    onClick={() => onOpenScenario(scenario.id)}
                    title="Open this episode's reports"
                    className="kd-badge kd-badge-neutral cursor-pointer transition hover:border-sage/60"
                  >
                    {scenario.title} · {countLabel(scenario.document_count, 'doc', 'docs')}
                  </button>
                ))}
              </div>
            </div>
          )}

          <div>
            <h3 className="text-[11px] uppercase tracking-[0.14em] text-ink3">
              Pinned Lab Markers
            </h3>
            {summary.tracked_markers.length === 0 ? (
              <p className="mt-2 text-xs text-ink3">
                No lab markers pinned to this condition yet.
              </p>
            ) : (
              <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
                {summary.tracked_markers.map((marker) => (
                  <MarkerPill key={marker.key} marker={marker} onOpen={onOpenLabTrend} />
                ))}
              </div>
            )}
          </div>
        </div>
      ) : null}
    </section>
  )
}

interface CardActions {
  onOpenDoc: (docId: string) => void
  onOpenScenario: (scenarioId: number) => void
  onOpenLabTrend: (key: string) => void
  onOpenProfile: (tab: ProfileTab, itemId: number | null) => void
}

function EventCard({
  event,
  actions,
  footer,
}: {
  event: TimelineEvent
  actions: CardActions
  /** Extra controls rendered inside the card (undated "Set date"). */
  footer?: ReactNode
}) {
  const meta = TYPE_META[event.event_type]
  const Icon = meta.icon
  const markers = event.meta.abnormal_markers ?? []
  const docId = event.link.doc_id
  const scenarioId = event.link.scenario_id
  const tab = event.link.tab
  const sourceDocId = event.source_doc_id

  return (
    <li className="relative">
      <span
        aria-hidden="true"
        className={`absolute -left-[29px] top-3.5 flex h-4 w-4 items-center justify-center rounded-full border ${meta.node}`}
      >
        <Icon size={9} />
      </span>
      <article className="kd-card p-4">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-medium text-ink2">
            {event.undated ? 'No date yet' : fmtDate(event.event_date)}
          </span>
          {event.end_date && (
            <span className="text-xs text-ink3">→ {fmtDate(event.end_date)}</span>
          )}
          <span className="kd-badge kd-badge-neutral">{meta.label}</span>
          {event.status && (
            <span className={`kd-badge ${STATUS_TONE[event.status] ?? 'kd-badge-neutral'}`}>
              {event.status}
            </span>
          )}
          {!event.verified && <span className="kd-badge kd-badge-warn">Needs review</span>}
        </div>

        <h4 className="mt-1.5 text-sm font-semibold text-ink">{event.title}</h4>
        {event.subtitle && <p className="mt-0.5 text-xs text-ink3">{event.subtitle}</p>}
        {event.summary && (
          <p className="mt-2 line-clamp-2 text-sm text-ink2">{event.summary}</p>
        )}

        {markers.length > 0 && (
          <div className="mt-2.5 flex flex-wrap gap-1.5">
            {markers.map((marker, index) => {
              const key = marker.key
              return key ? (
                <button
                  key={`${key}-${index}`}
                  type="button"
                  onClick={() => actions.onOpenLabTrend(key)}
                  className="kd-badge kd-badge-warn cursor-pointer transition hover:border-sage/60"
                  title="Open this marker's trend"
                >
                  {markerLabel(marker)}
                </button>
              ) : (
                <span key={`marker-${index}`} className="kd-badge kd-badge-warn">
                  {markerLabel(marker)}
                </span>
              )
            })}
          </div>
        )}

        <div className="mt-3 flex flex-wrap items-center gap-2">
          {event.event_type === 'document' && docId && (
            <button
              type="button"
              className="kd-btn kd-btn-outline px-3 py-1 text-xs"
              onClick={() => actions.onOpenDoc(docId)}
            >
              Open report →
            </button>
          )}
          {event.event_type === 'scenario' && scenarioId != null && (
            <button
              type="button"
              className="kd-btn kd-btn-outline px-3 py-1 text-xs"
              onClick={() => actions.onOpenScenario(scenarioId)}
            >
              View episode reports →
            </button>
          )}
          {event.event_type !== 'document' && event.event_type !== 'scenario' && tab && (
            <button
              type="button"
              className="kd-btn kd-btn-outline px-3 py-1 text-xs"
              onClick={() => actions.onOpenProfile(tab, event.link.item_id)}
            >
              View in Profile →
            </button>
          )}
          {sourceDocId && (
            <button
              type="button"
              className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
              onClick={() => actions.onOpenDoc(sourceDocId)}
            >
              Source report
            </button>
          )}
        </div>
        {footer}
      </article>
    </li>
  )
}

export function TimelineView({
  memberId,
  firstName,
  initialYear,
  initialScenarioId,
  initialConditionId,
  onOpenDoc,
  onOpenScenario,
  onOpenLabTrend,
  onOpenProfile,
  onDataChanged,
}: Props) {
  const [data, setData] = useState<TimelineResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [reloadToken, setReloadToken] = useState(0)

  const [typeFilter, setTypeFilter] = useState<TypeFilter>('all')
  const [includeVitals, setIncludeVitals] = useState(false)
  const [yearFilter, setYearFilter] = useState<string | null>(initialYear ?? null)
  const [scenarioId, setScenarioId] = useState<number | null>(initialScenarioId ?? null)
  const [scenarios, setScenarios] = useState<Scenario[]>([])
  const [conditionId, setConditionId] = useState<number | null>(initialConditionId ?? null)
  // Kept separately from `data` so a failed lens fetch never empties the strip.
  const [conditions, setConditions] = useState<Condition[]>([])
  const [summary, setSummary] = useState<ConditionSummary | null>(null)
  const [summaryLoading, setSummaryLoading] = useState(false)
  const [summaryError, setSummaryError] = useState<string | null>(null)

  const [groupBy, setGroupBy] = useState<GroupBy>(readGroupBy)
  const [openGroups, setOpenGroups] = useState<string[]>([])

  // Inline "Set date" editor for undated documents.
  const [editingDocId, setEditingDocId] = useState<string | null>(null)
  const [dateDrafts, setDateDrafts] = useState<Record<string, string>>({})
  const [savingDocId, setSavingDocId] = useState<string | null>(null)
  const [saveError, setSaveError] = useState<string | null>(null)

  // Monotonic request id — an out-of-order reply must never overwrite newer state.
  const reqRef = useRef(0)
  const initialYearRef = useRef(initialYear ?? null)
  const initialScenarioRef = useRef(initialScenarioId ?? null)
  const initialConditionRef = useRef(initialConditionId ?? null)
  const summaryReqRef = useRef(0)

  // New deep links (/timeline?year=…&scenario_id=…) re-select without remounting.
  useEffect(() => {
    const next = initialYear ?? null
    if (next === initialYearRef.current) return
    initialYearRef.current = next
    setYearFilter(next)
  }, [initialYear])

  useEffect(() => {
    const next = initialScenarioId ?? null
    if (next === initialScenarioRef.current) return
    initialScenarioRef.current = next
    setScenarioId(next)
  }, [initialScenarioId])

  useEffect(() => {
    const next = initialConditionId ?? null
    if (next === initialConditionRef.current) return
    initialConditionRef.current = next
    setConditionId(next)
  }, [initialConditionId])

  // The lens summary is chrome around the rail: its failure must never blank it.
  useEffect(() => {
    if (conditionId == null) {
      setSummary(null)
      setSummaryError(null)
      setSummaryLoading(false)
      return
    }
    const req = ++summaryReqRef.current
    setSummary(null)
    setSummaryLoading(true)
    setSummaryError(null)
    getConditionSummary(memberId, conditionId)
      .then((res) => {
        if (req === summaryReqRef.current) setSummary(res)
      })
      .catch((err) => {
        if (req !== summaryReqRef.current) return
        setSummaryError(
          err instanceof Error ? err.message : 'Could not load this condition’s linked records.',
        )
      })
      .finally(() => {
        if (req === summaryReqRef.current) setSummaryLoading(false)
      })
  }, [memberId, conditionId])

  useEffect(() => {
    let cancelled = false
    listScenarios(memberId)
      .then((rows) => {
        if (!cancelled) setScenarios(rows)
      })
      .catch(() => {
        /* episodes are optional chrome — the timeline itself still loads */
      })
    return () => {
      cancelled = true
    }
  }, [memberId])

  const load = useCallback(async () => {
    const req = ++reqRef.current
    setLoading(true)
    setError(null)
    const params: TimelineParams = {}
    if (typeFilter === 'all') {
      if (includeVitals) params.includeVitals = true
    } else {
      params.types =
        includeVitals && typeFilter !== 'vital' ? `${typeFilter},vital` : typeFilter
    }
    if (yearFilter) params.year = yearFilter
    if (scenarioId != null) params.scenarioId = scenarioId
    if (conditionId != null) params.conditionId = conditionId
    try {
      const res = await getTimeline(memberId, params)
      if (req !== reqRef.current) return
      setData(res)
      setConditions(res.ongoing_conditions)
    } catch (err) {
      if (req !== reqRef.current) return
      setData(null)
      setError(err instanceof Error ? err.message : 'Could not load the timeline.')
    } finally {
      if (req === reqRef.current) setLoading(false)
    }
  }, [memberId, typeFilter, includeVitals, yearFilter, scenarioId, conditionId, reloadToken])

  useEffect(() => {
    void load()
  }, [load])

  const sections = useMemo(() => buildSections(data?.events ?? [], groupBy), [data, groupBy])
  const datedEvents = useMemo(
    () => (data?.events ?? []).filter((event) => !event.undated),
    [data],
  )
  const undatedEvents = useMemo(
    () => (data?.events ?? []).filter((event) => event.undated),
    [data],
  )
  const allGroupKeys = useMemo(
    () => sections.flatMap((section) => section.groups.map((group) => group.key)),
    [sections],
  )
  const filterActive =
    yearFilter !== null || typeFilter !== 'all' || scenarioId !== null || conditionId !== null
  const lensCondition =
    summary?.condition ?? conditions.find((condition) => condition.id === conditionId) ?? null

  // A filtered or short timeline opens every group; a long unfiltered one keeps
  // older months (years) folded away.
  useEffect(() => {
    const total = data?.total ?? 0
    if (filterActive || total <= 25) setOpenGroups(allGroupKeys)
    else setOpenGroups(allGroupKeys.slice(0, groupBy === 'year' ? 2 : 3))
  }, [allGroupKeys, filterActive, groupBy, data?.total])

  const actions: CardActions = { onOpenDoc, onOpenScenario, onOpenLabTrend, onOpenProfile }
  const allOpen = allGroupKeys.length > 0 && openGroups.length === allGroupKeys.length

  async function saveDate(docId: string) {
    const reportDate = dateDrafts[docId]
    if (!reportDate) return
    setSavingDocId(docId)
    setSaveError(null)
    try {
      await patchDocument(memberId, docId, { report_date: reportDate })
      setEditingDocId(null)
      setReloadToken((v) => v + 1)
      onDataChanged?.()
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : 'Could not save that date.')
    } finally {
      setSavingDocId(null)
    }
  }

  return (
    <div className="mx-auto max-w-5xl px-4 pb-16 sm:px-6">
      {/* ------------------------------------------------- header & controls */}
      <section className="kd-card mt-4 p-5" aria-labelledby="timeline-heading">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h1 id="timeline-heading" className="font-serif text-2xl text-ink">
            {firstName}&rsquo;s Health Timeline
          </h1>
          <p className="text-sm text-ink3">
            {data
              ? `${data.total} event${data.total === 1 ? '' : 's'}${
                  data.undated_count > 0 ? ` · ${data.undated_count} undated` : ''
                }`
              : '—'}
          </p>
        </div>

        <div className="mt-4 flex flex-wrap items-center gap-1.5" role="group" aria-label="Event types">
          {TYPE_FILTERS.map((filter) => (
            <button
              key={filter.key}
              type="button"
              aria-pressed={typeFilter === filter.key}
              onClick={() => setTypeFilter(filter.key)}
              className={`${PILL_CLS} ${typeFilter === filter.key ? PILL_ON : PILL_OFF}`}
            >
              {filter.label}
            </button>
          ))}
          <button
            type="button"
            aria-pressed={includeVitals}
            onClick={() => setIncludeVitals((v) => !v)}
            className={`${PILL_CLS} ${includeVitals ? PILL_ON : PILL_OFF}`}
          >
            + Vitals
          </button>
        </div>

        <div className="mt-3 flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-1" role="group" aria-label="Group timeline">
            {GROUP_MODES.map((mode) => (
              <button
                key={mode.key}
                type="button"
                aria-pressed={groupBy === mode.key}
                onClick={() => {
                  setGroupBy(mode.key)
                  localStorage.setItem(GROUP_BY_KEY, mode.key)
                }}
                className={`rounded-full px-2.5 py-0.5 text-[11px] uppercase tracking-[0.14em] transition ${
                  groupBy === mode.key ? 'kd-tab-active' : 'text-ink3 hover:text-ink2'
                }`}
              >
                {mode.label}
              </button>
            ))}
          </div>
          {groupBy !== 'flat' && allGroupKeys.length > 0 && (
            <button
              type="button"
              className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
              onClick={() => setOpenGroups(allOpen ? [] : allGroupKeys)}
            >
              {allOpen ? 'Collapse all' : 'Expand all'}
            </button>
          )}
        </div>

        {scenarios.length > 0 && (
          <div className="mt-3 flex flex-wrap items-center gap-1.5" role="group" aria-label="Episodes">
            <button
              type="button"
              aria-pressed={scenarioId === null}
              onClick={() => setScenarioId(null)}
              className={`${PILL_CLS} ${scenarioId === null ? PILL_ON : PILL_OFF}`}
            >
              All episodes
            </button>
            {scenarios.map((scenario) => (
              <button
                key={scenario.id}
                type="button"
                aria-pressed={scenarioId === scenario.id}
                onClick={() => setScenarioId(scenario.id)}
                className={`${PILL_CLS} ${scenarioId === scenario.id ? PILL_ON : PILL_OFF}`}
              >
                {scenario.title}
              </button>
            ))}
          </div>
        )}

        {data && (
          <div className="mt-3 flex flex-wrap items-center gap-1.5" role="group" aria-label="Jump to year">
            <button
              type="button"
              aria-pressed={yearFilter === null}
              onClick={() => setYearFilter(null)}
              className={`${PILL_CLS} ${yearFilter === null ? PILL_ON : PILL_OFF}`}
            >
              All years
            </button>
            {data.available_years.map((year) => (
              <button
                key={year}
                type="button"
                aria-pressed={yearFilter === String(year)}
                onClick={() => setYearFilter(String(year))}
                className={`${PILL_CLS} ${
                  yearFilter === String(year) ? PILL_ON : PILL_OFF
                }`}
              >
                {year}
              </button>
            ))}
            {data.undated_count > 0 && (
              <button
                type="button"
                aria-pressed={yearFilter === 'undated'}
                onClick={() => setYearFilter('undated')}
                className={`${PILL_CLS} ${yearFilter === 'undated' ? PILL_ON : PILL_OFF}`}
              >
                Undated ({data.undated_count})
              </button>
            )}
          </div>
        )}
      </section>

      {error && (
        <p role="alert" className="kd-badge kd-badge-bad mt-4 w-full justify-center whitespace-normal py-2">
          {error}
        </p>
      )}

      {/* ------------------------------------------- pinned conditions strip */}
      {conditions.length > 0 && (
        <section className="kd-card mt-4 p-4" aria-labelledby="timeline-conditions">
          <div className="flex flex-wrap items-center gap-3">
            <h2
              id="timeline-conditions"
              className="text-[11px] uppercase tracking-[0.14em] text-ink3"
            >
              Long-Term Conditions · {conditions.length}
            </h2>
            <span className="h-px flex-1 bg-line" />
            <p className="text-xs text-ink3">
              {conditionId != null
                ? 'Click the condition again to see all history'
                : 'Click a condition to see only its history'}
            </p>
          </div>
          <div
            className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3"
            role="group"
            aria-label="Long-term conditions"
          >
            {conditions.map((condition) => (
              <ConditionCard
                key={condition.id}
                condition={condition}
                active={conditionId === condition.id}
                onToggle={() =>
                  setConditionId(conditionId === condition.id ? null : condition.id)
                }
              />
            ))}
          </div>
        </section>
      )}

      {conditionId != null && (
        <ConditionLensBanner
          condition={lensCondition}
          summary={summary}
          loading={summaryLoading}
          error={summaryError}
          onExit={() => setConditionId(null)}
          onEdit={() => onOpenProfile('conditions', conditionId)}
          onOpenScenario={onOpenScenario}
          onOpenLabTrend={onOpenLabTrend}
        />
      )}

      {loading ? (
        <p className="flex items-center justify-center gap-2 py-16 text-sm text-ink3">
          <Loader2 size={16} className="animate-spin" /> Loading the timeline…
        </p>
      ) : !data || data.events.length === 0 ? (
        <p className="kd-card mt-4 p-8 text-center text-sm text-ink2">
          {conditionId != null
            ? 'No history linked to this condition yet.'
            : 'Nothing on the timeline yet — add a report or a clinical profile entry.'}
        </p>
      ) : (
        <div className="mt-5 space-y-6">
          {groupBy === 'flat' ? (
            datedEvents.length > 0 && (
              <ol className="relative ml-2 space-y-3 border-l-2 border-line pl-5">
                {datedEvents.map((event) => (
                  <EventCard key={event.id} event={event} actions={actions} />
                ))}
              </ol>
            )
          ) : (
            sections.map((section) => (
              <section key={section.year} className="space-y-3">
                {groupBy === 'month' && (
                  <div className="flex items-center gap-3">
                    <h2 className="font-serif text-lg text-ink">{section.year}</h2>
                    <span className="h-px flex-1 bg-line" />
                  </div>
                )}
                {section.groups.map((group) => {
                  const open = openGroups.includes(group.key)
                  const count = group.events.length
                  return (
                    <div key={group.key}>
                      <button
                        type="button"
                        aria-expanded={open}
                        onClick={() =>
                          setOpenGroups((prev) =>
                            prev.includes(group.key)
                              ? prev.filter((key) => key !== group.key)
                              : [...prev, group.key],
                          )
                        }
                        className="flex w-full items-center gap-1.5 px-1 py-1 text-left text-[11px] uppercase tracking-[0.14em] text-ink3 transition hover:text-ink2"
                      >
                        <ChevronRight
                          size={12}
                          className={open ? 'rotate-90 transition' : 'transition'}
                        />
                        {group.label} · {count} item{count === 1 ? '' : 's'}
                      </button>
                      {open && (
                        <ol className="relative ml-2 mt-2 space-y-3 border-l-2 border-line pl-5">
                          {group.events.map((event) => (
                            <EventCard key={event.id} event={event} actions={actions} />
                          ))}
                        </ol>
                      )}
                    </div>
                  )
                })}
              </section>
            ))
          )}

          {/* ------------------------------------------------- undated items */}
          {undatedEvents.length > 0 && (
            <section aria-labelledby="timeline-undated" className="space-y-3">
              <div className="flex items-center gap-3">
                <h2
                  id="timeline-undated"
                  className="text-[11px] uppercase tracking-[0.14em] text-ink3"
                >
                  Undated · {undatedEvents.length} item{undatedEvents.length === 1 ? '' : 's'}
                </h2>
                <span className="h-px flex-1 bg-line" />
              </div>
              <p className="px-1 text-xs text-ink3">
                These items don&rsquo;t have a date yet — set one to place them on the timeline.
              </p>
              {saveError && (
                <p role="alert" className="px-1 text-xs" style={{ color: 'var(--kd-bad)' }}>
                  {saveError}
                </p>
              )}
              <ol className="relative ml-2 space-y-3 border-l-2 border-line pl-5">
                {undatedEvents.map((event) => {
                  const docId = event.event_type === 'document' ? event.link.doc_id : null
                  const draft = docId ? (dateDrafts[docId] ?? '') : ''
                  return (
                    <EventCard
                      key={event.id}
                      event={event}
                      actions={actions}
                      footer={
                        docId ? (
                          <div className="mt-2">
                            {editingDocId === docId ? (
                              <div className="flex flex-wrap items-center gap-2">
                                <input
                                  type="date"
                                  className="kd-input w-40 py-1 text-xs"
                                  value={draft}
                                  aria-label={`Report date for ${event.title}`}
                                  onChange={(e) =>
                                    setDateDrafts((prev) => ({
                                      ...prev,
                                      [docId]: e.target.value,
                                    }))
                                  }
                                />
                                <button
                                  type="button"
                                  className="kd-btn kd-btn-primary px-3 py-1 text-xs"
                                  disabled={!draft || savingDocId === docId}
                                  onClick={() => void saveDate(docId)}
                                >
                                  {savingDocId === docId ? (
                                    <Loader2 size={12} className="animate-spin" />
                                  ) : (
                                    'Save'
                                  )}
                                </button>
                                <button
                                  type="button"
                                  className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                                  onClick={() => setEditingDocId(null)}
                                >
                                  Cancel
                                </button>
                              </div>
                            ) : (
                              <button
                                type="button"
                                className="kd-btn kd-btn-outline px-3 py-1 text-xs"
                                onClick={() => setEditingDocId(docId)}
                              >
                                Set date
                              </button>
                            )}
                          </div>
                        ) : null
                      }
                    />
                  )
                })}
              </ol>
            </section>
          )}
        </div>
      )}
    </div>
  )
}
