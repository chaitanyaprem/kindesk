import { useEffect, useState } from 'react'
import { ArrowLeft, Loader2, Printer } from 'lucide-react'
import type { DoctorBrief, KeyMarker } from '../types'
import { getBrief } from '../lib/api'
import { fmtDate, fmtNum } from '../lib/format'
import { Crest } from './Crest'

interface Props {
  memberId: string
  onBack: () => void
}

/** Light-paper status pill colors — fixed regardless of app theme. */
const PAPER_STATUS: Record<string, { text: string; bg: string }> = {
  normal: { text: '#2D6A5B', bg: 'rgba(45, 106, 91, 0.12)' },
  high: { text: '#915210', bg: 'rgba(145, 82, 16, 0.12)' },
  low: { text: '#A43F30', bg: 'rgba(164, 63, 48, 0.12)' },
}

/** Allergy severity pills on paper: severe coral, moderate amber, mild sage. */
const PAPER_SEVERITY: Record<string, { text: string; bg: string }> = {
  severe: { text: '#A43F30', bg: 'rgba(164, 63, 48, 0.12)' },
  moderate: { text: '#915210', bg: 'rgba(145, 82, 16, 0.12)' },
  mild: { text: '#2D6A5B', bg: 'rgba(45, 106, 91, 0.12)' },
}

function StatusPill({ status }: { status: string }) {
  const style = PAPER_STATUS[status] ?? { text: '#4E5652', bg: 'rgba(78, 86, 82, 0.10)' }
  const label =
    status === 'normal'
      ? 'Within lab range'
      : status === 'high'
        ? 'Above lab range'
        : status === 'low'
          ? 'Below lab range'
          : 'Not standardized'
  return (
    <span
      className="inline-block whitespace-nowrap rounded-full px-2 py-0.5 text-[11px] font-medium"
      style={{ color: style.text, backgroundColor: style.bg }}
    >
      {label}
    </span>
  )
}

function TrendRow({ marker }: { marker: KeyMarker }) {
  return (
    <tr className="border-b border-[#E5DFD5] last:border-0">
      <td className="py-1.5 pr-3 text-[13px] font-medium">{marker.display_name}</td>
      <td className="py-1.5 pr-3 font-mono text-[13px]">
        {marker.latest_value != null ? (
          <>
            {marker.comparator ?? ''}
            {fmtNum(marker.latest_value)}
          </>
        ) : marker.latest_value_text ? (
          <>
            {marker.comparator ?? ''}
            {marker.latest_value_text}
          </>
        ) : (
          '—'
        )}
        {marker.unit ? ` ${marker.unit}` : ''}
        {marker.latest_date && (
          <span className="ml-1.5 font-sans text-[11px] text-[#6F7873]">
            ({fmtDate(marker.latest_date)})
          </span>
        )}
      </td>
      <td className="py-1.5 pr-3 text-[12px] text-[#4E5652]">
        {marker.previous_value !== null ? (
          <>
            <span className="font-mono">
              {fmtNum(marker.previous_value)}
              {marker.unit ? ` ${marker.unit}` : ''}
            </span>
            {marker.delta_text && <span className="ml-1.5">· {marker.delta_text}</span>}
          </>
        ) : (
          '—'
        )}
      </td>
      <td className="py-1.5">
        <StatusPill status={marker.status} />
      </td>
    </tr>
  )
}

