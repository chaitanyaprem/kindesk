import { useEffect, useState, type FormEvent } from 'react'
import {
  ArrowRight,
  Check,
  Copy,
  FileText,
  Image as ImageIcon,
  Loader2,
  Pencil,
  Printer,
  SendHorizontal,
  Sparkles,
  Stethoscope,
  Syringe,
  Upload,
} from 'lucide-react'
import type {
  KeyMarker,
  Member,
  MemberOverview,
  SystemStatus,
  VaccinationStatusResponse,
  VaccineAntigenState,
} from '../types'
import { ApiError, getVaccinationStatus, listDocuments, resetDemoFamily } from '../lib/api'
import { avatarColor, copyText, fmtDate, fmtNum, monogram, statusMeta } from '../lib/format'

interface Props {
  member: Member | null
  hasMembers: boolean
  overview: MemberOverview | null
  loading: boolean
  status: SystemStatus | null
  onEditProfile: () => void
  onQuickAsk: (question: string) => void
  onOpenUpload: (kind: 'lab_pdf' | 'scan') => void
  onOpenDoc: (docId: string) => void
  onOpenTimeline: () => void
  /** Jump straight to a parameter's trend chart (Lab Trends). */
  onOpenLabTrend?: (key: string) => void
  /** Jump to the Vaccinations tab of the clinical profile (Phase C). */
  onOpenVaccinations?: () => void
  onPrintBrief: () => void
  onAddMember: () => void
  onMembersChanged: () => void
}

const SUMMARIZE_QUESTION =
  'Please summarize my recent lab results and scans in plain English, so I am fully prepared for my next clinic visit.'

const VACCINE_STATE_LABEL: Record<VaccineAntigenState, string> = {
  up_to_date: 'Up to date',
  due: 'Due',
  due_soon: 'Due soon',
  overdue: 'Overdue',
  upcoming: 'Upcoming',
  past_window: 'Past window',
  unknown: 'Unknown',
}

const VACCINE_STATE_BADGE: Record<VaccineAntigenState, string> = {
  up_to_date: 'kd-badge-ok',
  due: 'kd-badge-warn',
  due_soon: 'kd-badge-warn',
  overdue: 'kd-badge-bad',
  upcoming: 'kd-badge-neutral',
  past_window: 'kd-badge-neutral',
  unknown: 'kd-badge-neutral',
}

// ---------------------------------------------------------------------------
// Mini sparkline (crisp inline SVG, themed via currentColor)
// ---------------------------------------------------------------------------

