import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import {
  AlertTriangle,
  Check,
  ChevronRight,
  Loader2,
  Pencil,
  Plus,
  Syringe,
  Trash2,
  X,
} from 'lucide-react'
import type {
  Allergy,
  AllergySeverity,
  Condition,
  ConditionCourse,
  ConditionStatus,
  Immunization,
  ImmunizationStatus,
  Medication,
  ProfileTab,
  VaccinationStatusResponse,
  VaccineAntigenState,
  VaccineAntigenStatus,
  VaccineMilestoneState,
  VaccineScheduleId,
  Vital,
  VitalKind,
} from '../types'
import {
  ApiError,
  createAllergy,
  createCondition,
  createImmunization,
  createMedication,
  createVital,
  deleteAllergy,
  deleteCondition,
  deleteImmunization,
  deleteMedication,
  deleteVital,
  getVaccinationStatus,
  listAllergies,
  listBiomarkerParameters,
  listConditions,
  listImmunizations,
  listMedications,
  listVitals,
  patchAllergy,
  patchCondition,
  patchImmunization,
  patchMedication,
} from '../lib/api'
import { fmtDate, fmtNum } from '../lib/format'

interface Props {
  memberId: string
  firstName: string
  /** Deep-link pre-selection (the /profile?tab=… query param). */
  initialTab?: ProfileTab | null
  /** Deep-linked row (the /profile?tab=…&id=… query param). */
  highlightItemId?: number | null
  /** Open the Condition Lens timeline for one condition (Phase B). */
  onOpenConditionTimeline?: (conditionId: number) => void
  /** Open the source report of a row that was extracted from a document. */
  onOpenDoc?: (docId: string) => void
}

type Tab = ProfileTab

const TABS: { key: Tab; label: string }[] = [
  { key: 'medications', label: 'Medications' },
  { key: 'allergies', label: 'Allergies' },
  { key: 'conditions', label: 'Conditions' },
  { key: 'vitals', label: 'Vitals' },
  { key: 'vaccinations', label: 'Vaccinations' },
]

const VITAL_KINDS: { kind: VitalKind; label: string; unit: string }[] = [
  { kind: 'bp_systolic', label: 'BP systolic', unit: 'mmHg' },
  { kind: 'bp_diastolic', label: 'BP diastolic', unit: 'mmHg' },
  { kind: 'pulse', label: 'Pulse', unit: 'bpm' },
  { kind: 'weight_kg', label: 'Weight', unit: 'kg' },
  { kind: 'height_cm', label: 'Height', unit: 'cm' },
  { kind: 'spo2', label: 'SpO2', unit: '%' },
  { kind: 'temp_c', label: 'Temperature', unit: '°C' },
  { kind: 'glucose_mg_dl', label: 'Glucose', unit: 'mg/dL' },
]

const VITAL_LABEL: Record<string, string> = Object.fromEntries(
  VITAL_KINDS.map((v) => [v.kind, v.label]),
)

const SEVERITY_OPTIONS: AllergySeverity[] = ['mild', 'moderate', 'severe', 'unknown']
const STATUS_OPTIONS: { value: ConditionStatus; label: string }[] = [
  { value: 'active', label: 'In progress' },
  { value: 'remission', label: 'Remission' },
  { value: 'resolved', label: 'Resolved' },
  { value: 'suspected', label: 'Suspected' },
]

const SEVERITY_BADGE: Record<AllergySeverity, string> = {
  severe: 'kd-badge-bad',
  moderate: 'kd-badge-warn',
  mild: 'kd-badge-ok',
  unknown: 'kd-badge-neutral',
}

const STATUS_BADGE: Record<ConditionStatus, string> = {
  active: 'kd-badge-ok',
  remission: 'kd-badge-warn',
  suspected: 'kd-badge-bad',
  resolved: 'kd-badge-neutral',
}

const STATUS_LABEL: Record<ConditionStatus, string> = {
  active: 'In progress',
  remission: 'Remission',
  resolved: 'Resolved',
  suspected: 'Suspected',
}

const COURSE_OPTIONS: { value: ConditionCourse; label: string }[] = [
  { value: 'chronic', label: 'Long-term / Chronic' },
  { value: 'recurrent', label: 'Recurrent' },
  { value: 'acute', label: 'Acute' },
]

const COURSE_LABEL: Record<ConditionCourse, string> = {
  chronic: 'Chronic',
  recurrent: 'Recurrent',
  acute: 'Acute',
}

const COURSE_BADGE: Record<ConditionCourse, string> = {
  chronic: 'kd-badge-warn',
  recurrent: 'kd-badge-neutral',
  acute: 'kd-badge-ok',
}

// ---------------------------------------------------------------------------
// Vaccinations (Phase C) — Indian schedule catalog, status pills, drafts
// ---------------------------------------------------------------------------

/** Common Indian vaccines & combo brands offered as autocomplete suggestions. */
const VACCINE_SUGGESTIONS = [
  'Hexaxim (DTaP-IPV-Hib-HepB)',
  'Pentaxim',
  'Easyfive',
  'BCG',
  'Hepatitis B',
  'OPV',
  'IPV',
  'Prevenar 13 (PCV)',
  'Rotavac',
  'MMR',
  'Typbar-TCV (Typhoid)',
  'Havrix (Hep A)',
  'Varilrix (Varicella)',
  'Vaxigrip Tetra (Flu)',
  'Boostrix (Tdap)',
  'Gardasil 9 (HPV)',
  'Covishield',
  'Rabipur',
  'Shingrix',
]

const DOSE_LABEL_SUGGESTIONS = ['Dose 1', 'Dose 2', 'Dose 3', 'Booster 1', 'Booster 2', 'Annual']

const SCHEDULE_OPTIONS: { value: VaccineScheduleId; label: string }[] = [
  { value: 'iap', label: 'IAP India' },
  { value: 'uip', label: 'UIP India' },
]

const IMM_STATUS_OPTIONS: { value: ImmunizationStatus; label: string }[] = [
  { value: 'completed', label: 'Completed' },
  { value: 'scheduled', label: 'Scheduled' },
  { value: 'skipped', label: 'Skipped' },
  { value: 'contraindicated', label: 'Contraindicated' },
]

const IMM_STATUS_BADGE: Record<ImmunizationStatus, string> = {
  completed: 'kd-badge-ok',
  scheduled: 'kd-badge-neutral',
  skipped: 'kd-badge-warn',
  contraindicated: 'kd-badge-bad',
}

/** Antigen key → short badge label (a resolved `Hexaxim` shows DTaP · IPV · Hib · HepB). */
const ANTIGEN_LABEL: Record<string, string> = {
  dtap: 'DTaP',
  dtwp: 'DTwP',
  ipv: 'IPV',
  opv: 'OPV',
  hib: 'Hib',
  hepb: 'HepB',
  hepa: 'HepA',
  bcg: 'BCG',
  pcv: 'PCV',
  rotavirus: 'Rotavirus',
  mmr: 'MMR',
  varicella: 'Varicella',
  typhoid_tcv: 'Typhoid TCV',
  tdap: 'Tdap',
  hpv: 'HPV',
  influenza: 'Influenza',
  pneumococcal_adult: 'Pneumococcal',
  shingles: 'Shingles',
}

const ANTIGEN_STATE_LABEL: Record<VaccineAntigenState, string> = {
  up_to_date: 'Up to date',
  due: 'Due',
  due_soon: 'Due soon',
  overdue: 'Overdue',
  upcoming: 'Upcoming',
  past_window: 'Past window',
  unknown: 'Unknown',
}

const ANTIGEN_STATE_BADGE: Record<VaccineAntigenState, string> = {
  up_to_date: 'kd-badge-ok',
  due: 'kd-badge-warn',
  due_soon: 'kd-badge-warn',
  overdue: 'kd-badge-bad',
  upcoming: 'kd-badge-neutral',
  past_window: 'kd-badge-neutral',
  unknown: 'kd-badge-neutral',
}

/** Milestones also report 'completed' once a verified dose satisfies them. */
const MILESTONE_STATE_LABEL: Record<VaccineMilestoneState, string> = {
  ...ANTIGEN_STATE_LABEL,
  completed: 'Completed',
}

const MILESTONE_STATE_BADGE: Record<VaccineMilestoneState, string> = {
  ...ANTIGEN_STATE_BADGE,
  completed: 'kd-badge-ok',
}

/** One recorded dose's editable fields (add + inline edit share the shape). */
interface ImmunizationDraft {
  vaccine_name: string
  brand_name: string
  dose_label: string
  administered_on: string
  due_on: string
  status: ImmunizationStatus
  lot_number: string
  provider_org: string
  notes: string
}

const EMPTY_IMM_DRAFT: ImmunizationDraft = {
  vaccine_name: '',
  brand_name: '',
  dose_label: '',
  administered_on: '',
  due_on: '',
  status: 'completed',
  lot_number: '',
  provider_org: '',
  notes: '',
}

function draftFromImmunization(row: Immunization): ImmunizationDraft {
  return {
    vaccine_name: row.vaccine_name,
    brand_name: row.brand_name ?? '',
    dose_label: row.dose_label ?? '',
    administered_on: row.administered_on ?? '',
    due_on: row.due_on ?? '',
    status: row.status,
    lot_number: row.lot_number ?? '',
    provider_org: row.provider_org ?? '',
    notes: row.notes ?? '',
  }
}

/** One condition form's editable fields (add + inline edit share the shape). */
interface ConditionDraft {
  name: string
  icd10: string
  diagnosed_on: string
  resolved_on: string
  status: ConditionStatus
  course: ConditionCourse
  /** Comma-separated lab keys, as typed. */
  tracked: string
  notes: string
}

const EMPTY_CONDITION_DRAFT: ConditionDraft = {
  name: '',
  icd10: '',
  diagnosed_on: '',
  resolved_on: '',
  status: 'active',
  course: 'chronic',
  tracked: '',
  notes: '',
}

/** Comma-separated keys → de-duplicated (case-insensitive) list, capped like the server. */
function parseMarkerKeys(text: string): string[] {
  const out: string[] = []
  for (const part of text.split(',')) {
    const key = part.trim()
    if (!key) continue
    if (out.some((existing) => existing.toLowerCase() === key.toLowerCase())) continue
    out.push(key)
    if (out.length === 12) break
  }
  return out
}