export function PrintBriefView({ memberId, onBack }: Props) {
  const [brief, setBrief] = useState<DoctorBrief | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    // Fresh member → drop the previous brief/error before fetching.
    setBrief(null)
    setError(null)
    let cancelled = false
    getBrief(memberId)
      .then((b) => {
        if (!cancelled) setBrief(b)
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Failed to load brief.')
      })
    return () => {
      cancelled = true
    }
  }, [memberId])

  // Always crisp light paper — even when the app is in Dark Mode.
  return (
    <div
      data-theme="light"
      className="print:bg-white print:p-0 min-h-screen bg-[#EFECE6]"
      style={{ colorScheme: 'light', color: '#1C2320' }}
    >
      {/* Non-print toolbar */}
      <div className="no-print sticky top-0 z-10 border-b border-[#E5DFD5] bg-[#FAF8F4]/95 backdrop-blur">
        <div className="mx-auto flex max-w-4xl items-center justify-between gap-3 px-4 py-3">
          <button
            className="inline-flex items-center gap-2 rounded-full border border-[#E5DFD5] bg-white px-4 py-2 text-sm font-medium text-[#1C2320] hover:border-[#2D6A5B]"
            onClick={onBack}
          >
            <ArrowLeft size={15} /> Back to KinDesk
          </button>
          <button
            className="inline-flex items-center gap-2 rounded-full bg-[#2D6A5B] px-4 py-2 text-sm font-medium text-white hover:bg-[#235549] disabled:cursor-not-allowed disabled:opacity-50"
            disabled={!brief}
            onClick={() => window.print()}
          >
            <Printer size={15} /> Print / Save PDF
          </button>
        </div>
      </div>

      <div className="mx-auto max-w-4xl px-4 py-8 print:p-0">
        {!brief && !error && (
          <p className="flex items-center justify-center gap-2 py-20 text-sm text-[#6F7873]">
            <Loader2 size={16} className="animate-spin" /> Assembling your 1-page brief from the local vault…
          </p>
        )}
        {error && (
          <p className="kd-badge kd-badge-bad mx-auto w-fit py-2">{error}</p>
        )}

        {brief && (
          <article className="print-brief-sheet mx-auto rounded-lg border border-[#E5DFD5] bg-white p-10 shadow-sm print:p-0">
            {/* Header */}
            <header className="flex flex-wrap items-start justify-between gap-4 border-b-2 border-[#2D6A5B] pb-5">
              <div className="flex items-center gap-3">
                <Crest size={40} />
                <div>
                  <p className="text-[11px] font-semibold uppercase tracking-[0.2em] text-[#2D6A5B]">
                    KinDesk · 1-Page Doctor Visit Brief
                  </p>
                  <h1 className="mt-1 font-serif text-3xl leading-tight text-[#1C2320]">
                    {brief.member.name}
                  </h1>
                  {brief.member.former_names && brief.member.former_names.length > 0 && (
                    <p className="mt-0.5 text-xs text-[#6F7873]">
                      Formerly / also known as: {brief.member.former_names.join(', ')}
                    </p>
                  )}
                  <p className="mt-0.5 text-sm text-[#4E5652]">
                    {[
                      brief.member.relationship,
                      brief.member.age !== null ? `Age ${brief.member.age}` : null,
                      brief.member.sex_at_birth && brief.member.sex_at_birth !== 'unspecified'
                        ? brief.member.sex_at_birth
                        : null,
                      brief.member.date_of_birth
                        ? `DOB ${fmtDate(brief.member.date_of_birth)}`
                        : null,
                      brief.member.blood_group ? `Blood group ${brief.member.blood_group}` : null,
                    ]
                      .filter(Boolean)
                      .join(' · ') || 'Family member'}
                  </p>
                </div>
              </div>
              <div className="text-right text-[11px] leading-relaxed text-[#6F7873]">
                <p className="font-semibold text-[#2D6A5B]">Generated Locally</p>
                <p>{fmtDate(brief.generated_date)}</p>
                <p>Made with KinDesk on your own devices</p>
              </div>
            </header>

            {/* Medications / Allergies / Conditions strip */}
            <section
              className={`mt-5 grid gap-4 ${brief.conditions.length > 0 ? 'sm:grid-cols-3' : 'sm:grid-cols-2'}`}
            >
              <div className="rounded-lg border border-[#E5DFD5] p-3.5">
                <h2 className="text-[10px] font-bold uppercase tracking-[0.16em] text-[#2D6A5B]">
                  Active Medications
                </h2>
                {brief.medications_structured.length > 0 ? (
                  <ul className="mt-1.5 space-y-1 text-[13px]">
                    {brief.medications_structured.map((med) => (
                      <li key={med.id}>
                        <span className="font-medium">{med.name}</span>
                        {med.dose ? ` · ${med.dose}` : ''}
                        {med.frequency ? ` · ${med.frequency}` : ''}
                        {med.indication ? (
                          <span className="text-[#6F7873]"> — {med.indication}</span>
                        ) : null}
                        {med.active === 0 && (
                          <span className="ml-1.5 text-[11px] text-[#6F7873]">(stopped)</span>
                        )}
                        {med.verified === 0 && (
                          <span className="ml-1.5 text-[11px] text-[#915210]">(unverified)</span>
                        )}
                      </li>
                    ))}
                  </ul>
                ) : brief.active_medications.length > 0 ? (
                  <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-[13px]">
                    {brief.active_medications.map((m) => (
                      <li key={m}>{m}</li>
                    ))}
                  </ul>
                ) : (
                  <p className="mt-1.5 text-[13px] text-[#6F7873]">None recorded</p>
                )}
              </div>
              <div className="rounded-lg border border-[#E5DFD5] p-3.5">
                <h2 className="text-[10px] font-bold uppercase tracking-[0.16em] text-[#A43F30]">
                  Allergies
                </h2>
                {brief.allergies_structured.length > 0 ? (
                  <ul className="mt-1.5 space-y-1 text-[13px]">
                    {brief.allergies_structured.map((allergy) => {
                      const tone = PAPER_SEVERITY[allergy.severity] ?? {
                        text: '#4E5652',
                        bg: 'rgba(78, 86, 82, 0.10)',
                      }
                      return (
                        <li key={allergy.id}>
                          <span className="font-medium">{allergy.substance}</span>
                          {allergy.reaction ? (
                            <span className="text-[#4E5652]"> — {allergy.reaction}</span>
                          ) : null}
                          <span
                            className="ml-1.5 rounded-full px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide"
                            style={{ color: tone.text, backgroundColor: tone.bg }}
                          >
                            {allergy.severity}
                          </span>
                        </li>
                      )
                    })}
                  </ul>
                ) : brief.allergies.length > 0 ? (
                  <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-[13px]">
                    {brief.allergies.map((a) => (
                      <li key={a}>{a}</li>
                    ))}
                  </ul>
                ) : (
                  <p className="mt-1.5 text-[13px] text-[#6F7873]">None known</p>
                )}
              </div>
              {brief.conditions.length > 0 && (
                <div className="rounded-lg border border-[#E5DFD5] p-3.5">
                  <h2 className="text-[10px] font-bold uppercase tracking-[0.16em] text-[#915210]">
                    Conditions
                  </h2>
                  <ul className="mt-1.5 list-disc space-y-0.5 pl-4 text-[13px]">
                    {brief.conditions.map((c) => (
                      <li key={c}>{c}</li>
                    ))}
                  </ul>
                </div>
              )}
            </section>

            {/* Vaccinations (Phase C) */}
            {((brief.immunizations?.length ?? 0) > 0 || brief.vaccination_status) && (
              <section className="mt-6">
                <h2 className="text-[11px] font-bold uppercase tracking-[0.16em] text-[#1C2320]">
                  Vaccinations
                </h2>

                {brief.vaccination_status && (
                  <div className="mt-2 flex flex-wrap items-center gap-1.5">
                    <span className="text-[12px] text-[#4E5652]">
                      {brief.vaccination_status.schedule_label}
                    </span>
                    {brief.vaccination_status.counts.overdue > 0 && (
                      <span
                        className="rounded-full px-2 py-0.5 text-[11px] font-semibold"
                        style={{ color: '#A43F30', backgroundColor: 'rgba(164, 63, 48, 0.12)' }}
                      >
                        {brief.vaccination_status.counts.overdue} overdue
                      </span>
                    )}
                    {brief.vaccination_status.counts.due +
                      brief.vaccination_status.counts.due_soon >
                      0 && (
                      <span
                        className="rounded-full px-2 py-0.5 text-[11px] font-semibold"
                        style={{ color: '#915210', backgroundColor: 'rgba(145, 82, 16, 0.12)' }}
                      >
                        {brief.vaccination_status.counts.due +
                          brief.vaccination_status.counts.due_soon}{' '}
                        due soon
                      </span>
                    )}
                    {brief.vaccination_status.counts.up_to_date > 0 && (
                      <span
                        className="rounded-full px-2 py-0.5 text-[11px] font-semibold"
                        style={{ color: '#2D6A5B', backgroundColor: 'rgba(45, 106, 91, 0.12)' }}
                      >
                        {brief.vaccination_status.counts.up_to_date} up to date
                      </span>
                    )}
                  </div>
                )}

                {brief.vaccination_status && brief.vaccination_status.next_due.length > 0 && (
                  <ul className="mt-2 space-y-0.5 text-[12px] text-[#4E5652]">
                    {brief.vaccination_status.next_due.slice(0, 3).map((milestone) => (
                      <li key={`${milestone.antigen}-${milestone.dose_label}`}>
                        <span className="font-medium text-[#1C2320]">{milestone.label}</span> ·{' '}
                        {milestone.dose_label} · {milestone.age_label}
                        {milestone.expected_date ? ` · ${fmtDate(milestone.expected_date)}` : ''}
                      </li>
                    ))}
                  </ul>
                )}

                {(brief.immunizations?.length ?? 0) > 0 ? (
                  <table className="mt-2 w-full border-collapse">
                    <thead>
                      <tr className="border-b border-[#1C2320]/20 text-left text-[10px] uppercase tracking-wide text-[#6F7873]">
                        <th className="py-1.5 pr-3 font-semibold">Vaccine</th>
                        <th className="py-1.5 pr-3 font-semibold">Dose</th>
                        <th className="py-1.5 pr-3 font-semibold">Given</th>
                        <th className="py-1.5 font-semibold">Lot / Clinic</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(brief.immunizations ?? []).map((row) => (
                        <tr key={row.id} className="border-b border-[#E5DFD5] last:border-0">
                          <td className="py-1.5 pr-3 text-[13px] font-medium">
                            {row.vaccine_name}
                            {row.brand_name ? (
                              <span className="font-normal text-[#4E5652]"> · {row.brand_name}</span>
                            ) : null}
                          </td>
                          <td className="py-1.5 pr-3 text-[13px] text-[#4E5652]">
                            {row.dose_label ?? '—'}
                          </td>
                          <td className="py-1.5 pr-3 text-[13px] text-[#4E5652]">
                            {row.administered_on ? fmtDate(row.administered_on) : '—'}
                          </td>
                          <td className="py-1.5 text-[12px] text-[#4E5652]">
                            {[row.lot_number, row.provider_org].filter(Boolean).join(' · ') || '—'}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                ) : (
                  <p className="mt-2 text-[13px] text-[#6F7873]">
                    No verified vaccination doses recorded yet.
                  </p>
                )}
              </section>
            )}

            {/* Biomarker trends */}
            <section className="mt-6">
              <h2 className="text-[11px] font-bold uppercase tracking-[0.16em] text-[#1C2320]">
                Key Biomarker Trends &amp; Deltas
              </h2>
              {brief.biomarker_trends.length > 0 ? (
                <table className="mt-2 w-full border-collapse">
                  <thead>
                    <tr className="border-b border-[#1C2320]/20 text-left text-[10px] uppercase tracking-wide text-[#6F7873]">
                      <th className="py-1.5 pr-3 font-semibold">Marker</th>
                      <th className="py-1.5 pr-3 font-semibold">Latest</th>
                      <th className="py-1.5 pr-3 font-semibold">Previous / Shift</th>
                      <th className="py-1.5 font-semibold">Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {brief.biomarker_trends.map((m) => (
                      <TrendRow key={`${m.canonical_key ?? m.display_name}-${m.latest_date ?? ''}`} marker={m} />
                    ))}
                  </tbody>
                </table>
              ) : (
                <p className="mt-2 text-[13px] text-[#6F7873]">No biomarker results recorded yet.</p>
              )}
            </section>

            {/* Recent imaging & reports */}
            <section className="mt-6">
              <h2 className="text-[11px] font-bold uppercase tracking-[0.16em] text-[#1C2320]">
                Recent Imaging &amp; Reports
              </h2>
              {brief.recent_imaging_and_reports.length > 0 ? (
                <div className="mt-2 grid gap-2.5 sm:grid-cols-2">
                  {brief.recent_imaging_and_reports.map((r) => (
                    <div key={r.id} className="rounded-lg border border-[#E5DFD5] p-3">
                      <p className="text-[13px] font-semibold leading-snug">
                        {r.title ?? 'Untitled document'}
                      </p>
                      <p className="mt-0.5 text-[11px] text-[#6F7873]">
                        {fmtDate(r.report_date ?? r.created_at)} · {r.modality ?? r.kind ?? 'document'}
                        {r.biomarker_count > 0 ? ` · ${r.biomarker_count} markers` : ''}
                      </p>
                      {r.summary && (
                        <p className="mt-1 line-clamp-3 text-[12px] leading-relaxed text-[#4E5652]">
                          {r.summary}
                        </p>
                      )}
                    </div>
                  ))}
                </div>
              ) : (
                <p className="mt-2 text-[13px] text-[#6F7873]">No reports or scans saved yet.</p>
              )}
            </section>

            {/* Questions */}
            <section className="mt-6">
              <h2 className="text-[11px] font-bold uppercase tracking-[0.16em] text-[#1C2320]">
                Questions to Discuss at This Visit
              </h2>
              {brief.questions_to_discuss.length > 0 ? (
                <ol className="mt-2 list-decimal space-y-1.5 pl-5 text-[13px] leading-relaxed">
                  {brief.questions_to_discuss.map((q) => (
                    <li key={q}>{q}</li>
                  ))}
                </ol>
              ) : (
                <p className="mt-2 text-[13px] text-[#6F7873]">
                  Upload lab reports and questions will be auto-prepared here.
                </p>
              )}
            </section>

            {/* HAI-DEF footer */}
            <footer className="mt-7 border-t border-[#E5DFD5] pt-4">
              <p className="text-[11px] leading-relaxed text-[#6F7873]">{brief.hai_def_notice}</p>
            </footer>
          </article>
        )}
      </div>
    </div>
  )
}
