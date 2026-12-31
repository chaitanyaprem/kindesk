import { useEffect, useState } from 'react'
import { Loader2, Trash2 } from 'lucide-react'
import type { BackupStatus } from '../types'
import {
  ApiError,
  applyBackupRestore,
  cancelBackupRestore,
  checkHealthQuiet,
  deletePreviousCopies,
  dismissBackupRestore,
  getBackupsQuiet,
} from '../lib/api'
import { fmtDateTime } from '../lib/format'

interface Props {
  status: BackupStatus
  onStatus: (status: BackupStatus) => void
}

function messageOf(err: unknown, fallback: string): string {
  return err instanceof ApiError ? err.message : fallback
}

function countLabel(count: number | null, one: string, many: string): string {
  if (count === null) return `${one}s unknown`
  return `${count} ${count === 1 ? one : many}`
}

export function BackupRestorePanel({ status, onStatus }: Props) {
  const { restore, passphrase_required: passphraseRequired } = status
  const [busy, setBusy] = useState<'cancel' | 'apply' | 'dismiss' | 'delete' | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)

  const [restartTimedOut, setRestartTimedOut] = useState(false)

  const [confirmDelete, setConfirmDelete] = useState(false)
  const [deletePassphrase, setDeletePassphrase] = useState('')
  const [deleteError, setDeleteError] = useState<string | null>(null)

  // While restarting, wait for the server to go away and come back (or for the
  // restore state to change), then reload so no old records stay on screen.
  useEffect(() => {
    const restarting = restore.state === 'restarting' && restore.can_restart
    if (!restarting) {
      setRestartTimedOut(false)
      return
    }
    let stopped = false
    let sawDown = false
    let timer: number | undefined
    const startedAt = Date.now()

    const finish = () => {
      stopped = true
      window.location.assign('/backups')
    }

    const tick = async () => {
      if (stopped) return
      const healthy = await checkHealthQuiet()
      if (stopped) return
      if (!healthy) {
        sawDown = true
      } else if (sawDown) {
        finish()
        return
      } else {
        const next = await getBackupsQuiet()
        if (stopped) return
        if (next && next.restore.state !== 'restarting') {
          finish()
          return
        }
      }
      if (Date.now() - startedAt > 120_000) setRestartTimedOut(true)
      timer = window.setTimeout(() => void tick(), 1000)
    }

    void tick()
    return () => {
      stopped = true
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [restore.state, restore.can_restart])

  async function cancel() {
    setBusy('cancel')
    setActionError(null)
    try {
      onStatus(await cancelBackupRestore())
    } catch (err) {
      setActionError(messageOf(err, 'Could not cancel the restore.'))
    } finally {
      setBusy(null)
    }
  }

  async function apply() {
    setBusy('apply')
    setActionError(null)
    try {
      onStatus(await applyBackupRestore())
    } catch (err) {
      setActionError(messageOf(err, 'Could not start the restore.'))
    } finally {
      setBusy(null)
    }
  }

  async function dismiss() {
    setBusy('dismiss')
    setActionError(null)
    try {
      onStatus(await dismissBackupRestore())
    } catch (err) {
      setActionError(messageOf(err, 'Could not close this message.'))
    } finally {
      setBusy(null)
    }
  }

  async function confirmDeleteCopy() {
    const passphrase = deletePassphrase
    setBusy('delete')
    setDeleteError(null)
    setActionError(null)
    try {
      const next = await deletePreviousCopies(passphraseRequired ? passphrase : undefined)
      onStatus(next)
      setConfirmDelete(false)
    } catch (err) {
      setDeleteError(messageOf(err, 'Could not delete the old copy.'))
    } finally {
      // Never keep the passphrase in state after an attempt.
      setDeletePassphrase('')
      setBusy(null)
    }
  }

  const showPanel =
    restore.state !== 'none' ||
    restore.last_result !== null ||
    restore.error !== null ||
    restore.previous_copies.count > 0
  if (!showPanel) return null

  const copyDate = restore.previous_copies.newest_at
    ? fmtDateTime(restore.previous_copies.newest_at)
    : null

  return (
    <section className="kd-card p-5" aria-labelledby="backup-restore-panel-heading">
      <h2 id="backup-restore-panel-heading" className="font-serif text-lg tracking-tight">
        Restore
      </h2>

      {restore.state === 'preparing' && (
        <div className="mt-2 flex flex-wrap items-center justify-between gap-3">
          <p role="status" className="flex items-start gap-2 text-sm text-ink2">
            <Loader2 size={15} className="mt-0.5 shrink-0 animate-spin" />
            Getting and checking the backup. You can keep using KinDesk.
          </p>
          <button
            type="button"
            className="kd-btn kd-btn-outline px-3 py-1 text-xs"
            onClick={() => void cancel()}
            disabled={busy !== null}
          >
            {busy === 'cancel' && <Loader2 size={13} className="animate-spin" />}
            Cancel
          </button>
        </div>
      )}

      {restore.state === 'ready' && (
        <div className="mt-2">
          <p className="text-sm font-medium">The backup is complete and undamaged.</p>
          <p className="mt-1 text-xs text-ink2">
            {restore.backup_created_at ? fmtDateTime(restore.backup_created_at) : 'Date unknown'}
            {restore.destination_name ? ` · from ${restore.destination_name}` : ''}
            {' · '}
            {countLabel(restore.members, 'member', 'members')}
            {' · '}
            {countLabel(restore.documents, 'document', 'documents')}
          </p>
          <p className="mt-2 text-sm text-ink2">
            Changes made from now on will not be in the restored records.
          </p>
          {!restore.can_restart && (
            <p className="mt-2 text-xs text-ink3">
              KinDesk cannot restart itself here. After you confirm, restart KinDesk to finish
              restoring.
            </p>
          )}
          <div className="mt-3 flex flex-wrap gap-2">
            <button
              type="button"
              className="kd-btn kd-btn-primary"
              onClick={() => void apply()}
              disabled={busy !== null}
            >
              {busy === 'apply' && <Loader2 size={14} className="animate-spin" />}
              {restore.can_restart ? 'Restart and restore' : 'Restore at next start'}
            </button>
            <button
              type="button"
              className="kd-btn kd-btn-outline"
              onClick={() => void cancel()}
              disabled={busy !== null}
            >
              {busy === 'cancel' && <Loader2 size={14} className="animate-spin" />}
              Cancel
            </button>
          </div>
        </div>
      )}

      {restore.state === 'restarting' && (
        <div
          role="status"
          className="mt-2 w-full rounded-xl border border-line bg-raised px-3 py-2.5"
        >
          {restore.can_restart ? (
            <>
              <p className="text-sm font-medium">
                KinDesk is restarting with the restored records.
              </p>
              <p className="mt-1 text-xs text-ink3">
                This page will reload by itself when KinDesk is ready.
              </p>
              {restartTimedOut && (
                <p
                  role="alert"
                  className="mt-2 text-xs font-medium"
                  style={{ color: 'var(--kd-bad)' }}
                >
                  KinDesk has not come back after 2 minutes. Check that KinDesk is running, then
                  reload this page.
                </p>
              )}
            </>
          ) : (
            <p className="text-sm text-ink2">
              KinDesk needs to be restarted to finish restoring. Restart KinDesk, then open this
              page again. This page will not reload by itself.
            </p>
          )}
        </div>
      )}

      {restore.last_result && (
        <div className="mt-3 rounded-xl border border-line p-3">
          <p className="flex flex-wrap items-center gap-2">
            <span
              className={`kd-badge ${
                restore.last_result.ok ? 'kd-badge-ok' : 'kd-badge-bad'
              }`}
            >
              {restore.last_result.ok ? 'Restore succeeded' : 'Restore failed'}
            </span>
            <span className="text-xs text-ink3">{fmtDateTime(restore.last_result.at)}</span>
          </p>
          <p
            role={restore.last_result.ok ? undefined : 'alert'}
            className="mt-1.5 text-sm text-ink2"
          >
            {restore.last_result.message}
          </p>
          <button
            type="button"
            className="kd-btn kd-btn-outline mt-2 px-3 py-1 text-xs"
            onClick={() => void dismiss()}
            disabled={busy !== null}
          >
            {busy === 'dismiss' && <Loader2 size={13} className="animate-spin" />}
            OK
          </button>
        </div>
      )}

      {restore.error && (
        <p role="alert" className="kd-badge kd-badge-bad mt-3 whitespace-normal py-1.5">
          {restore.error}
        </p>
      )}

      {actionError && (
        <p role="alert" className="kd-badge kd-badge-bad mt-3 whitespace-normal py-1.5">
          {actionError}
        </p>
      )}

      {restore.previous_copies.count > 0 && (
        <div className="mt-3 rounded-xl border border-line p-3">
          <p className="text-sm text-ink2">
            {copyDate
              ? `A copy of your earlier records from ${copyDate} is still on this computer.`
              : 'A copy of your earlier records is still on this computer.'}
          </p>
          {confirmDelete ? (
            <div className="mt-2 space-y-2">
              <p className="text-xs text-ink2">Delete the old copy? This cannot be undone.</p>
              {passphraseRequired && (
                <div>
                  <label
                    htmlFor="backup-delete-previous-passphrase"
                    className="mb-1 block text-xs font-medium text-ink2"
                  >
                    KinDesk passphrase
                  </label>
                  <input
                    id="backup-delete-previous-passphrase"
                    type="password"
                    className="kd-input max-w-72"
                    value={deletePassphrase}
                    onChange={(e) => setDeletePassphrase(e.target.value)}
                    autoComplete="current-password"
                    disabled={busy !== null}
                  />
                </div>
              )}
              {deleteError && (
                <p role="alert" className="kd-badge kd-badge-bad whitespace-normal py-1.5">
                  {deleteError}
                </p>
              )}
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  className="kd-btn kd-btn-danger px-3 py-1 text-xs"
                  onClick={() => void confirmDeleteCopy()}
                  disabled={
                    busy !== null || (passphraseRequired && deletePassphrase.length === 0)
                  }
                >
                  {busy === 'delete' && <Loader2 size={13} className="animate-spin" />}
                  Delete old copy
                </button>
                <button
                  type="button"
                  className="kd-btn kd-btn-outline px-3 py-1 text-xs"
                  onClick={() => {
                    setConfirmDelete(false)
                    setDeletePassphrase('')
                    setDeleteError(null)
                  }}
                  disabled={busy !== null}
                >
                  Cancel
                </button>
              </div>
            </div>
          ) : (
            <button
              type="button"
              className="kd-btn kd-btn-outline mt-2 px-3 py-1 text-xs"
              onClick={() => {
                setConfirmDelete(true)
                setDeletePassphrase('')
                setDeleteError(null)
              }}
              disabled={busy !== null || restore.state !== 'none'}
            >
              <Trash2 size={13} />
              Delete old copy
            </button>
          )}
        </div>
      )}
    </section>
  )
}