/** "Since 3 Apr 2019 · In progress" / "3 Apr 2019 → 10 Jan 2024 · Resolved". */
function conditionSpan(condition: Condition): string {
  const { diagnosed_on: start, resolved_on: end } = condition
  const status = STATUS_LABEL[condition.status] ?? condition.status
  if (start && end) return `${fmtDate(start)} → ${fmtDate(end)} · ${status}`
  if (start) return `Since ${fmtDate(start)} · ${status}`
  if (end) return `Until ${fmtDate(end)} · ${status}`
  return status
}

const TODAY = new Date().toISOString().slice(0, 10)

const labelCls = 'mb-1 block text-xs font-medium text-ink2'

// ---------------------------------------------------------------------------
// Shared pieces
// ---------------------------------------------------------------------------

function NeedsReviewBadge() {
  return <span className="kd-badge kd-badge-warn">Needs review</span>
}

function ReviewActions({
  busy,
  onConfirm,
  onDismiss,
}: {
  busy: boolean
  onConfirm: () => void
  onDismiss: () => void
}) {
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <button
        className="kd-btn kd-btn-primary px-3 py-1 text-xs"
        disabled={busy}
        onClick={onConfirm}
      >
        {busy ? <Loader2 size={13} className="animate-spin" /> : <Check size={13} />}
        Confirm
      </button>
      <button className="kd-btn kd-btn-danger px-3 py-1 text-xs" disabled={busy} onClick={onDismiss}>
        <X size={13} /> Dismiss
      </button>
    </div>
  )
}

function Empty({ text }: { text: string }) {
  return <p className="py-6 text-center text-sm text-ink3">{text}</p>
}

// ---------------------------------------------------------------------------
// Vitals trend sparkline (compact inline SVG)
// ---------------------------------------------------------------------------

function VitalSparkline({ points }: { points: Vital[] }) {
  if (points.length < 2) {
    return <p className="text-xs text-ink3">Log at least two readings to see a trend.</p>
  }
  const w = 240
  const h = 56
  const values = points.map((p) => p.value_num)
  const min = Math.min(...values)
  const max = Math.max(...values)
  const span = max - min || 1
  const coords = values.map((value, i) => {
    const x = (i / (values.length - 1)) * (w - 10) + 5
    const y = h - 6 - ((value - min) / span) * (h - 14)
    return `${x.toFixed(1)},${y.toFixed(1)}`
  })
  const last = coords[coords.length - 1].split(',')
  return (
    <div className="flex flex-wrap items-center gap-3">
      <svg
        width={w}
        height={h}
        viewBox={`0 0 ${w} ${h}`}
        role="img"
        aria-label={`Trend of ${points.length} readings, latest ${fmtNum(values[values.length - 1])}`}
        className="shrink-0"
      >
        <polyline
          points={coords.join(' ')}
          fill="none"
          stroke="var(--kd-sage)"
          strokeWidth="1.8"
          strokeLinecap="round"
          strokeLinejoin="round"
          opacity="0.85"
        />
        <circle cx={last[0]} cy={last[1]} r="2.8" fill="var(--kd-sage)" />
      </svg>
      <p className="text-xs text-ink3">
        {points.length} readings · low {fmtNum(min)} · high {fmtNum(max)} · latest{' '}
        {fmtNum(values[values.length - 1])}
      </p>
    </div>
  )
}

// ---------------------------------------------------------------------------
// View
// ---------------------------------------------------------------------------