function Sparkline({ points, tone }: { points: { value: number | null }[]; tone: string }) {
  const vals = points.map((p) => p.value).filter((v): v is number => v !== null)
  if (vals.length < 2) return <div className="h-7 w-24" aria-hidden="true" />
  const w = 96
  const h = 28
  const min = Math.min(...vals)
  const max = Math.max(...vals)
  const span = max - min || 1
  const coords = vals.map((v, i) => {
    const x = (i / (vals.length - 1)) * (w - 6) + 3
    const y = h - 4 - ((v - min) / span) * (h - 8)
    return `${x.toFixed(1)},${y.toFixed(1)}`
  })
  const last = coords[coords.length - 1].split(',')
  return (
    <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`} aria-hidden="true" className="shrink-0">
      <polyline
        points={coords.join(' ')}
        fill="none"
        stroke={tone}
        strokeWidth="1.8"
        strokeLinecap="round"
        strokeLinejoin="round"
        opacity="0.85"
      />
      <circle cx={last[0]} cy={last[1]} r="2.6" fill={tone} />
    </svg>
  )
}

// ---------------------------------------------------------------------------
// Key marker range-bar card
// ---------------------------------------------------------------------------

function MarkerCard({
  marker,
  onOpenTrend,
}: {
  marker: KeyMarker
  onOpenTrend?: (key: string) => void
}) {
  const meta = statusMeta(marker.status)
  // The trend endpoint matches on canonical_key, else display_name/raw_name.
  const trendKey = marker.canonical_key ?? marker.display_name
  const bar = marker.visual_bar
  const toneVar =
    meta.tone === 'ok'
      ? 'var(--kd-sage)'
      : meta.tone === 'warn'
        ? 'var(--kd-warn)'
        : meta.tone === 'bad'
          ? 'var(--kd-bad)'
          : 'var(--kd-ink3)'
  const healthyStart = bar.healthy_start_pct
  const healthyEnd = bar.healthy_end_pct
  // Hide the green healthy-range bar entirely when the range or the latest
  // value is unknown — never render a fake 0-100% healthy bar.
  const showHealthyRange =
    healthyStart !== null && healthyEnd !== null && marker.latest_value !== null
  const healthyWidth = showHealthyRange ? Math.max(0, healthyEnd - healthyStart) : 0

  return (
    <article
      className={`kd-card flex flex-col gap-3 p-4 transition ${
        onOpenTrend ? 'cursor-pointer hover:border-sage/30' : ''
      }`}
      role={onOpenTrend ? 'button' : undefined}
      tabIndex={onOpenTrend ? 0 : undefined}
      aria-label={onOpenTrend ? `Open the ${marker.display_name} trend chart` : undefined}
      onClick={onOpenTrend ? () => onOpenTrend(trendKey) : undefined}
      onKeyDown={
        onOpenTrend
          ? (e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault()
                onOpenTrend(trendKey)
              }
            }
          : undefined
      }
    >
      <div className="flex items-start justify-between gap-2">
        <h3 className="text-sm font-semibold leading-snug">{marker.display_name}</h3>
        <span className={`kd-badge ${meta.badgeClass}`}>{meta.label}</span>
      </div>

      <div className="flex items-baseline gap-1.5">
        {!marker.latest_value_text && marker.comparator && (
          <span className="font-mono text-2xl font-bold text-ink2">{marker.comparator}</span>
        )}
        <span className="font-mono text-3xl font-bold tracking-tight">
          {marker.latest_value_text ?? fmtNum(marker.latest_value)}
        </span>
        {marker.unit && <span className="text-sm text-ink2">{marker.unit}</span>}
        {marker.latest_date && (
          <span className="ml-auto text-xs text-ink3">{fmtDate(marker.latest_date)}</span>
        )}
      </div>

      {/* Horizontal range bar */}
      <div>
        <div className="relative h-2.5 w-full rounded-full bg-raised">
          {showHealthyRange && (
            <div
              className="absolute inset-y-0 rounded-full border"
              style={{
                left: `${healthyStart}%`,
                width: `${healthyWidth}%`,
                backgroundColor: 'color-mix(in srgb, var(--kd-sage) 18%, transparent)',
                borderColor: 'color-mix(in srgb, var(--kd-sage) 35%, transparent)',
              }}
              title="healthy range"
            />
          )}
          {bar.marker_pct !== null && (
            <span
              className="absolute top-1/2 h-3.5 w-3.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-canvas"
              style={{
                left: `${bar.marker_pct}%`,
                backgroundColor: toneVar,
                boxShadow: `0 0 8px 1px color-mix(in srgb, ${toneVar} 55%, transparent)`,
              }}
              aria-label={`latest value position ${bar.marker_pct}%`}
            />
          )}
        </div>
        <div className="mt-1 flex items-center justify-between font-mono text-[10px] text-ink3">
          <span>{fmtNum(bar.min)}</span>
          <span className="font-sans tracking-wide">healthy range</span>
          <span>{fmtNum(bar.max)}</span>
        </div>
      </div>

      <div className="mt-auto flex items-end justify-between gap-2 border-t border-line pt-2.5">
        <p className="text-xs text-ink2">
          {marker.delta_text ?? 'First recorded result'}
        </p>
        <span className="flex items-center gap-2">
          {onOpenTrend && (
            <span className="inline-flex items-center gap-1 text-xs font-medium text-sage">
              Trend <ArrowRight size={12} />
            </span>
          )}
          <Sparkline points={marker.sparkline} tone="var(--kd-sage)" />
        </span>
      </div>
    </article>
  )
}

// ---------------------------------------------------------------------------
// Empty state — no family members yet
// ---------------------------------------------------------------------------

function EmptyState({
  onLoadDemo,
  onAddMember,
}: {
  onLoadDemo: () => void
  onAddMember: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  return (
    <div className="kd-card mx-auto mt-10 max-w-xl p-8 text-center">
      <div
        className="mx-auto flex h-14 w-14 items-center justify-center rounded-full"
        style={{ backgroundColor: 'color-mix(in srgb, var(--kd-sage) 16%, transparent)' }}
      >
        <Sparkles size={26} className="text-sage" />
      </div>
      <h2 className="mt-4 font-serif text-2xl">Welcome to KinDesk</h2>
      <p className="mx-auto mt-2 max-w-md text-sm text-ink2">
        Your family's medical records stay 100% local — saved in your local vault with
        zero cloud uploads. Load the synthetic demo family to explore, or add your
        first real family member.
      </p>
      {error && (
        <p role="alert" className="kd-badge kd-badge-bad mx-auto mt-4 w-fit">
          {error}
        </p>
      )}
      <div className="mt-6 flex flex-wrap items-center justify-center gap-3">
        <button
          className="kd-btn kd-btn-primary"
          disabled={busy}
          onClick={async () => {
            setBusy(true)
            setError(null)
            try {
              await resetDemoFamily()
              onLoadDemo()
            } catch (err) {
              setError(err instanceof ApiError ? err.message : 'Demo seeding failed.')
            } finally {
              setBusy(false)
            }
          }}
        >
          {busy ? <Loader2 size={15} className="animate-spin" /> : <Sparkles size={15} />}
          Load Synthetic Demo Family (Aarav &amp; Priya)
        </button>
        <button className="kd-btn kd-btn-outline" onClick={onAddMember}>
          Add Family Member
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Main view
// ---------------------------------------------------------------------------

export function OverviewView(props: Props) {
  const {
    member,
    hasMembers,
    overview,
    loading,
    status,
    onEditProfile,
    onQuickAsk,
    onOpenUpload,
    onOpenDoc,
    onOpenTimeline,
    onOpenLabTrend,
    onOpenVaccinations,
    onPrintBrief,
    onAddMember,
    onMembersChanged,
  } = props

  const [quickAsk, setQuickAsk] = useState('')
  const [docCount, setDocCount] = useState<number | null>(null)
  const [copied, setCopied] = useState(false)
  const [vaccination, setVaccination] = useState<VaccinationStatusResponse | null>(null)
  const [vaccinationLoading, setVaccinationLoading] = useState(false)

  useEffect(() => {
    if (!member) return
    let cancelled = false
    listDocuments(member.id)
      .then((docs) => {
        if (!cancelled) setDocCount(docs.length)
      })
      .catch(() => {
        if (!cancelled) setDocCount(null)
      })
    return () => {
      cancelled = true
    }
  }, [member])

  // Vaccination status is optional chrome: a failure leaves the card hidden
  // rather than disturbing the rest of the Overview.
  useEffect(() => {
    if (!member) {
      setVaccination(null)
      return
    }
    let cancelled = false
    setVaccinationLoading(true)
    getVaccinationStatus(member.id)
      .then((res) => {
        if (!cancelled) setVaccination(res)
      })
      .catch(() => {
        if (!cancelled) setVaccination(null)
      })
      .finally(() => {
        if (!cancelled) setVaccinationLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [member])

  if (!hasMembers || !member) {
    return (
      <div className="mx-auto max-w-7xl px-4 pb-16 sm:px-6">
        <EmptyState onLoadDemo={onMembersChanged} onAddMember={onAddMember} />
      </div>
    )
  }

  const first = member.name.trim().split(/\s+/)[0]
  const age = member.birth_year ? new Date().getFullYear() - member.birth_year : null
  const questions = overview?.doctor_questions ?? []

  function submitQuickAsk(e: FormEvent) {
    e.preventDefault()
    const q = quickAsk.trim()
    if (!q) return
    setQuickAsk('')
    onQuickAsk(q)
  }

  return (
    <div className="mx-auto max-w-7xl space-y-6 px-4 pb-16 sm:px-6">
      {/* Eyebrow + profile edit */}
      <div className="flex flex-wrap items-center justify-between gap-2 pt-2">
        <p className="text-[11px] font-medium uppercase tracking-[0.18em] text-ink3">
          {first}
          {age !== null ? ` · ${age}` : ''} ·{' '}
          {docCount === null ? '—' : docCount} report{docCount === 1 ? '' : 's'} saved locally
          {member.former_names && member.former_names.length > 0 && (
            <span className="normal-case tracking-normal">
              {' '}
              · formerly {member.former_names.join(', ')}
            </span>
          )}
        </p>
        <button className="kd-btn kd-btn-ghost px-3 py-1.5 text-xs" onClick={onEditProfile}>
          <Pencil size={13} /> Edit profile
        </button>
      </div>

      {/* Hero */}
      <section>
        <div className="flex flex-wrap items-center gap-3">
          <span
            className="flex h-12 w-12 items-center justify-center rounded-full text-sm font-semibold text-white"
            style={{ backgroundColor: avatarColor(member.name, member.avatar_color) }}
          >
            {monogram(member.name)}
          </span>
          <h1 className="font-serif text-3xl leading-tight tracking-tight sm:text-4xl">
            {loading && !overview ? 'Reading your local vault…' : overview?.hero_headline ?? `${first}'s health vault`}
          </h1>
        </div>
        {status?.vault.path && (
          <p className="mt-3 inline-flex max-w-full items-center gap-2 rounded-full border border-line bg-card px-3 py-1 font-mono text-[11px] text-ink3">
            <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-sage" aria-hidden="true" />
            <span className="truncate">{status.vault.path}</span>
            <span className="shrink-0 text-sage">· 100% local</span>
          </p>
        )}
      </section>

      {/* Quick-ask bar */}
      <form onSubmit={submitQuickAsk} className="flex gap-2">
        <input
          className="kd-input flex-1 rounded-full px-5 py-3 text-[15px]"
          placeholder={`Ask about ${first}'s labs...`}
          value={quickAsk}
          onChange={(e) => setQuickAsk(e.target.value)}
          aria-label={`Ask about ${first}'s labs`}
        />
        <button type="submit" className="kd-btn kd-btn-primary px-5 py-3" disabled={!quickAsk.trim()}>
          <SendHorizontal size={16} /> Ask KinDesk
        </button>
      </form>

      {/* Action chips */}
      <div className="flex flex-wrap gap-2">
        <button className="kd-btn kd-btn-outline text-[13px]" onClick={() => onOpenUpload('lab_pdf')}>
          <Upload size={14} className="text-sage" /> Drop Lab PDF or Prescription
        </button>
        <button className="kd-btn kd-btn-outline text-[13px]" onClick={() => onOpenUpload('scan')}>
          <ImageIcon size={14} className="text-sage" /> Add X-Ray / ECG / Photo
        </button>
        <button className="kd-btn kd-btn-outline text-[13px]" onClick={() => onQuickAsk(SUMMARIZE_QUESTION)}>
          <Stethoscope size={14} className="text-sage" /> Summarize for next clinic visit
        </button>
      </div>

      {/* Key markers at a glance */}
      <section aria-labelledby="key-markers-heading">
        <h2 id="key-markers-heading" className="font-serif text-xl tracking-tight">
          Key markers at a glance
        </h2>
        {loading && !overview ? (
          <p className="mt-3 flex items-center gap-2 text-sm text-ink3">
            <Loader2 size={14} className="animate-spin" /> Loading local records…
          </p>
        ) : overview && overview.key_markers.length > 0 ? (
          <div className="mt-3 grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3">
            {overview.key_markers.map((m) => (
              <MarkerCard
                key={`${m.canonical_key ?? m.display_name}-${m.latest_date ?? ''}`}
                marker={m}
                onOpenTrend={onOpenLabTrend}
              />
            ))}
          </div>
        ) : (
          <p className="kd-card mt-3 p-5 text-sm text-ink2">
            No lab results saved yet for {first}. Drop a lab PDF or prescription above and
            MedGemma 2 will extract the biomarkers right here — entirely locally.
          </p>
        )}
      </section>

      {/* Vaccination Status */}
      {vaccination && (
        <section className="kd-card p-5" aria-labelledby="vaccination-heading">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2
              id="vaccination-heading"
              className="flex items-center gap-2 font-serif text-lg tracking-tight"
            >
              <Syringe size={17} className="text-sage" /> Vaccination Status
            </h2>
            {onOpenVaccinations && (
              <button
                className="inline-flex items-center gap-1 text-xs font-medium text-sage hover:underline"
                onClick={onOpenVaccinations}
              >
                View schedule <ArrowRight size={13} />
              </button>
            )}
          </div>

          <div className="mt-3 flex flex-wrap items-center gap-1.5">
            <span className="kd-badge kd-badge-ok">
              Up to date · {vaccination.counts.up_to_date}
            </span>
            {vaccination.counts.overdue > 0 && (
              <span className="kd-badge kd-badge-bad">
                {vaccination.counts.overdue} overdue
              </span>
            )}
            {vaccination.counts.due_soon + vaccination.counts.due > 0 && (
              <span className="kd-badge kd-badge-warn">
                {vaccination.counts.due_soon + vaccination.counts.due} due soon
              </span>
            )}
            {vaccination.counts.pending_review > 0 && (
              <span className="kd-badge kd-badge-warn">
                {vaccination.counts.pending_review} to review
              </span>
            )}
            <span className="text-xs text-ink3">{vaccination.schedule_label}</span>
          </div>

          {vaccination.next_due.length > 0 ? (
            <ul className="mt-3 divide-y divide-line">
              {vaccination.next_due.slice(0, 3).map((milestone) => (
                <li
                  key={`${milestone.antigen}-${milestone.dose_label}`}
                  className="flex flex-wrap items-center justify-between gap-2 py-2"
                >
                  <span className="min-w-0 text-sm">
                    <span className="font-medium">{milestone.label}</span>
                    <span className="text-ink2"> · {milestone.dose_label}</span>
                    <span className="text-ink3"> · {milestone.age_label}</span>
                  </span>
                  <span className="flex shrink-0 items-center gap-2">
                    {milestone.expected_date && (
                      <span className="text-xs text-ink3">{fmtDate(milestone.expected_date)}</span>
                    )}
                    <span className={`kd-badge ${VACCINE_STATE_BADGE[milestone.status]}`}>
                      {VACCINE_STATE_LABEL[milestone.status]}
                    </span>
                  </span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="mt-3 text-sm text-ink2">
              {vaccination.counts.total_recorded === 0
                ? `No vaccination doses recorded yet for ${first}.`
                : 'Nothing due right now — every scheduled dose is up to date.'}
            </p>
          )}
        </section>
      )}

      {vaccinationLoading && !vaccination && (
        <p className="flex items-center gap-2 text-xs text-ink3">
          <Loader2 size={13} className="animate-spin" /> Checking the vaccination schedule…
        </p>
      )}

      {/* Lower two columns */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {/* Recent Reports & Scans */}
        <section className="kd-card flex flex-col p-5" aria-labelledby="recent-heading">
          <div className="flex items-center justify-between gap-2">
            <h2 id="recent-heading" className="font-serif text-lg tracking-tight">
              Recent Reports &amp; Scans
            </h2>
            <button
              className="inline-flex items-center gap-1 text-xs font-medium text-sage hover:underline"
              onClick={onOpenTimeline}
            >
              Open timeline <ArrowRight size={13} />
            </button>
          </div>
          <ul className="mt-3 divide-y divide-line">
            {(overview?.recent_documents ?? []).map((doc) => {
              const isPdf = (doc.modality ?? '').toLowerCase() === 'pdf' || (doc.kind ?? '') !== 'scan'
              return (
                <li key={doc.id}>
                  <button
                    className="group flex w-full items-center gap-3 py-2.5 text-left"
                    onClick={() => onOpenDoc(doc.id)}
                  >
                    <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-raised text-ink2">
                      {isPdf ? <FileText size={16} /> : <ImageIcon size={16} />}
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm font-medium group-hover:text-sage">
                        {doc.title ?? 'Untitled document'}
                      </span>
                      <span className="block text-xs text-ink3">
                        {fmtDate(doc.report_date ?? doc.created_at)} ·{' '}
                        {doc.biomarker_count > 0
                          ? `${doc.biomarker_count} markers`
                          : doc.modality ?? doc.kind ?? 'document'}
                      </span>
                    </span>
                    <span className="inline-flex shrink-0 items-center gap-1 text-xs font-medium text-sage opacity-0 transition group-hover:opacity-100">
                      Open <ArrowRight size={12} />
                    </span>
                  </button>
                </li>
              )
            })}
            {overview && overview.recent_documents.length === 0 && (
              <li className="py-4 text-sm text-ink3">
                Nothing saved yet — drop your first lab PDF to begin.
              </li>
            )}
          </ul>
        </section>

        {/* Questions for the Doctor */}
        <section className="kd-card flex flex-col p-5" aria-labelledby="questions-heading">
          <div className="flex items-center justify-between gap-2">
            <h2 id="questions-heading" className="flex items-center gap-2 font-serif text-lg tracking-tight">
              Questions for the Doctor
              <span className="kd-badge kd-badge-ok">
                <Sparkles size={11} /> Auto-prepped
              </span>
            </h2>
            <button
              className="kd-btn kd-btn-ghost px-2.5 py-1 text-xs"
              onClick={async () => {
                if (await copyText(questions.map((q, i) => `${i + 1}. ${q}`).join('\n'))) {
                  setCopied(true)
                  window.setTimeout(() => setCopied(false), 2000)
                }
              }}
              disabled={questions.length === 0}
            >
              {copied ? <Check size={13} className="text-sage" /> : <Copy size={13} />}
              {copied ? 'Copied' : 'Copy'}
            </button>
          </div>
          <ol className="mt-3 flex-1 space-y-1">
            {questions.map((q, i) => (
              <li key={q}>
                <button
                  className="group flex w-full items-start gap-2.5 rounded-lg px-2 py-1.5 text-left text-sm text-ink2 hover:bg-raised hover:text-ink"
                  onClick={() => onQuickAsk(q)}
                  title="Ask KinDesk about this question"
                >
                  <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-raised font-mono text-[11px] text-sage">
                    {i + 1}
                  </span>
                  <span className="flex-1">{q}</span>
                  <ArrowRight size={13} className="mt-1 shrink-0 text-sage opacity-0 transition group-hover:opacity-100" />
                </button>
              </li>
            ))}
            {questions.length === 0 && (
              <li className="px-2 py-1.5 text-sm text-ink3">
                Upload a lab report and questions will be auto-prepped from your trends.
              </li>
            )}
          </ol>
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3">
            <span className="text-xs text-ink3">Ready to print or save as PDF</span>
            <button className="kd-btn kd-btn-primary px-4 py-2 text-[13px]" onClick={onPrintBrief}>
              <Printer size={14} /> Save 1-Page Brief
            </button>
          </div>
        </section>
      </div>
    </div>
  )
}
