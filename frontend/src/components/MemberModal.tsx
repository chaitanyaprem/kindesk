import { useEffect, useState, type FormEvent } from 'react'
import { AlertTriangle, Loader2, Trash2, X } from 'lucide-react'
import type { Member } from '../types'
import { ApiError, createMember, deleteMember, patchMember } from '../lib/api'
import { AVATAR_PALETTE, parseList } from '../lib/format'

interface Props {
  /** Null = add mode; otherwise edit mode for this member. */
  member: Member | null
  onClose: () => void
  onSaved: (member: Member) => void
  onDeleted: (memberId: string) => void
}

const SEX_OPTIONS = ['unspecified', 'female', 'male', 'other'] as const

const BLOOD_GROUPS = ['O+', 'A+', 'B+', 'AB+', 'O-', 'A-', 'B-', 'AB-'] as const

const CURRENT_YEAR = new Date().getFullYear()

export function MemberModal({ member, onClose, onSaved, onDeleted }: Props) {
  const [name, setName] = useState(member?.name ?? '')
  const [formerNames, setFormerNames] = useState((member?.former_names ?? []).join(', '))
  const [keepPreviousName, setKeepPreviousName] = useState(true)
  const [relationship, setRelationship] = useState(member?.relationship ?? '')
  const [birthYear, setBirthYear] = useState(member?.birth_year?.toString() ?? '')
  const [bloodGroup, setBloodGroup] = useState(member?.blood_group ?? '')
  const [dateOfBirth, setDateOfBirth] = useState(member?.date_of_birth ?? '')
  const [sex, setSex] = useState(member?.sex_at_birth ?? 'unspecified')
  const [avatarColor, setAvatarColor] = useState(member?.avatar_color ?? AVATAR_PALETTE[0])
  const [medications, setMedications] = useState((member?.medications ?? []).join(', '))
  const [allergies, setAllergies] = useState((member?.allergies ?? []).join(', '))
  const [conditions, setConditions] = useState((member?.conditions ?? []).join(', '))
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // Destructive delete flow
  const [confirmingDelete, setConfirmingDelete] = useState(false)
  const [deleting, setDeleting] = useState(false)

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  // Strict birth-year validation: empty is fine; otherwise an integer 1900..this year.
  const birthYearTrimmed = birthYear.trim()
  const birthYearError =
    birthYearTrimmed !== '' &&
    (!/^\d+$/.test(birthYearTrimmed) ||
      Number(birthYearTrimmed) < 1900 ||
      Number(birthYearTrimmed) > CURRENT_YEAR)
      ? `Birth year must be a whole year between 1900 and ${CURRENT_YEAR}.`
      : null

  const nameChanged = Boolean(
    member &&
      name.trim() &&
      name.trim().toLowerCase() !== member.name.trim().toLowerCase(),
  )
  const previousAlreadyListed = Boolean(
    member &&
      parseList(formerNames).some(
        (n) => n.trim().toLowerCase() === member.name.trim().toLowerCase(),
      ),
  )

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    if (!name.trim() || saving || birthYearError) return
    setSaving(true)
    setError(null)
    const payload = {
      name: name.trim(),
      former_names: parseList(formerNames),
      ...(member && nameChanged && keepPreviousName && !previousAlreadyListed
        ? { keep_previous_name: true }
        : {}),
      relationship: relationship.trim() || null,
      birth_year: birthYear.trim() ? Number(birthYear.trim()) : null,
      blood_group: bloodGroup.trim() || null,
      date_of_birth: dateOfBirth.trim() || null,
      sex_at_birth: sex,
      avatar_color: avatarColor,
      medications: parseList(medications),
      allergies: parseList(allergies),
      conditions: parseList(conditions),
    }
    try {
      const saved = member
        ? await patchMember(member.id, payload)
        : await createMember(payload)
      onSaved(saved)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Save failed. Please try again.')
    } finally {
      setSaving(false)
    }
  }

  async function onDelete() {
    if (!member || deleting) return
    setDeleting(true)
    setError(null)
    try {
      await deleteMember(member.id)
      onDeleted(member.id)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Delete failed.')
      setDeleting(false)
    }
  }

  const inputCls = 'kd-input'
  const labelCls = 'mb-1 block text-xs font-medium text-ink2'

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/55 p-4 backdrop-blur-sm sm:p-8"
      role="dialog"
      aria-modal="true"
      aria-label={member ? 'Edit family member' : 'Add family member'}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className="kd-card w-full max-w-lg p-6 shadow-2xl">
        <div className="flex items-center justify-between">
          <h1 className="font-serif text-2xl tracking-tight">
            {member ? 'Edit family member' : 'Add family member'}
          </h1>
          <button className="kd-btn kd-btn-ghost px-2.5" onClick={onClose} aria-label="Close">
            <X size={17} />
          </button>
        </div>

        <form onSubmit={onSubmit} className="mt-5 space-y-4">
          <div>
            <label className={labelCls} htmlFor="mm-name">Full name *</label>
            <input
              id="mm-name"
              className={inputCls}
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="e.g. Aarav Verma"
              required
              autoFocus
            />
            {member && nameChanged && !previousAlreadyListed && (
              <label className="mt-2 flex cursor-pointer items-start gap-2 rounded-lg border border-line bg-raised/60 px-3 py-2 text-xs text-ink2">
                <input
                  type="checkbox"
                  className="mt-0.5 accent-[var(--kd-sage)]"
                  checked={keepPreviousName}
                  onChange={(e) => setKeepPreviousName(e.target.checked)}
                />
                <span>
                  Keep <strong>{member.name}</strong> as a previous name so older reports under
                  that name stay matched to this profile.
                </span>
              </label>
            )}
          </div>

          <div>
            <label className={labelCls} htmlFor="mm-former-names">
              Previous / other names{' '}
              <span className="font-normal text-ink3">(optional · comma or newline separated)</span>
            </label>
            <input
              id="mm-former-names"
              className={inputCls}
              value={formerNames}
              onChange={(e) => setFormerNames(e.target.value)}
              placeholder="e.g. previous legal name, maiden name, or lab spelling"
            />
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className={labelCls} htmlFor="mm-rel">Relationship</label>
              <input
                id="mm-rel"
                className={inputCls}
                value={relationship}
                onChange={(e) => setRelationship(e.target.value)}
                placeholder="e.g. Husband, Daughter"
              />
            </div>
            <div>
              <label className={labelCls} htmlFor="mm-birth">Birth year</label>
              <input
                id="mm-birth"
                className={inputCls}
                value={birthYear}
                onChange={(e) => setBirthYear(e.target.value.replace(/[^0-9]/g, ''))}
                placeholder="e.g. 1988"
                inputMode="numeric"
                aria-invalid={birthYearError ? true : undefined}
              />
              {birthYearError && (
                <p role="alert" className="mt-1 text-[11px]" style={{ color: 'var(--kd-bad)' }}>
                  {birthYearError}
                </p>
              )}
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className={labelCls} htmlFor="mm-blood">Blood group</label>
              <input
                id="mm-blood"
                className={inputCls}
                list="mm-blood-groups"
                value={bloodGroup}
                onChange={(e) => setBloodGroup(e.target.value)}
                placeholder="e.g. O+"
              />
              <datalist id="mm-blood-groups">
                {BLOOD_GROUPS.map((group) => (
                  <option key={group} value={group} />
                ))}
              </datalist>
            </div>
            <div>
              <label className={labelCls} htmlFor="mm-dob">Date of birth</label>
              <input
                id="mm-dob"
                type="date"
                className={inputCls}
                value={dateOfBirth}
                onChange={(e) => setDateOfBirth(e.target.value)}
              />
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className={labelCls} htmlFor="mm-sex">Sex at birth</label>
              <select
                id="mm-sex"
                className={inputCls}
                value={sex}
                onChange={(e) => setSex(e.target.value)}
              >
                {SEX_OPTIONS.map((o) => (
                  <option key={o} value={o}>
                    {o.charAt(0).toUpperCase() + o.slice(1)}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <span className={labelCls}>Avatar color</span>
              <div className="flex flex-wrap gap-1.5 pt-1">
                {AVATAR_PALETTE.map((c) => (
                  <button
                    key={c}
                    type="button"
                    className={`h-7 w-7 rounded-full border-2 transition ${
                      avatarColor === c ? 'border-ink scale-110' : 'border-transparent'
                    }`}
                    style={{ backgroundColor: c }}
                    onClick={() => setAvatarColor(c)}
                    aria-label={`Avatar color ${c}`}
                    aria-pressed={avatarColor === c}
                  />
                ))}
              </div>
            </div>
          </div>

          <div>
            <label className={labelCls} htmlFor="mm-meds">
              Medications <span className="font-normal text-ink3">(comma or newline separated)</span>
            </label>
            <textarea
              id="mm-meds"
              className={`${inputCls} min-h-16 resize-y`}
              value={medications}
              onChange={(e) => setMedications(e.target.value)}
              placeholder="Thyronorm 50mcg, Telma 40"
            />
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className={labelCls} htmlFor="mm-allergies">Allergies</label>
              <textarea
                id="mm-allergies"
                className={`${inputCls} min-h-14 resize-y`}
                value={allergies}
                onChange={(e) => setAllergies(e.target.value)}
                placeholder="Penicillin, peanuts"
              />
            </div>
            <div>
              <label className={labelCls} htmlFor="mm-conditions">Conditions</label>
              <textarea
                id="mm-conditions"
                className={`${inputCls} min-h-14 resize-y`}
                value={conditions}
                onChange={(e) => setConditions(e.target.value)}
                placeholder="Hypothyroidism, Vitamin D deficiency"
              />
            </div>
          </div>

          {error && (
            <p role="alert" className="kd-badge kd-badge-bad w-full justify-center whitespace-normal py-2">
              {error}
            </p>
          )}

          <div className="flex items-center justify-end gap-2 border-t border-line pt-4">
            <button type="button" className="kd-btn kd-btn-ghost" onClick={onClose}>
              Cancel
            </button>
            <button type="submit" className="kd-btn kd-btn-primary" disabled={!name.trim() || saving}>
              {saving && <Loader2 size={14} className="animate-spin" />}
              {member ? 'Save changes' : 'Add member'}
            </button>
          </div>
        </form>

        {/* Danger zone — edit mode only */}
        {member && (
          <div className="mt-5 rounded-xl border border-[var(--kd-bad-border)] p-4">
            {confirmingDelete ? (
              <div>
                <p className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--kd-bad)' }}>
                  <AlertTriangle size={15} /> Purge {member.name.split(/\s+/)[0]}&apos;s entire vault footprint?
                </p>
                <p className="mt-1.5 text-xs leading-relaxed text-ink2">
                  This permanently deletes every document, page render, biomarker, chat message,
                  and ingestion job for this member, removes all files under{' '}
                  <span className="font-mono">data/files/&lt;member&gt;/</span> in the local vault, and
                  truncates the SQLite WAL. This cannot be undone.
                </p>
                <div className="mt-3 flex gap-2">
                  <button
                    className="kd-btn kd-btn-danger px-3 py-1.5 text-xs"
                    disabled={deleting}
                    onClick={() => void onDelete()}
                  >
                    {deleting ? <Loader2 size={13} className="animate-spin" /> : <Trash2 size={13} />}
                    Yes, delete member &amp; purge vault files
                  </button>
                  <button
                    className="kd-btn kd-btn-ghost px-3 py-1.5 text-xs"
                    onClick={() => setConfirmingDelete(false)}
                    disabled={deleting}
                  >
                    Keep member
                  </button>
                </div>
              </div>
            ) : (
              <button
                className="inline-flex items-center gap-2 text-xs font-medium"
                style={{ color: 'var(--kd-bad)' }}
                onClick={() => setConfirmingDelete(true)}
              >
                <Trash2 size={13} /> Delete Member &amp; Purge Vault Files…
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
