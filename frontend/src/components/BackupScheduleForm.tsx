import { useEffect, useState, type FormEvent } from 'react'
import { Loader2 } from 'lucide-react'
import type { BackupFrequency, BackupSchedule, BackupStatus } from '../types'
import { ApiError, saveBackupSchedule } from '../lib/api'

interface Props {
  status: BackupStatus
  onStatus: (status: BackupStatus) => void
}

interface FormState {
  enabled: boolean
  frequency: BackupFrequency
  time: string
  weekday: number
  keep_daily: string
  keep_weekly: string
  keep_monthly: string
  alert_after_days: string
}

const WEEKDAYS = [
  'Monday',
  'Tuesday',
  'Wednesday',
  'Thursday',
  'Friday',
  'Saturday',
  'Sunday',
]

function fromSchedule(schedule: BackupSchedule): FormState {
  return {
    enabled: schedule.enabled,
    frequency: schedule.frequency,
    time: schedule.time,
    weekday: schedule.weekday,
    keep_daily: String(schedule.keep_daily),
    keep_weekly: String(schedule.keep_weekly),
    keep_monthly: String(schedule.keep_monthly),
    alert_after_days: String(schedule.alert_after_days),
  }
}

function toInt(value: string): number | null {
  if (!/^\d+$/.test(value.trim())) return null
  return Number(value.trim())
}

function messageOf(err: unknown, fallback: string): string {
  return err instanceof ApiError ? err.message : fallback
}