export function ClinicalProfileView({
  memberId,
  firstName,
  initialTab,
  highlightItemId,
  onOpenConditionTimeline,
  onOpenDoc,
}: Props) {
  const [tab, setTab] = useState<Tab>(initialTab ?? 'medications')
  const [medications, setMedications] = useState<Medication[]>([])
  const [allergies, setAllergies] = useState<Allergy[]>([])
  const [conditions, setConditions] = useState<Condition[]>([])
  const [vitals, setVitals] = useState<Vital[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)

  // Deep-link plumbing: rows are remounted by every reload, so the highlighted
  // row is tracked by ref rather than by a piece of render state.
  const rowRefs = useRef(new Map<string, HTMLElement>())
  const initialTabRef = useRef<ProfileTab | null>(initialTab ?? null)

  // Medications
  const [medFilter, setMedFilter] = useState<'active' | 'stopped' | 'all'>('active')
  const [medForm, setMedForm] = useState({
    name: '',
    dose: '',
    frequency: '',
    indication: '',
    conditionId: '',
    startedOn: '',
    endedOn: '',
  })
  const [editingMed, setEditingMed] = useState<number | null>(null)
  const [medDraft, setMedDraft] = useState({
    name: '',
    dose: '',
    frequency: '',
    indication: '',
    conditionId: '',
    startedOn: '',
    endedOn: '',
  })

  // Allergies
  const [allergyForm, setAllergyForm] = useState<{
    substance: string
    reaction: string
    severity: AllergySeverity
    notedOn: string
  }>({ substance: '', reaction: '', severity: 'unknown', notedOn: '' })
  const [editingAllergy, setEditingAllergy] = useState<number | null>(null)
  const [allergyDraft, setAllergyDraft] = useState({
    substance: '',
    reaction: '',
    severity: 'unknown' as AllergySeverity,
    notedOn: '',
    notes: '',
  })

  // Conditions
  const [conditionForm, setConditionForm] = useState<ConditionDraft>(EMPTY_CONDITION_DRAFT)
  const [conditionError, setConditionError] = useState<string | null>(null)
  const [editingCondition, setEditingCondition] = useState<number | null>(null)
  const [conditionDraft, setConditionDraft] = useState<ConditionDraft>(EMPTY_CONDITION_DRAFT)
  const [conditionEditError, setConditionEditError] = useState<string | null>(null)
  const [markerKeys, setMarkerKeys] = useState<string[]>([])
  const markersLoaded = useRef(false)

  // Vitals
  const [vitalKind, setVitalKind] = useState<VitalKind>('bp_systolic')
  const [vitalValue, setVitalValue] = useState('')
  const [vitalDiastolic, setVitalDiastolic] = useState('')
  const [vitalDate, setVitalDate] = useState(TODAY)
  const [trendKind, setTrendKind] = useState<VitalKind>('bp_systolic')

  // Vaccinations (Phase C)
  const [immunizations, setImmunizations] = useState<Immunization[]>([])
  const [schedule, setSchedule] = useState<VaccineScheduleId>('iap')
  const [vaccination, setVaccination] = useState<VaccinationStatusResponse | null>(null)
  const [vaccinationLoading, setVaccinationLoading] = useState(false)
  const [vaccinationError, setVaccinationError] = useState<string | null>(null)
  /** Bumped after every vaccination write so the schedule status refetches. */
  const [immVersion, setImmVersion] = useState(0)
  const [immForm, setImmForm] = useState<ImmunizationDraft>(EMPTY_IMM_DRAFT)
  const [editingImm, setEditingImm] = useState<number | null>(null)
  const [immDraft, setImmDraft] = useState<ImmunizationDraft>(EMPTY_IMM_DRAFT)
  const [immError, setImmError] = useState<string | null>(null)
  const [expandedAntigens, setExpandedAntigens] = useState<string[]>([])
  const immFormRef = useRef<HTMLFormElement | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [meds, allergyRows, conditionRows, vitalRows, immunizationRows] = await Promise.all([
        listMedications(memberId),
        listAllergies(memberId),
        listConditions(memberId),
        listVitals(memberId),
        listImmunizations(memberId),
      ])
      setMedications(meds)
      setAllergies(allergyRows)
      setConditions(conditionRows)
      setVitals(vitalRows)
      setImmunizations(immunizationRows)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Could not load the clinical profile.')
    } finally {
      setLoading(false)
    }
  }, [memberId])

  useEffect(() => {
    void load()
  }, [load])

  // Age-aware schedule status (IAP / UIP); its failure must never blank the
  // profile, so it keeps its own loading + error state.
  useEffect(() => {
    let cancelled = false
    setVaccinationLoading(true)
    setVaccinationError(null)
    getVaccinationStatus(memberId, schedule)
      .then((res) => {
        if (!cancelled) setVaccination(res)
      })
      .catch((err) => {
        if (cancelled) return
        setVaccination(null)
        setVaccinationError(
          err instanceof ApiError ? err.message : 'Could not load the vaccination schedule.',
        )
      })
      .finally(() => {
        if (!cancelled) setVaccinationLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [memberId, schedule, immVersion])

  // Tracked-marker suggestions for the Conditions tab; purely optional, so a
  // failed directory fetch just leaves the datalist empty.
  useEffect(() => {
    if (tab !== 'conditions' || markersLoaded.current) return
    markersLoaded.current = true
    let cancelled = false
    void listBiomarkerParameters(memberId)
      .then((rows) => {
        if (cancelled) return
        setMarkerKeys(rows.map((row) => row.key).filter((key) => key.length > 0))
      })
      .catch(() => {
        /* suggestions are optional */
      })
    return () => {
      cancelled = true
    }
  }, [tab, memberId])

  /** Run one mutation with a busy key, then reload the profile. */
  const run = useCallback(
    async (key: string, action: () => Promise<unknown>) => {
      setBusy(key)
      setError(null)
      try {
        await action()
        await load()
      } catch (err) {
        setError(err instanceof ApiError ? err.message : 'That change could not be saved.')
      } finally {
        setBusy(null)
      }
    },
    [load],
  )

  // A new deep link (/profile?tab=…) re-selects without remounting.
  useEffect(() => {
    const next = initialTab ?? null
    if (next === initialTabRef.current) return
    initialTabRef.current = next
    if (next) setTab(next)
  }, [initialTab])

  // Deep-linked row: a stopped medication hides behind the 'active' filter, so
  // widen it first — the row can only be scrolled to once it is mounted.
  useEffect(() => {
    if (!highlightItemId || loading) return
    const target = medications.find((med) => med.id === highlightItemId)
    if (tab === 'medications' && target && target.active !== 1 && medFilter !== 'all') {
      setMedFilter('all')
      return
    }
    rowRefs.current.get(`${tab}-${highlightItemId}`)?.scrollIntoView({
      behavior: 'smooth',
      block: 'center',
    })
  }, [highlightItemId, tab, loading, medFilter, medications, allergies, conditions, vitals, immunizations])

  const pendingReview =
    medications.filter((m) => m.verified === 0).length +
    allergies.filter((a) => a.verified === 0).length +
    conditions.filter((c) => c.verified === 0).length +
    immunizations.filter((row) => !row.verified).length

  const visibleMedications = useMemo(
    () =>
      medications.filter((med) =>
        medFilter === 'all' ? true : medFilter === 'active' ? med.active === 1 : med.active === 0,
      ),
    [medications, medFilter],
  )

  const vitalKindsPresent = useMemo(() => {
    const seen: string[] = []
    for (const vital of vitals) {
      if (!seen.includes(vital.kind)) seen.push(vital.kind)
    }
    return seen
  }, [vitals])

  const trendPoints = useMemo(
    () => vitals.filter((vital) => vital.kind === trendKind),
    [vitals, trendKind],
  )

  /** AI-extracted vaccination rows that still need a human decision. */
  const pendingImmunizations = useMemo(
    () => immunizations.filter((row) => !row.verified),
    [immunizations],
  )

  /** Rows whose antigens fall outside the active (IAP / UIP) schedule. */
  const outsideSchedule = useMemo(
    () => new Set((vaccination?.other_records ?? []).map((row) => row.id)),
    [vaccination],
  )

  // ---------------------------------------------------------------- handlers
  async function addMedication(e: FormEvent) {
    e.preventDefault()
    if (!medForm.name.trim() || busy) return
    await run('med-add', () =>
      createMedication(memberId, {
        name: medForm.name.trim(),
        dose: medForm.dose.trim() || null,
        frequency: medForm.frequency.trim() || null,
        indication: medForm.indication.trim() || null,
        started_on: medForm.startedOn || null,
        ended_on: medForm.endedOn || null,
        condition_id: medForm.conditionId ? Number(medForm.conditionId) : null,
      }),
    )
    setMedForm({
      name: '',
      dose: '',
      frequency: '',
      indication: '',
      conditionId: '',
      startedOn: '',
      endedOn: '',
    })
  }

  function startEdit(med: Medication) {
    setEditingMed(med.id)
    setMedDraft({
      name: med.name,
      dose: med.dose ?? '',
      frequency: med.frequency ?? '',
      indication: med.indication ?? '',
      conditionId: med.condition_id != null ? String(med.condition_id) : '',
      startedOn: med.started_on ?? '',
      endedOn: med.ended_on ?? '',
    })
  }

  async function saveEdit(medId: number) {
    if (!medDraft.name.trim()) return
    await run(`med-${medId}`, () =>
      patchMedication(memberId, medId, {
        name: medDraft.name.trim(),
        dose: medDraft.dose.trim() || null,
        frequency: medDraft.frequency.trim() || null,
        indication: medDraft.indication.trim() || null,
        started_on: medDraft.startedOn || null,
        ended_on: medDraft.endedOn || null,
        condition_id: medDraft.conditionId ? Number(medDraft.conditionId) : null,
      }),
    )
    setEditingMed(null)
  }

  async function addAllergy(e: FormEvent) {
    e.preventDefault()
    if (!allergyForm.substance.trim() || busy) return
    await run('allergy-add', () =>
      createAllergy(memberId, {
        substance: allergyForm.substance.trim(),
        reaction: allergyForm.reaction.trim() || null,
        severity: allergyForm.severity,
        noted_on: allergyForm.notedOn || null,
      }),
    )
    setAllergyForm({ substance: '', reaction: '', severity: 'unknown', notedOn: '' })
  }

  function startEditAllergy(allergy: Allergy) {
    setEditingAllergy(allergy.id)
    setAllergyDraft({
      substance: allergy.substance,
      reaction: allergy.reaction ?? '',
      severity: allergy.severity,
      notedOn: allergy.noted_on ?? '',
      notes: allergy.notes ?? '',
    })
  }

  async function saveAllergyEdit(allergyId: number) {
    if (!allergyDraft.substance.trim()) return
    await run(`allergy-${allergyId}`, () =>
      patchAllergy(memberId, allergyId, {
        substance: allergyDraft.substance.trim(),
        reaction: allergyDraft.reaction.trim() || null,
        severity: allergyDraft.severity,
        noted_on: allergyDraft.notedOn || null,
        notes: allergyDraft.notes.trim() || null,
      }),
    )
    setEditingAllergy(null)
  }

  async function addCondition(e: FormEvent) {
    e.preventDefault()
    if (!conditionForm.name.trim() || busy) return
    setBusy('condition-add')
    setConditionError(null)
    try {
      await createCondition(memberId, {
        name: conditionForm.name.trim(),
        icd10: conditionForm.icd10.trim() || null,
        diagnosed_on: conditionForm.diagnosed_on || null,
        resolved_on: conditionForm.resolved_on || null,
        status: conditionForm.status,
        course: conditionForm.course,
        tracked_biomarkers: parseMarkerKeys(conditionForm.tracked),
        notes: conditionForm.notes.trim() || null,
      })
      setConditionForm(EMPTY_CONDITION_DRAFT)
      await load()
    } catch (err) {
      // Surface the server's own 400 detail (e.g. diagnosed_on must not be after resolved_on).
      setConditionError(err instanceof ApiError ? err.message : 'That condition could not be saved.')
    } finally {
      setBusy(null)
    }
  }

  function startEditCondition(condition: Condition) {
    setEditingCondition(condition.id)
    setConditionEditError(null)
    setConditionDraft({
      name: condition.name,
      icd10: condition.icd10 ?? '',
      diagnosed_on: condition.diagnosed_on ?? '',
      resolved_on: condition.resolved_on ?? '',
      status: condition.status,
      course: condition.course,
      tracked: condition.tracked_biomarkers.join(', '),
      notes: condition.notes ?? '',
    })
  }

  async function saveConditionEdit(conditionId: number) {
    if (!conditionDraft.name.trim() || busy) return
    setBusy(`condition-${conditionId}`)
    setConditionEditError(null)
    try {
      await patchCondition(memberId, conditionId, {
        name: conditionDraft.name.trim(),
        icd10: conditionDraft.icd10.trim() || null,
        diagnosed_on: conditionDraft.diagnosed_on || null,
        resolved_on: conditionDraft.resolved_on || null,
        status: conditionDraft.status,
        course: conditionDraft.course,
        tracked_biomarkers: parseMarkerKeys(conditionDraft.tracked),
        notes: conditionDraft.notes.trim() || null,
      })
      setEditingCondition(null)
      await load()
    } catch (err) {
      setConditionEditError(err instanceof ApiError ? err.message : 'That change could not be saved.')
    } finally {
      setBusy(null)
    }
  }

  async function addVital(e: FormEvent) {
    e.preventDefault()
    const value = Number(vitalValue)
    if (!vitalValue.trim() || !Number.isFinite(value) || !vitalDate || busy) return
    const unit = VITAL_KINDS.find((v) => v.kind === vitalKind)?.unit ?? null
    const diastolic = Number(vitalDiastolic)
    const withDiastolic =
      vitalKind === 'bp_systolic' && vitalDiastolic.trim() !== '' && Number.isFinite(diastolic)
    await run('vital-add', async () => {
      await createVital(memberId, { kind: vitalKind, value_num: value, observed_at: vitalDate, unit })
      if (withDiastolic) {
        await createVital(memberId, {
          kind: 'bp_diastolic',
          value_num: diastolic,
          observed_at: vitalDate,
          unit: 'mmHg',
        })
      }
    })
    setVitalValue('')
    setVitalDiastolic('')
  }

  // ------------------------------------------------------ vaccination handlers
  /** One write path for both the Add form (id null) and an inline edit. */
  async function saveImmunization(draft: ImmunizationDraft, immunizationId: number | null) {
    if (!draft.vaccine_name.trim() || busy) return
    setBusy(immunizationId === null ? 'imm-add' : `imm-${immunizationId}`)
    setImmError(null)
    try {
      const body = {
        vaccine_name: draft.vaccine_name.trim(),
        brand_name: draft.brand_name.trim() || null,
        dose_label: draft.dose_label.trim() || null,
        administered_on: draft.administered_on || null,
        due_on: draft.due_on || null,
        status: draft.status,
        lot_number: draft.lot_number.trim() || null,
        provider_org: draft.provider_org.trim() || null,
        notes: draft.notes.trim() || null,
      }
      if (immunizationId === null) {
        await createImmunization(memberId, body)
        setImmForm(EMPTY_IMM_DRAFT)
      } else {
        await patchImmunization(memberId, immunizationId, body)
        setEditingImm(null)
      }
      await load()
      setImmVersion((v) => v + 1)
    } catch (err) {
      // Surface the server's own 400 detail (e.g. an impossible date).
      setImmError(err instanceof ApiError ? err.message : 'That vaccination could not be saved.')
    } finally {
      setBusy(null)
    }
  }

  /** Confirm a "Needs review" row, or delete a row (dismiss / plain delete). */
  async function mutateImmunization(row: Immunization, action: 'confirm' | 'delete') {
    if (busy) return
    setBusy(`imm-${row.id}`)
    setImmError(null)
    try {
      if (action === 'confirm') await patchImmunization(memberId, row.id, { verified: true })
      else await deleteImmunization(memberId, row.id)
      await load()
      setImmVersion((v) => v + 1)
    } catch (err) {
      setImmError(err instanceof ApiError ? err.message : 'That change could not be saved.')
    } finally {
      setBusy(null)
    }
  }

  /** "+ Record" on a checklist row → prefill the Add form with the next dose. */
  function prefillRecord(antigen: VaccineAntigenStatus) {
    const next = antigen.milestones.find(
      (milestone) =>
        milestone.status !== 'completed' &&
        milestone.administered_on === null &&
        milestone.record_id === null,
    )
    setImmForm({ ...EMPTY_IMM_DRAFT, vaccine_name: antigen.label, dose_label: next?.dose_label ?? '' })
    immFormRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  }

  function startEditImmunization(row: Immunization) {
    setEditingImm(row.id)
    setImmError(null)
    setImmDraft(draftFromImmunization(row))
  }

  // ------------------------------------------------------------------ render
  return (
    <div className="mx-auto max-w-7xl px-4 py-6 sm:px-6">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="font-serif text-2xl tracking-tight">{firstName}&apos;s clinical profile</h1>
          <p className="mt-1 text-sm text-ink2">
            Medications, allergies, conditions and vitals — kept on this device only.
          </p>
        </div>
        {pendingReview > 0 && (
          <span className="kd-badge kd-badge-warn">
            {pendingReview} AI-extracted {pendingReview === 1 ? 'item needs' : 'items need'} review
          </span>
        )}
      </div>

      <nav aria-label="Clinical profile sections" className="mt-4 flex flex-wrap gap-1">
        {TABS.map((item) => (
          <button
            key={item.key}
            onClick={() => setTab(item.key)}
            aria-current={tab === item.key ? 'page' : undefined}
            className={`rounded-full px-4 py-1.5 text-sm font-medium transition ${
              tab === item.key ? 'kd-tab-active shadow-sm' : 'text-ink2 hover:text-ink'
            }`}
          >
            {item.label}
          </button>
        ))}
      </nav>

      {error && (
        <p role="alert" className="kd-badge kd-badge-bad mt-4 w-full justify-center whitespace-normal py-2">
          {error}
        </p>
      )}

      {loading ? (
        <p className="flex items-center justify-center gap-2 py-16 text-sm text-ink3">
          <Loader2 size={16} className="animate-spin" /> Loading the clinical profile…
        </p>
      ) : (
        <>
          {/* ------------------------------------------------ Medications */}
          {tab === 'medications' && (
            <section className="kd-card mt-4 p-5">
              <form onSubmit={addMedication} className="grid gap-3 sm:grid-cols-8">
                <div className="sm:col-span-2">
                  <label className={labelCls} htmlFor="cp-med-name">Medication *</label>
                  <input
                    id="cp-med-name"
                    className="kd-input"
                    value={medForm.name}
                    onChange={(e) => setMedForm({ ...medForm, name: e.target.value })}
                    placeholder="e.g. Levothyroxine"
                    required
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-med-dose">Dose</label>
                  <input
                    id="cp-med-dose"
                    className="kd-input"
                    value={medForm.dose}
                    onChange={(e) => setMedForm({ ...medForm, dose: e.target.value })}
                    placeholder="50 mcg"
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-med-freq">Frequency</label>
                  <input
                    id="cp-med-freq"
                    className="kd-input"
                    value={medForm.frequency}
                    onChange={(e) => setMedForm({ ...medForm, frequency: e.target.value })}
                    placeholder="Once daily"
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-med-started">Started on</label>
                  <input
                    id="cp-med-started"
                    type="date"
                    className="kd-input"
                    value={medForm.startedOn}
                    onChange={(e) => setMedForm({ ...medForm, startedOn: e.target.value })}
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-med-ended">Ended on</label>
                  <input
                    id="cp-med-ended"
                    type="date"
                    className="kd-input"
                    value={medForm.endedOn}
                    onChange={(e) => setMedForm({ ...medForm, endedOn: e.target.value })}
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-med-condition">Linked condition</label>
                  <select
                    id="cp-med-condition"
                    className="kd-input"
                    value={medForm.conditionId}
                    onChange={(e) => setMedForm({ ...medForm, conditionId: e.target.value })}
                  >
                    <option value="">None</option>
                    {conditions.map((condition) => (
                      <option key={condition.id} value={condition.id}>
                        {condition.name}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="flex items-end">
                  <button
                    type="submit"
                    className="kd-btn kd-btn-primary w-full"
                    disabled={!medForm.name.trim() || busy === 'med-add'}
                  >
                    {busy === 'med-add' && <Loader2 size={14} className="animate-spin" />}
                    Add medication
                  </button>
                </div>
              </form>

              <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-line pt-4">
                {(['active', 'stopped', 'all'] as const).map((filter) => (
                  <button
                    key={filter}
                    onClick={() => setMedFilter(filter)}
                    className={`kd-badge ${
                      medFilter === filter ? 'kd-badge-ok' : 'kd-badge-neutral'
                    } cursor-pointer capitalize`}
                    aria-pressed={medFilter === filter}
                  >
                    {filter}
                  </button>
                ))}
              </div>

              {visibleMedications.length === 0 ? (
                <Empty text="No medications in this view yet." />
              ) : (
                <ul className="mt-3 divide-y divide-line">
                  {visibleMedications.map((med) => {
                    const rowBusy = busy === `med-${med.id}`
                    const editing = editingMed === med.id
                    const linkedConditionName =
                      med.condition_name ||
                      conditions.find((c) => c.id === med.condition_id)?.name ||
                      'linked condition'
                    return (
                      <li
                        key={med.id}
                        ref={(el) => {
                          if (el) rowRefs.current.set(`medications-${med.id}`, el)
                          else rowRefs.current.delete(`medications-${med.id}`)
                        }}
                        className={`py-3${
                          highlightItemId === med.id ? ' rounded-lg ring-2 ring-sage/50' : ''
                        }`}
                      >
                        {editing ? (
                          <div className="grid gap-2 sm:grid-cols-7">
                            <input
                              className="kd-input"
                              value={medDraft.name}
                              onChange={(e) => setMedDraft({ ...medDraft, name: e.target.value })}
                              aria-label="Medication name"
                            />
                            <input
                              className="kd-input"
                              value={medDraft.dose}
                              onChange={(e) => setMedDraft({ ...medDraft, dose: e.target.value })}
                              aria-label="Dose"
                              placeholder="Dose"
                            />
                            <input
                              className="kd-input"
                              value={medDraft.frequency}
                              onChange={(e) =>
                                setMedDraft({ ...medDraft, frequency: e.target.value })
                              }
                              aria-label="Frequency"
                              placeholder="Frequency"
                            />
                            <input
                              type="date"
                              className="kd-input"
                              value={medDraft.startedOn}
                              onChange={(e) =>
                                setMedDraft({ ...medDraft, startedOn: e.target.value })
                              }
                              aria-label="Started on"
                            />
                            <input
                              type="date"
                              className="kd-input"
                              value={medDraft.endedOn}
                              onChange={(e) =>
                                setMedDraft({ ...medDraft, endedOn: e.target.value })
                              }
                              aria-label="Ended on"
                            />
                            <select
                              className="kd-input"
                              value={medDraft.conditionId}
                              onChange={(e) =>
                                setMedDraft({ ...medDraft, conditionId: e.target.value })
                              }
                              aria-label="Linked condition"
                            >
                              <option value="">None</option>
                              {conditions.map((condition) => (
                                <option key={condition.id} value={condition.id}>
                                  {condition.name}
                                </option>
                              ))}
                            </select>
                            <div className="flex items-center gap-2">
                              <button
                                className="kd-btn kd-btn-primary px-3 py-1 text-xs"
                                disabled={!medDraft.name.trim() || rowBusy}
                                onClick={() => void saveEdit(med.id)}
                              >
                                Save
                              </button>
                              <button
                                className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                                onClick={() => setEditingMed(null)}
                              >
                                Cancel
                              </button>
                            </div>
                          </div>
                        ) : (
                          <div className="flex flex-wrap items-start justify-between gap-3">
                            <div>
                              <p className="text-sm font-medium">
                                {med.name}
                                {med.dose ? ` · ${med.dose}` : ''}
                                {med.frequency ? ` · ${med.frequency}` : ''}
                              </p>
                              {med.indication && (
                                <p className="text-xs text-ink3">For: {med.indication}</p>
                              )}
                              {med.started_on && (
                                <p className="text-xs text-ink3">
                                  Started {fmtDate(med.started_on)}
                                  {med.ended_on ? ` → ${fmtDate(med.ended_on)}` : ''}
                                </p>
                              )}
                              {!med.started_on && med.ended_on && (
                                <p className="text-xs text-ink3">Ended {fmtDate(med.ended_on)}</p>
                              )}
                              <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                                {med.active === 0 && (
                                  <span className="kd-badge kd-badge-neutral">Stopped</span>
                                )}
                                {med.condition_id != null &&
                                  (onOpenConditionTimeline ? (
                                    <button
                                      className="kd-badge kd-badge-neutral cursor-pointer"
                                      onClick={() => onOpenConditionTimeline(med.condition_id as number)}
                                      title="Open this condition's timeline lens"
                                    >
                                      For: {linkedConditionName}
                                    </button>
                                  ) : (
                                    <span className="kd-badge kd-badge-neutral">
                                      For: {linkedConditionName}
                                    </span>
                                  ))}
                                {med.verified === 0 && <NeedsReviewBadge />}
                              </div>
                            </div>
                            <div className="flex flex-wrap items-center gap-1.5">
                              {med.verified === 0 && (
                                <ReviewActions
                                  busy={rowBusy}
                                  onConfirm={() =>
                                    void run(`med-${med.id}`, () =>
                                      patchMedication(memberId, med.id, { verified: true }),
                                    )
                                  }
                                  onDismiss={() =>
                                    void run(`med-${med.id}`, () => deleteMedication(memberId, med.id))
                                  }
                                />
                              )}
                              <button
                                className="kd-btn kd-btn-outline px-3 py-1 text-xs"
                                disabled={rowBusy}
                                onClick={() =>
                                  void run(`med-${med.id}`, () =>
                                    patchMedication(memberId, med.id, { active: med.active !== 1 }),
                                  )
                                }
                              >
                                {med.active === 1 ? 'Mark stopped' : 'Mark active'}
                              </button>
                              <button
                                className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                                onClick={() => startEdit(med)}
                                aria-label={`Edit ${med.name}`}
                              >
                                <Pencil size={13} />
                              </button>
                              <button
                                className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                                disabled={rowBusy}
                                onClick={() =>
                                  void run(`med-${med.id}`, () => deleteMedication(memberId, med.id))
                                }
                                aria-label={`Delete ${med.name}`}
                              >
                                <Trash2 size={13} />
                              </button>
                            </div>
                          </div>
                        )}
                      </li>
                    )
                  })}
                </ul>
              )}
            </section>
          )}

          {/* -------------------------------------------------- Allergies */}
          {tab === 'allergies' && (
            <section className="kd-card mt-4 p-5">
              <form onSubmit={addAllergy} className="grid gap-3 sm:grid-cols-5">
                <div>
                  <label className={labelCls} htmlFor="cp-allergy-substance">Substance *</label>
                  <input
                    id="cp-allergy-substance"
                    className="kd-input"
                    value={allergyForm.substance}
                    onChange={(e) =>
                      setAllergyForm({ ...allergyForm, substance: e.target.value })
                    }
                    placeholder="e.g. Penicillin"
                    required
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-allergy-reaction">Reaction</label>
                  <input
                    id="cp-allergy-reaction"
                    className="kd-input"
                    value={allergyForm.reaction}
                    onChange={(e) => setAllergyForm({ ...allergyForm, reaction: e.target.value })}
                    placeholder="Rash, swelling"
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-allergy-severity">Severity</label>
                  <select
                    id="cp-allergy-severity"
                    className="kd-input"
                    value={allergyForm.severity}
                    onChange={(e) =>
                      setAllergyForm({
                        ...allergyForm,
                        severity: e.target.value as AllergySeverity,
                      })
                    }
                  >
                    {SEVERITY_OPTIONS.map((option) => (
                      <option key={option} value={option}>
                        {option}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-allergy-noted">Noted on</label>
                  <input
                    id="cp-allergy-noted"
                    type="date"
                    className="kd-input"
                    value={allergyForm.notedOn}
                    onChange={(e) => setAllergyForm({ ...allergyForm, notedOn: e.target.value })}
                  />
                </div>
                <div className="flex items-end">
                  <button
                    type="submit"
                    className="kd-btn kd-btn-primary w-full"
                    disabled={!allergyForm.substance.trim() || busy === 'allergy-add'}
                  >
                    {busy === 'allergy-add' && <Loader2 size={14} className="animate-spin" />}
                    Add allergy
                  </button>
                </div>
              </form>

              {allergies.length === 0 ? (
                <Empty text="No allergies recorded." />
              ) : (
                <ul className="mt-4 divide-y divide-line">
                  {allergies.map((allergy) => {
                    const rowBusy = busy === `allergy-${allergy.id}`
                    const editing = editingAllergy === allergy.id
                    return (
                      <li
                        key={allergy.id}
                        ref={(el) => {
                          if (el) rowRefs.current.set(`allergies-${allergy.id}`, el)
                          else rowRefs.current.delete(`allergies-${allergy.id}`)
                        }}
                        className={`py-3${
                          highlightItemId === allergy.id ? ' rounded-lg ring-2 ring-sage/50' : ''
                        }`}
                      >
                        {editing ? (
                          <div className="grid gap-2 sm:grid-cols-6">
                            <input
                              className="kd-input"
                              value={allergyDraft.substance}
                              onChange={(e) =>
                                setAllergyDraft({ ...allergyDraft, substance: e.target.value })
                              }
                              aria-label="Substance"
                              placeholder="Substance"
                            />
                            <input
                              className="kd-input"
                              value={allergyDraft.reaction}
                              onChange={(e) =>
                                setAllergyDraft({ ...allergyDraft, reaction: e.target.value })
                              }
                              aria-label="Reaction"
                              placeholder="Reaction"
                            />
                            <select
                              className="kd-input"
                              value={allergyDraft.severity}
                              onChange={(e) =>
                                setAllergyDraft({
                                  ...allergyDraft,
                                  severity: e.target.value as AllergySeverity,
                                })
                              }
                              aria-label="Severity"
                            >
                              {SEVERITY_OPTIONS.map((option) => (
                                <option key={option} value={option}>
                                  {option}
                                </option>
                              ))}
                            </select>
                            <input
                              type="date"
                              className="kd-input"
                              value={allergyDraft.notedOn}
                              onChange={(e) =>
                                setAllergyDraft({ ...allergyDraft, notedOn: e.target.value })
                              }
                              aria-label="Noted on"
                            />
                            <input
                              className="kd-input"
                              value={allergyDraft.notes}
                              onChange={(e) =>
                                setAllergyDraft({ ...allergyDraft, notes: e.target.value })
                              }
                              aria-label="Notes"
                              placeholder="Notes"
                            />
                            <div className="flex items-center gap-2">
                              <button
                                className="kd-btn kd-btn-primary px-3 py-1 text-xs"
                                disabled={!allergyDraft.substance.trim() || rowBusy}
                                onClick={() => void saveAllergyEdit(allergy.id)}
                              >
                                Save
                              </button>
                              <button
                                className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                                onClick={() => setEditingAllergy(null)}
                              >
                                Cancel
                              </button>
                            </div>
                          </div>
                        ) : (
                          <div className="flex flex-wrap items-start justify-between gap-3">
                            <div>
                              <p className="text-sm font-medium">
                                {allergy.substance}
                                {allergy.reaction ? ` · ${allergy.reaction}` : ''}
                              </p>
                              <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                                <span className={`kd-badge ${SEVERITY_BADGE[allergy.severity] ?? 'kd-badge-neutral'}`}>
                                  {allergy.severity}
                                </span>
                                {allergy.noted_on && (
                                  <span className="text-xs text-ink3">{fmtDate(allergy.noted_on)}</span>
                                )}
                                {allergy.verified === 0 && <NeedsReviewBadge />}
                              </div>
                            </div>
                            <div className="flex flex-wrap items-center gap-1.5">
                              {allergy.verified === 0 && (
                                <ReviewActions
                                  busy={rowBusy}
                                  onConfirm={() =>
                                    void run(`allergy-${allergy.id}`, () =>
                                      patchAllergy(memberId, allergy.id, { verified: true }),
                                    )
                                  }
                                  onDismiss={() =>
                                    void run(`allergy-${allergy.id}`, () =>
                                      deleteAllergy(memberId, allergy.id),
                                    )
                                  }
                                />
                              )}
                              <button
                                className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                                onClick={() => startEditAllergy(allergy)}
                                aria-label={`Edit ${allergy.substance}`}
                              >
                                <Pencil size={13} />
                              </button>
                              <button
                                className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                                disabled={rowBusy}
                                onClick={() =>
                                  void run(`allergy-${allergy.id}`, () =>
                                    deleteAllergy(memberId, allergy.id),
                                  )
                                }
                                aria-label={`Delete ${allergy.substance}`}
                              >
                                <Trash2 size={13} />
                              </button>
                            </div>
                          </div>
                        )}
                      </li>
                    )
                  })}
                </ul>
              )}
            </section>
          )}

          {/* ------------------------------------------------- Conditions */}
          {tab === 'conditions' && (
            <section className="kd-card mt-4 p-5">
              <datalist id="cp-marker-keys">
                {markerKeys.map((key) => (
                  <option key={key} value={key} />
                ))}
              </datalist>

              <form onSubmit={addCondition} className="grid gap-3 sm:grid-cols-4">
                <div>
                  <label className={labelCls} htmlFor="cp-condition-name">Condition *</label>
                  <input
                    id="cp-condition-name"
                    className="kd-input"
                    value={conditionForm.name}
                    onChange={(e) => setConditionForm({ ...conditionForm, name: e.target.value })}
                    placeholder="e.g. Hypothyroidism"
                    required
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-condition-start">Start date</label>
                  <input
                    id="cp-condition-start"
                    type="date"
                    className="kd-input"
                    value={conditionForm.diagnosed_on}
                    onChange={(e) =>
                      setConditionForm({ ...conditionForm, diagnosed_on: e.target.value })
                    }
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-condition-end">End date</label>
                  <input
                    id="cp-condition-end"
                    type="date"
                    className="kd-input"
                    value={conditionForm.resolved_on}
                    onChange={(e) =>
                      setConditionForm({ ...conditionForm, resolved_on: e.target.value })
                    }
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-condition-status">Status</label>
                  <select
                    id="cp-condition-status"
                    className="kd-input"
                    value={conditionForm.status}
                    onChange={(e) =>
                      setConditionForm({
                        ...conditionForm,
                        status: e.target.value as ConditionStatus,
                      })
                    }
                  >
                    {STATUS_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-condition-course">Course</label>
                  <select
                    id="cp-condition-course"
                    className="kd-input"
                    value={conditionForm.course}
                    onChange={(e) =>
                      setConditionForm({
                        ...conditionForm,
                        course: e.target.value as ConditionCourse,
                      })
                    }
                  >
                    {COURSE_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-condition-markers">Tracked lab markers</label>
                  <input
                    id="cp-condition-markers"
                    className="kd-input"
                    list="cp-marker-keys"
                    value={conditionForm.tracked}
                    onChange={(e) =>
                      setConditionForm({ ...conditionForm, tracked: e.target.value })
                    }
                    placeholder="tsh, hba1c (comma-separated)"
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-condition-icd">ICD-10</label>
                  <input
                    id="cp-condition-icd"
                    className="kd-input"
                    value={conditionForm.icd10}
                    onChange={(e) => setConditionForm({ ...conditionForm, icd10: e.target.value })}
                    placeholder="E03.9"
                  />
                </div>
                <div className="flex items-end">
                  <button
                    type="submit"
                    className="kd-btn kd-btn-primary w-full"
                    disabled={!conditionForm.name.trim() || busy === 'condition-add'}
                  >
                    {busy === 'condition-add' && <Loader2 size={14} className="animate-spin" />}
                    Add condition
                  </button>
                </div>
                <div className="sm:col-span-4">
                  <label className={labelCls} htmlFor="cp-condition-notes">Notes</label>
                  <input
                    id="cp-condition-notes"
                    className="kd-input"
                    value={conditionForm.notes}
                    onChange={(e) => setConditionForm({ ...conditionForm, notes: e.target.value })}
                    placeholder="Anything worth remembering about this condition"
                  />
                </div>
              </form>

              {conditionError && (
                <p
                  role="alert"
                  className="kd-badge kd-badge-bad mt-3 w-full justify-center whitespace-normal py-2"
                >
                  {conditionError}
                </p>
              )}

              {conditions.length === 0 ? (
                <Empty text="No conditions recorded." />
              ) : (
                <ul className="mt-4 divide-y divide-line">
                  {conditions.map((condition) => {
                    const rowBusy = busy === `condition-${condition.id}`
                    const editing = editingCondition === condition.id
                    return (
                      <li
                        key={condition.id}
                        ref={(el) => {
                          if (el) rowRefs.current.set(`conditions-${condition.id}`, el)
                          else rowRefs.current.delete(`conditions-${condition.id}`)
                        }}
                        className={`py-3${
                          highlightItemId === condition.id ? ' rounded-lg ring-2 ring-sage/50' : ''
                        }`}
                      >
                        {editing ? (
                          <div className="grid gap-2 sm:grid-cols-4">
                            <input
                              className="kd-input"
                              value={conditionDraft.name}
                              onChange={(e) =>
                                setConditionDraft({ ...conditionDraft, name: e.target.value })
                              }
                              aria-label="Condition name"
                            />
                            <input
                              className="kd-input"
                              type="date"
                              value={conditionDraft.diagnosed_on}
                              onChange={(e) =>
                                setConditionDraft({
                                  ...conditionDraft,
                                  diagnosed_on: e.target.value,
                                })
                              }
                              aria-label="Start date"
                            />
                            <input
                              className="kd-input"
                              type="date"
                              value={conditionDraft.resolved_on}
                              onChange={(e) =>
                                setConditionDraft({
                                  ...conditionDraft,
                                  resolved_on: e.target.value,
                                })
                              }
                              aria-label="End date"
                            />
                            <select
                              className="kd-input"
                              value={conditionDraft.status}
                              onChange={(e) =>
                                setConditionDraft({
                                  ...conditionDraft,
                                  status: e.target.value as ConditionStatus,
                                })
                              }
                              aria-label="Status"
                            >
                              {STATUS_OPTIONS.map((option) => (
                                <option key={option.value} value={option.value}>
                                  {option.label}
                                </option>
                              ))}
                            </select>
                            <select
                              className="kd-input"
                              value={conditionDraft.course}
                              onChange={(e) =>
                                setConditionDraft({
                                  ...conditionDraft,
                                  course: e.target.value as ConditionCourse,
                                })
                              }
                              aria-label="Course"
                            >
                              {COURSE_OPTIONS.map((option) => (
                                <option key={option.value} value={option.value}>
                                  {option.label}
                                </option>
                              ))}
                            </select>
                            <input
                              className="kd-input"
                              list="cp-marker-keys"
                              value={conditionDraft.tracked}
                              onChange={(e) =>
                                setConditionDraft({ ...conditionDraft, tracked: e.target.value })
                              }
                              aria-label="Tracked lab markers"
                              placeholder="Tracked lab markers (comma-separated)"
                            />
                            <input
                              className="kd-input"
                              value={conditionDraft.icd10}
                              onChange={(e) =>
                                setConditionDraft({ ...conditionDraft, icd10: e.target.value })
                              }
                              aria-label="ICD-10"
                              placeholder="ICD-10"
                            />
                            <div className="flex items-center gap-2">
                              <button
                                className="kd-btn kd-btn-primary px-3 py-1 text-xs"
                                disabled={!conditionDraft.name.trim() || rowBusy}
                                onClick={() => void saveConditionEdit(condition.id)}
                              >
                                {rowBusy && <Loader2 size={13} className="animate-spin" />}
                                Save
                              </button>
                              <button
                                className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                                onClick={() => {
                                  setEditingCondition(null)
                                  setConditionEditError(null)
                                }}
                              >
                                Cancel
                              </button>
                            </div>
                            <input
                              className="kd-input sm:col-span-4"
                              value={conditionDraft.notes}
                              onChange={(e) =>
                                setConditionDraft({ ...conditionDraft, notes: e.target.value })
                              }
                              aria-label="Notes"
                              placeholder="Notes"
                            />
                            {conditionEditError && (
                              <p
                                role="alert"
                                className="kd-badge kd-badge-bad whitespace-normal py-1 sm:col-span-4"
                              >
                                {conditionEditError}
                              </p>
                            )}
                          </div>
                        ) : (
                          <div className="flex flex-wrap items-start justify-between gap-3">
                            <div>
                              <p className="text-sm font-medium">
                                {condition.name}
                                {condition.icd10 ? ` · ${condition.icd10}` : ''}
                              </p>
                              <p className="text-xs text-ink3">{conditionSpan(condition)}</p>
                              <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                                <span
                                  className={`kd-badge ${
                                    STATUS_BADGE[condition.status] ?? 'kd-badge-neutral'
                                  }`}
                                >
                                  {STATUS_LABEL[condition.status] ?? condition.status}
                                </span>
                                <span
                                  className={`kd-badge ${
                                    COURSE_BADGE[condition.course] ?? 'kd-badge-neutral'
                                  }`}
                                >
                                  {COURSE_LABEL[condition.course] ?? condition.course}
                                </span>
                                <span className="text-xs text-ink3">
                                  {condition.document_count} docs · {condition.medication_count} meds ·{' '}
                                  {condition.scenario_count} episodes
                                </span>
                                {condition.tracked_biomarkers.length > 0 && (
                                  <span className="text-xs text-ink3">
                                    Markers: {condition.tracked_biomarkers.join(', ')}
                                  </span>
                                )}
                                {condition.verified === 0 && <NeedsReviewBadge />}
                              </div>
                            </div>
                            <div className="flex flex-wrap items-center gap-1.5">
                              {condition.verified === 0 && (
                                <ReviewActions
                                  busy={rowBusy}
                                  onConfirm={() =>
                                    void run(`condition-${condition.id}`, () =>
                                      patchCondition(memberId, condition.id, { verified: true }),
                                    )
                                  }
                                  onDismiss={() =>
                                    void run(`condition-${condition.id}`, () =>
                                      deleteCondition(memberId, condition.id),
                                    )
                                  }
                                />
                              )}
                              {onOpenConditionTimeline && (
                                <button
                                  className="kd-btn kd-btn-outline px-3 py-1 text-xs"
                                  onClick={() => onOpenConditionTimeline(condition.id)}
                                >
                                  Timeline lens →
                                </button>
                              )}
                              <button
                                className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                                onClick={() => startEditCondition(condition)}
                                aria-label={`Edit ${condition.name}`}
                              >
                                <Pencil size={13} />
                              </button>
                              <button
                                className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                                disabled={rowBusy}
                                onClick={() =>
                                  void run(`condition-${condition.id}`, () =>
                                    deleteCondition(memberId, condition.id),
                                  )
                                }
                                aria-label={`Delete ${condition.name}`}
                              >
                                <Trash2 size={13} />
                              </button>
                            </div>
                          </div>
                        )}
                      </li>
                    )
                  })}
                </ul>
              )}
            </section>
          )}

          {/* ----------------------------------------------------- Vitals */}
          {tab === 'vitals' && (
            <section className="kd-card mt-4 p-5">
              <form onSubmit={addVital} className="grid gap-3 sm:grid-cols-5">
                <div>
                  <label className={labelCls} htmlFor="cp-vital-kind">Reading</label>
                  <select
                    id="cp-vital-kind"
                    className="kd-input"
                    value={vitalKind}
                    onChange={(e) => setVitalKind(e.target.value)}
                  >
                    {VITAL_KINDS.map((vital) => (
                      <option key={vital.kind} value={vital.kind}>
                        {vital.label} ({vital.unit})
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-vital-value">Value *</label>
                  <input
                    id="cp-vital-value"
                    className="kd-input"
                    value={vitalValue}
                    onChange={(e) => setVitalValue(e.target.value)}
                    inputMode="decimal"
                    placeholder={vitalKind === 'bp_systolic' ? '120' : 'e.g. 72'}
                    required
                  />
                </div>
                {vitalKind === 'bp_systolic' ? (
                  <div>
                    <label className={labelCls} htmlFor="cp-vital-diastolic">Diastolic</label>
                    <input
                      id="cp-vital-diastolic"
                      className="kd-input"
                      value={vitalDiastolic}
                      onChange={(e) => setVitalDiastolic(e.target.value)}
                      inputMode="decimal"
                      placeholder="80 (optional)"
                    />
                  </div>
                ) : (
                  <div className="hidden sm:block" />
                )}
                <div>
                  <label className={labelCls} htmlFor="cp-vital-date">Date *</label>
                  <input
                    id="cp-vital-date"
                    type="date"
                    className="kd-input"
                    value={vitalDate}
                    onChange={(e) => setVitalDate(e.target.value)}
                    required
                  />
                </div>
                <div className="flex items-end">
                  <button
                    type="submit"
                    className="kd-btn kd-btn-primary w-full"
                    disabled={!vitalValue.trim() || !vitalDate || busy === 'vital-add'}
                  >
                    {busy === 'vital-add' && <Loader2 size={14} className="animate-spin" />}
                    Log reading
                  </button>
                </div>
              </form>

              {vitals.length === 0 ? (
                <Empty text="No vitals logged yet." />
              ) : (
                <>
                  <div className="mt-5 border-t border-line pt-4">
                    <div className="flex flex-wrap items-center gap-2">
                      <label className="text-xs font-medium text-ink2" htmlFor="cp-trend-kind">
                        Trend
                      </label>
                      <select
                        id="cp-trend-kind"
                        className="kd-input w-auto"
                        value={trendKind}
                        onChange={(e) => setTrendKind(e.target.value)}
                      >
                        {(vitalKindsPresent.length > 0 ? vitalKindsPresent : [trendKind]).map(
                          (kind) => (
                            <option key={kind} value={kind}>
                              {VITAL_LABEL[kind] ?? kind}
                            </option>
                          ),
                        )}
                      </select>
                    </div>
                    <div className="mt-3">
                      <VitalSparkline points={trendPoints} />
                    </div>
                  </div>

                  <table className="mt-5 w-full border-collapse text-sm">
                    <thead>
                      <tr className="border-b border-line text-left text-xs uppercase tracking-wide text-ink3">
                        <th className="py-2 pr-3 font-semibold">Reading</th>
                        <th className="py-2 pr-3 font-semibold">Value</th>
                        <th className="py-2 pr-3 font-semibold">Date</th>
                        <th className="py-2 font-semibold" aria-label="Actions" />
                      </tr>
                    </thead>
                    <tbody>
                      {vitals.map((vital) => (
                        <tr
                          key={vital.id}
                          ref={(el) => {
                            if (el) rowRefs.current.set(`vitals-${vital.id}`, el)
                            else rowRefs.current.delete(`vitals-${vital.id}`)
                          }}
                          className={`border-b border-line last:border-0${
                            highlightItemId === vital.id
                              ? ' bg-sage/10 ring-2 ring-sage/50'
                              : ''
                          }`}
                        >
                          <td className="py-2 pr-3">{VITAL_LABEL[vital.kind] ?? vital.kind}</td>
                          <td className="py-2 pr-3 font-mono">
                            {fmtNum(vital.value_num)}
                            {vital.unit ? ` ${vital.unit}` : ''}
                          </td>
                          <td className="py-2 pr-3 text-ink2">{fmtDate(vital.observed_at)}</td>
                          <td className="py-2 text-right">
                            <button
                              className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                              disabled={busy === `vital-${vital.id}`}
                              onClick={() =>
                                void run(`vital-${vital.id}`, () =>
                                  deleteVital(memberId, vital.id),
                                )
                              }
                              aria-label={`Delete ${VITAL_LABEL[vital.kind] ?? vital.kind} reading`}
                            >
                              <Trash2 size={13} />
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </>
              )}
            </section>
          )}
          {/* ------------------------------------------------ Vaccinations */}
          {tab === 'vaccinations' && (
            <section className="kd-card mt-4 p-5">
              <datalist id="cp-vaccine-suggestions">
                {VACCINE_SUGGESTIONS.map((name) => (
                  <option key={name} value={name} />
                ))}
              </datalist>
              <datalist id="cp-dose-suggestions">
                {DOSE_LABEL_SUGGESTIONS.map((label) => (
                  <option key={label} value={label} />
                ))}
              </datalist>

              {/* Schedule toggle + summary badges */}
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h2 className="flex items-center gap-2 font-serif text-lg tracking-tight">
                    <Syringe size={17} className="text-sage" /> Vaccination schedule
                  </h2>
                  <p className="mt-0.5 text-xs text-ink3">
                    {vaccination?.schedule_label ?? 'India schedule'} · age-aware due dates
                  </p>
                </div>
                {vaccination?.age_group !== 'adult' && (
                  <div
                    className="flex flex-wrap items-center gap-1.5"
                    role="group"
                    aria-label="Vaccination schedule"
                  >
                    {SCHEDULE_OPTIONS.map((option) => (
                      <button
                        key={option.value}
                        type="button"
                        aria-pressed={schedule === option.value}
                        onClick={() => setSchedule(option.value)}
                        className={`kd-badge cursor-pointer ${
                          schedule === option.value ? 'kd-badge-ok' : 'kd-badge-neutral'
                        }`}
                      >
                        {option.label}
                      </button>
                    ))}
                  </div>
                )}
              </div>

              {vaccinationLoading && !vaccination && (
                <p className="mt-4 flex items-center gap-2 text-sm text-ink3">
                  <Loader2 size={14} className="animate-spin" /> Loading the schedule…
                </p>
              )}

              {vaccinationError && (
                <p
                  role="alert"
                  className="kd-badge kd-badge-bad mt-4 w-full justify-center whitespace-normal py-2"
                >
                  {vaccinationError}
                </p>
              )}

              {vaccination && (
                <>
                  <div className="mt-4 flex flex-wrap items-center gap-1.5">
                    <span className="kd-badge kd-badge-ok">
                      Up to date · {vaccination.counts.up_to_date}
                    </span>
                    <span className="kd-badge kd-badge-warn">
                      Due / Due soon · {vaccination.counts.due + vaccination.counts.due_soon}
                    </span>
                    <span className="kd-badge kd-badge-bad">
                      Overdue · {vaccination.counts.overdue}
                    </span>
                    <span className="kd-badge kd-badge-warn">
                      Needs review · {vaccination.counts.pending_review}
                    </span>
                    <span className="text-xs text-ink3">
                      {vaccination.counts.total_recorded} dose
                      {vaccination.counts.total_recorded === 1 ? '' : 's'} recorded
                    </span>
                  </div>

                  {vaccination.dob_missing && (
                    <p className="mt-3 flex items-start gap-2 rounded-lg border border-line bg-raised px-3 py-2 text-xs text-ink2">
                      <AlertTriangle size={14} className="mt-0.5 shrink-0 text-[var(--kd-warn)]" />
                      <span>
                        Add exact Date of Birth in Edit Profile for precise age-based due dates.
                      </span>
                    </p>
                  )}
                </>
              )}

              {/* AI-extracted rows awaiting a human decision */}
              {pendingImmunizations.length > 0 && (
                <div className="mt-5">
                  <h3 className="text-[11px] uppercase tracking-[0.14em] text-ink3">
                    Pending review · {pendingImmunizations.length}
                  </h3>
                  <ul className="mt-2 space-y-2">
                    {pendingImmunizations.map((row) => (
                      <li
                        key={row.id}
                        className="flex flex-wrap items-start justify-between gap-3 rounded-lg border border-[var(--kd-warn-border)] bg-[var(--kd-warn-bg)] p-3"
                      >
                        <div>
                          <p className="text-sm font-medium">
                            {row.vaccine_name}
                            {row.brand_name ? ` · ${row.brand_name}` : ''}
                            {row.dose_label ? ` · ${row.dose_label}` : ''}
                          </p>
                          <p className="text-xs text-ink2">
                            {row.administered_on
                              ? `Given ${fmtDate(row.administered_on)}`
                              : row.due_on
                                ? `Due ${fmtDate(row.due_on)}`
                                : 'No date yet'}
                            {row.provider_org ? ` · ${row.provider_org}` : ''}
                          </p>
                          <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                            <NeedsReviewBadge />
                            {row.antigens.map((antigen) => (
                              <span key={antigen} className="kd-badge kd-badge-neutral">
                                {ANTIGEN_LABEL[antigen] ?? antigen.toUpperCase()}
                              </span>
                            ))}
                          </div>
                        </div>
                        <ReviewActions
                          busy={busy === `imm-${row.id}`}
                          onConfirm={() => void mutateImmunization(row, 'confirm')}
                          onDismiss={() => void mutateImmunization(row, 'delete')}
                        />
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Schedule checklist */}
              {vaccination && vaccination.antigens.length > 0 && (
                <div className="mt-5">
                  <h3 className="text-[11px] uppercase tracking-[0.14em] text-ink3">
                    Schedule checklist
                  </h3>
                  <ul className="mt-2 divide-y divide-line rounded-lg border border-line">
                    {vaccination.antigens.map((antigen) => {
                      const expanded = expandedAntigens.includes(antigen.antigen)
                      return (
                        <li key={antigen.antigen} className="p-3">
                          <div className="flex flex-wrap items-start justify-between gap-3">
                            <div className="min-w-0">
                              <button
                                type="button"
                                aria-expanded={expanded}
                                onClick={() =>
                                  setExpandedAntigens((prev) =>
                                    prev.includes(antigen.antigen)
                                      ? prev.filter((key) => key !== antigen.antigen)
                                      : [...prev, antigen.antigen],
                                  )
                                }
                                className="flex items-center gap-1.5 text-left"
                              >
                                <ChevronRight
                                  size={13}
                                  className={expanded ? 'rotate-90 transition' : 'transition'}
                                />
                                <span className="text-sm font-medium">{antigen.label}</span>
                              </button>
                              <p className="mt-0.5 pl-5 text-xs text-ink3">{antigen.description}</p>
                              <div className="mt-1.5 flex flex-wrap items-center gap-1.5 pl-5">
                                <span
                                  className={`kd-badge ${ANTIGEN_STATE_BADGE[antigen.status]}`}
                                >
                                  {ANTIGEN_STATE_LABEL[antigen.status]}
                                </span>
                                <span className="text-xs text-ink3">
                                  {antigen.recurring
                                    ? 'Annual'
                                    : `${antigen.completed_doses}/${antigen.expected_doses} doses`}
                                </span>
                              </div>
                            </div>
                            <button
                              type="button"
                              className="kd-btn kd-btn-outline px-3 py-1 text-xs"
                              onClick={() => prefillRecord(antigen)}
                            >
                              <Plus size={13} /> Record
                            </button>
                          </div>

                          {expanded && (
                            <ul className="mt-2 space-y-1 pl-5">
                              {antigen.milestones.map((milestone, index) => {
                                const done =
                                  milestone.status === 'completed' ||
                                  milestone.administered_on !== null
                                return (
                                  <li
                                    key={`${antigen.antigen}-${milestone.dose_label}-${index}`}
                                    className="flex flex-wrap items-center gap-2 text-xs"
                                  >
                                    <span className="w-4 text-center text-sage" aria-hidden="true">
                                      {done ? '✓' : ''}
                                    </span>
                                    <span className="font-medium text-ink2">
                                      {milestone.dose_label}
                                    </span>
                                    <span className="text-ink3">{milestone.age_label}</span>
                                    {done ? (
                                      <span className="text-ink3">
                                        {milestone.administered_on
                                          ? `given ${fmtDate(milestone.administered_on)}`
                                          : 'completed'}
                                      </span>
                                    ) : (
                                      <>
                                        <span
                                          className={`kd-badge ${MILESTONE_STATE_BADGE[milestone.status]}`}
                                        >
                                          {MILESTONE_STATE_LABEL[milestone.status]}
                                        </span>
                                        {milestone.expected_date && (
                                          <span className="text-ink3">
                                            {fmtDate(milestone.expected_date)}
                                          </span>
                                        )}
                                      </>
                                    )}
                                  </li>
                                )
                              })}
                              {antigen.records.length > 0 && (
                                <li className="pt-1 text-xs text-ink3">
                                  Recorded:{' '}
                                  {antigen.records
                                    .map((record) =>
                                      [
                                        record.vaccine_name,
                                        record.dose_label,
                                        record.administered_on
                                          ? fmtDate(record.administered_on)
                                          : null,
                                      ]
                                        .filter(Boolean)
                                        .join(' · '),
                                    )
                                    .join('; ')}
                                </li>
                              )}
                            </ul>
                          )}
                        </li>
                      )
                    })}
                  </ul>
                </div>
              )}

              {/* Add a dose */}
              <form
                ref={immFormRef}
                onSubmit={(e) => {
                  e.preventDefault()
                  void saveImmunization(immForm, null)
                }}
                className="mt-5 grid gap-3 border-t border-line pt-4 sm:grid-cols-4"
              >
                <div className="sm:col-span-2">
                  <label className={labelCls} htmlFor="cp-imm-name">
                    Vaccine *
                  </label>
                  <input
                    id="cp-imm-name"
                    className="kd-input"
                    list="cp-vaccine-suggestions"
                    value={immForm.vaccine_name}
                    onChange={(e) => setImmForm({ ...immForm, vaccine_name: e.target.value })}
                    placeholder="e.g. Hexaxim (DTaP-IPV-Hib-HepB)"
                    required
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-imm-brand">
                    Brand
                  </label>
                  <input
                    id="cp-imm-brand"
                    className="kd-input"
                    value={immForm.brand_name}
                    onChange={(e) => setImmForm({ ...immForm, brand_name: e.target.value })}
                    placeholder="Hexaxim"
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-imm-dose">
                    Dose
                  </label>
                  <input
                    id="cp-imm-dose"
                    className="kd-input"
                    list="cp-dose-suggestions"
                    value={immForm.dose_label}
                    onChange={(e) => setImmForm({ ...immForm, dose_label: e.target.value })}
                    placeholder="Dose 1 / Booster 1 / Annual"
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-imm-given">
                    Date given
                  </label>
                  <input
                    id="cp-imm-given"
                    type="date"
                    className="kd-input"
                    value={immForm.administered_on}
                    onChange={(e) =>
                      setImmForm({ ...immForm, administered_on: e.target.value })
                    }
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-imm-due">
                    Next due
                  </label>
                  <input
                    id="cp-imm-due"
                    type="date"
                    className="kd-input"
                    value={immForm.due_on}
                    onChange={(e) => setImmForm({ ...immForm, due_on: e.target.value })}
                  />
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-imm-status">
                    Status
                  </label>
                  <select
                    id="cp-imm-status"
                    className="kd-input"
                    value={immForm.status}
                    onChange={(e) =>
                      setImmForm({ ...immForm, status: e.target.value as ImmunizationStatus })
                    }
                  >
                    {IMM_STATUS_OPTIONS.map((option) => (
                      <option key={option.value} value={option.value}>
                        {option.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className={labelCls} htmlFor="cp-imm-lot">
                    Lot / batch
                  </label>
                  <input
                    id="cp-imm-lot"
                    className="kd-input"
                    value={immForm.lot_number}
                    onChange={(e) => setImmForm({ ...immForm, lot_number: e.target.value })}
                    placeholder="e.g. A1B2C3"
                  />
                </div>
                <div className="sm:col-span-2">
                  <label className={labelCls} htmlFor="cp-imm-provider">
                    Clinic / provider
                  </label>
                  <input
                    id="cp-imm-provider"
                    className="kd-input"
                    value={immForm.provider_org}
                    onChange={(e) => setImmForm({ ...immForm, provider_org: e.target.value })}
                    placeholder="e.g. Apollo Cradle"
                  />
                </div>
                <div className="sm:col-span-2">
                  <label className={labelCls} htmlFor="cp-imm-notes">
                    Notes
                  </label>
                  <input
                    id="cp-imm-notes"
                    className="kd-input"
                    value={immForm.notes}
                    onChange={(e) => setImmForm({ ...immForm, notes: e.target.value })}
                    placeholder="Site, reaction, anything worth remembering"
                  />
                </div>
                <div className="flex items-end">
                  <button
                    type="submit"
                    className="kd-btn kd-btn-primary w-full"
                    disabled={!immForm.vaccine_name.trim() || busy === 'imm-add'}
                  >
                    {busy === 'imm-add' ? (
                      <Loader2 size={14} className="animate-spin" />
                    ) : (
                      <Plus size={14} />
                    )}
                    Add dose
                  </button>
                </div>
              </form>

              {immError && (
                <p
                  role="alert"
                  className="kd-badge kd-badge-bad mt-3 w-full justify-center whitespace-normal py-2"
                >
                  {immError}
                </p>
              )}

              {/* Recorded doses */}
              {immunizations.length === 0 ? (
                <Empty text="No vaccination doses recorded yet." />
              ) : (
                <ul className="mt-4 divide-y divide-line">
                  {immunizations.map((row) => {
                    const rowBusy = busy === `imm-${row.id}`
                    const editing = editingImm === row.id
                    return (
                      <li
                        key={row.id}
                        ref={(el) => {
                          if (el) rowRefs.current.set(`vaccinations-${row.id}`, el)
                          else rowRefs.current.delete(`vaccinations-${row.id}`)
                        }}
                        className={`py-3${
                          highlightItemId === row.id ? ' rounded-lg ring-2 ring-sage/50' : ''
                        }`}
                      >
                        {editing ? (
                          <div className="grid gap-2 sm:grid-cols-4">
                            <input
                              className="kd-input sm:col-span-2"
                              list="cp-vaccine-suggestions"
                              value={immDraft.vaccine_name}
                              onChange={(e) =>
                                setImmDraft({ ...immDraft, vaccine_name: e.target.value })
                              }
                              aria-label="Vaccine name"
                            />
                            <input
                              className="kd-input"
                              value={immDraft.brand_name}
                              onChange={(e) =>
                                setImmDraft({ ...immDraft, brand_name: e.target.value })
                              }
                              aria-label="Brand"
                              placeholder="Brand"
                            />
                            <input
                              className="kd-input"
                              list="cp-dose-suggestions"
                              value={immDraft.dose_label}
                              onChange={(e) =>
                                setImmDraft({ ...immDraft, dose_label: e.target.value })
                              }
                              aria-label="Dose"
                              placeholder="Dose"
                            />
                            <input
                              className="kd-input"
                              type="date"
                              value={immDraft.administered_on}
                              onChange={(e) =>
                                setImmDraft({ ...immDraft, administered_on: e.target.value })
                              }
                              aria-label="Date given"
                            />
                            <input
                              className="kd-input"
                              type="date"
                              value={immDraft.due_on}
                              onChange={(e) =>
                                setImmDraft({ ...immDraft, due_on: e.target.value })
                              }
                              aria-label="Next due date"
                            />
                            <select
                              className="kd-input"
                              value={immDraft.status}
                              onChange={(e) =>
                                setImmDraft({
                                  ...immDraft,
                                  status: e.target.value as ImmunizationStatus,
                                })
                              }
                              aria-label="Status"
                            >
                              {IMM_STATUS_OPTIONS.map((option) => (
                                <option key={option.value} value={option.value}>
                                  {option.label}
                                </option>
                              ))}
                            </select>
                            <input
                              className="kd-input"
                              value={immDraft.lot_number}
                              onChange={(e) =>
                                setImmDraft({ ...immDraft, lot_number: e.target.value })
                              }
                              aria-label="Lot / batch"
                              placeholder="Lot / batch"
                            />
                            <input
                              className="kd-input"
                              value={immDraft.provider_org}
                              onChange={(e) =>
                                setImmDraft({ ...immDraft, provider_org: e.target.value })
                              }
                              aria-label="Clinic / provider"
                              placeholder="Clinic / provider"
                            />
                            <input
                              className="kd-input"
                              value={immDraft.notes}
                              onChange={(e) =>
                                setImmDraft({ ...immDraft, notes: e.target.value })
                              }
                              aria-label="Notes"
                              placeholder="Notes"
                            />
                            <div className="flex items-center gap-2">
                              <button
                                className="kd-btn kd-btn-primary px-3 py-1 text-xs"
                                disabled={!immDraft.vaccine_name.trim() || rowBusy}
                                onClick={() => void saveImmunization(immDraft, row.id)}
                              >
                                {rowBusy && <Loader2 size={13} className="animate-spin" />}
                                Save
                              </button>
                              <button
                                className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                                onClick={() => setEditingImm(null)}
                              >
                                Cancel
                              </button>
                            </div>
                          </div>
                        ) : (
                          <div className="flex flex-wrap items-start justify-between gap-3">
                            <div>
                              <p className="text-sm font-medium">
                                {row.vaccine_name}
                                {row.brand_name ? ` · ${row.brand_name}` : ''}
                                {row.dose_label ? ` · ${row.dose_label}` : ''}
                              </p>
                              <p className="text-xs text-ink3">
                                {row.administered_on
                                  ? `Given ${fmtDate(row.administered_on)}`
                                  : 'Not given yet'}
                                {row.due_on ? ` · next due ${fmtDate(row.due_on)}` : ''}
                                {row.provider_org ? ` · ${row.provider_org}` : ''}
                                {row.lot_number ? ` · lot ${row.lot_number}` : ''}
                              </p>
                              {row.notes && (
                                <p className="mt-0.5 text-xs text-ink2">{row.notes}</p>
                              )}
                              <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                                <span
                                  className={`kd-badge ${IMM_STATUS_BADGE[row.status] ?? 'kd-badge-neutral'}`}
                                >
                                  {IMM_STATUS_OPTIONS.find((o) => o.value === row.status)?.label ??
                                    row.status}
                                </span>
                                {row.antigens.map((antigen) => (
                                  <span key={antigen} className="kd-badge kd-badge-neutral">
                                    {ANTIGEN_LABEL[antigen] ?? antigen.toUpperCase()}
                                  </span>
                                ))}
                                {outsideSchedule.has(row.id) && (
                                  <span className="kd-badge kd-badge-neutral">
                                    Outside this schedule
                                  </span>
                                )}
                                {!row.verified && <NeedsReviewBadge />}
                              </div>
                            </div>
                            <div className="flex flex-wrap items-center gap-1.5">
                              {row.document_id && onOpenDoc && (
                                <button
                                  className="kd-btn kd-btn-ghost px-3 py-1 text-xs"
                                  onClick={() => onOpenDoc(row.document_id as string)}
                                >
                                  Source report
                                </button>
                              )}
                              <button
                                className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                                onClick={() => startEditImmunization(row)}
                                aria-label={`Edit ${row.vaccine_name}`}
                              >
                                <Pencil size={13} />
                              </button>
                              <button
                                className="kd-btn kd-btn-ghost px-2 py-1 text-xs"
                                disabled={rowBusy}
                                onClick={() => void mutateImmunization(row, 'delete')}
                                aria-label={`Delete ${row.vaccine_name}`}
                              >
                                <Trash2 size={13} />
                              </button>
                            </div>
                          </div>
                        )}
                      </li>
                    )
                  })}
                </ul>
              )}
            </section>
          )}
        </>
      )}
    </div>
  )
}