export function BackupScheduleForm({ status, onStatus }: Props) {
  const [form, setForm] = useState<FormState>(() => fromSchedule(status.schedule))
  const [dirty, setDirty] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [saved, setSaved] = useState(false)

  useEffect(() => {
    if (!dirty) setForm(fromSchedule(status.schedule))
  }, [status.schedule, dirty])

  function update<K extends keyof FormState>(key: K, value: FormState[K]) {
    setForm((prev) => ({ ...prev, [key]: value }))
    setDirty(true)
    setSaved(false)
    setError(null)
  }

  async function save(e: FormEvent) {
    e.preventDefault()
    const keepDaily = toInt(form.keep_daily)
    const keepWeekly = toInt(form.keep_weekly)
    const keepMonthly = toInt(form.keep_monthly)
    const alertDays = toInt(form.alert_after_days)
    if (keepDaily === null || keepWeekly === null || keepMonthly === null) {
      setError('Use whole numbers for how many backups to keep.')
      return
    }
    if (keepDaily === 0 && keepWeekly === 0 && keepMonthly === 0) {
      setError('Keep at least one daily, weekly or monthly backup.')
      return
    }
    if (keepDaily > 365 || keepWeekly > 260 || keepMonthly > 240) {
      setError('Too many backups to keep. Use fewer than 365 daily, 260 weekly or 240 monthly.')
      return
    }
    if (alertDays === null || alertDays < 1 || alertDays > 60) {
      setError('Warn after a whole number of days between 1 and 60.')
      return
    }
    setSaving(true)
    setError(null)
    setSaved(false)
    try {
      const next = await saveBackupSchedule({
        enabled: form.enabled,
        frequency: form.frequency,
        time: form.time,
        weekday: form.weekday,
        keep_daily: keepDaily,
        keep_weekly: keepWeekly,
        keep_monthly: keepMonthly,
        alert_after_days: alertDays,
      })
      onStatus(next)
      setForm(fromSchedule(next.schedule))
      setDirty(false)
      setSaved(true)
    } catch (err) {
      setError(messageOf(err, 'Could not save the schedule.'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="kd-card p-5" aria-labelledby="backup-schedule-heading">
      <h2 id="backup-schedule-heading" className="font-serif text-lg tracking-tight">
        Schedule
      </h2>
      <p className="mt-1.5 text-sm text-ink2">
        KinDesk checks at this time and makes a backup only if something changed.
      </p>

      <form onSubmit={(e) => void save(e)} className="mt-3 space-y-3">
        <label
          htmlFor="backup-schedule-enabled"
          className="flex cursor-pointer items-start gap-2 rounded-lg border border-line bg-raised/60 px-3 py-2 text-xs text-ink2"
        >
          <input
            id="backup-schedule-enabled"
            type="checkbox"
            className="mt-0.5"
            checked={form.enabled}
            onChange={(e) => update('enabled', e.target.checked)}
            disabled={saving}
          />
          <span>
            <span className="font-medium text-ink2">Back up on a schedule</span>
            <span className="block text-ink3">Turn off to stop automatic checks.</span>
          </span>
        </label>

        <div className="flex flex-wrap gap-3">
          <div className="min-w-0 flex-1">
            <label htmlFor="backup-schedule-frequency" className="mb-1 block text-xs font-medium text-ink2">
              How often
            </label>
            <select
              id="backup-schedule-frequency"
              className="kd-input"
              value={form.frequency}
              onChange={(e) => update('frequency', e.target.value as BackupFrequency)}
              disabled={saving}
            >
              <option value="every_6_hours">Every 6 hours</option>
              <option value="daily">Every day</option>
              <option value="weekly">Every week</option>
            </select>
          </div>

          <div className="w-36">
            <label htmlFor="backup-schedule-time" className="mb-1 block text-xs font-medium text-ink2">
              {form.frequency === 'every_6_hours' ? 'Starting at' : 'Time'}
            </label>
            <input
              id="backup-schedule-time"
              type="time"
              className="kd-input font-mono"
              value={form.time}
              onChange={(e) => update('time', e.target.value)}
              required
              disabled={saving}
            />
          </div>

          {form.frequency === 'weekly' && (
            <div className="min-w-0 flex-1">
              <label htmlFor="backup-schedule-weekday" className="mb-1 block text-xs font-medium text-ink2">
                Day of the week
              </label>
              <select
                id="backup-schedule-weekday"
                className="kd-input"
                value={form.weekday}
                onChange={(e) => update('weekday', Number(e.target.value))}
                disabled={saving}
              >
                {WEEKDAYS.map((label, index) => (
                  <option key={label} value={index}>
                    {label}
                  </option>
                ))}
              </select>
            </div>
          )}
        </div>

        <div className="grid gap-3 sm:grid-cols-3">
          <div>
            <label htmlFor="backup-schedule-keep-daily" className="mb-1 block text-xs font-medium text-ink2">
              Daily backups to keep
            </label>
            <input
              id="backup-schedule-keep-daily"
              type="number"
              min={0}
              max={365}
              inputMode="numeric"
              className="kd-input font-mono"
              value={form.keep_daily}
              onChange={(e) => update('keep_daily', e.target.value)}
              disabled={saving}
            />
          </div>
          <div>
            <label htmlFor="backup-schedule-keep-weekly" className="mb-1 block text-xs font-medium text-ink2">
              Weekly backups to keep
            </label>
            <input
              id="backup-schedule-keep-weekly"
              type="number"
              min={0}
              max={260}
              inputMode="numeric"
              className="kd-input font-mono"
              value={form.keep_weekly}
              onChange={(e) => update('keep_weekly', e.target.value)}
              disabled={saving}
            />
          </div>
          <div>
            <label htmlFor="backup-schedule-keep-monthly" className="mb-1 block text-xs font-medium text-ink2">
              Monthly backups to keep
            </label>
            <input
              id="backup-schedule-keep-monthly"
              type="number"
              min={0}
              max={240}
              inputMode="numeric"
              className="kd-input font-mono"
              value={form.keep_monthly}
              onChange={(e) => update('keep_monthly', e.target.value)}
              disabled={saving}
            />
          </div>
        </div>

        <div className="max-w-xs">
          <label htmlFor="backup-schedule-alert" className="mb-1 block text-xs font-medium text-ink2">
            Warn after this many days without a backup
          </label>
          <input
            id="backup-schedule-alert"
            type="number"
            min={1}
            max={60}
            inputMode="numeric"
            className="kd-input font-mono"
            value={form.alert_after_days}
            onChange={(e) => update('alert_after_days', e.target.value)}
            disabled={saving}
          />
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button type="submit" className="kd-btn kd-btn-primary" disabled={saving || !dirty}>
            {saving && <Loader2 size={14} className="animate-spin" />}
            Save schedule
          </button>
          {saved && <span className="kd-badge kd-badge-ok">Schedule saved</span>}
        </div>

        {error && (
          <p role="alert" className="kd-badge kd-badge-bad whitespace-normal py-1.5">
            {error}
          </p>
        )}
      </form>
    </section>
  )
}
