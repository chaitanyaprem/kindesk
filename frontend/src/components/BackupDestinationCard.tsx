import { useEffect, useRef, useState, type FormEvent } from 'react'
import {
  ChevronDown,
  ChevronUp,
  Loader2,
  Pause,
  Pencil,
  Play,
  RefreshCw,
  Trash2,
} from 'lucide-react'
import type {
  BackupDestination,
  BackupRestoreStatus,
  BackupRunning,
  BackupSnapshot,
  BackupStatus,
  BackupTargetPatchBody,
} from '../types'
import {
  ApiError,
  checkBackupDestination,
  deleteBackupDestination,
  listBackupSnapshots,
  patchBackupDestination,
  prepareBackupRestore,
  runBackupNow,
} from '../lib/api'
import { fmtDateTime } from '../lib/format'

interface Props {
  destination: BackupDestination
  running: BackupRunning | null
  restore: BackupRestoreStatus
  passphraseRequired: boolean
  onStatus: (status: BackupStatus) => void
}

const KIND_LABEL: Record<string, string> = {
  local: 'Folder or USB disk',
  sftp: 'Another computer over SSH',
  s3: 'S3-compatible storage',
  rclone: 'Other cloud with rclone',
}

const STATUS_BADGE: Record<string, { label: string; className: string }> = {
  never: { label: 'No backup yet', className: 'kd-badge-neutral' },
  ok: { label: 'OK', className: 'kd-badge-ok' },
  failed: { label: 'Failed', className: 'kd-badge-bad' },
  overdue: { label: 'Overdue', className: 'kd-badge-warn' },
  paused: { label: 'Paused', className: 'kd-badge-neutral' },
}

function messageOf(err: unknown, fallback: string): string {
  return err instanceof ApiError ? err.message : fallback
}

export function BackupDestinationCard({
  destination,
  running,
  restore,
  passphraseRequired,
  onStatus,
}: Props) {
  const [busy, setBusy] = useState<'run' | 'check' | 'toggle' | 'remove' | 'save' | null>(null)
  const [error, setError] = useState<string | null>(null)

  const [showSnapshots, setShowSnapshots] = useState(false)
  const [snapshots, setSnapshots] = useState<BackupSnapshot[] | null>(null)
  const [snapshotsLoading, setSnapshotsLoading] = useState(false)
  const [snapshotsError, setSnapshotsError] = useState<string | null>(null)

  const [showEdit, setShowEdit] = useState(false)
  const [editName, setEditName] = useState('')
  const [editHeartbeat, setEditHeartbeat] = useState('')
  const [editClearHeartbeat, setEditClearHeartbeat] = useState(false)
  const [editAccessKey, setEditAccessKey] = useState('')
  const [editSecretKey, setEditSecretKey] = useState('')
  const [editError, setEditError] = useState<string | null>(null)

  const [confirmRemove, setConfirmRemove] = useState(false)

  const [restoreTarget, setRestoreTarget] = useState<BackupSnapshot | null>(null)
  const [restorePassphrase, setRestorePassphrase] = useState('')
  const [restoreError, setRestoreError] = useState<string | null>(null)
  const [restoreBusy, setRestoreBusy] = useState(false)

  const badge = STATUS_BADGE[destination.status] ?? STATUS_BADGE.never
  const uid = destination.id.replace(/[^a-zA-Z0-9_-]/g, '')
  const isRunningHere = running?.destination_id === destination.id
  const anyRunning = running !== null
  const restoreBlocks = restore.state === 'preparing' || restore.state === 'restarting'

  const checkedAfterBackup = Boolean(
    destination.last_checked_at &&
      destination.last_backup_at &&
      new Date(destination.last_checked_at).getTime() >
        new Date(destination.last_backup_at).getTime(),
  )

  async function act(kind: 'run' | 'check' | 'toggle') {
    setBusy(kind)
    setError(null)
    try {
      if (kind === 'run') onStatus(await runBackupNow(destination.id))
      else if (kind === 'check') onStatus(await checkBackupDestination(destination.id))
      else onStatus(await patchBackupDestination(destination.id, { enabled: !destination.enabled }))
    } catch (err) {
      setError(messageOf(err, 'That did not work. Try again.'))
    } finally {
      setBusy(null)
    }
  }

  async function startRestore(snapshot: BackupSnapshot) {
    if (restoreBusy) return
    const passphrase = restorePassphrase
    setRestoreBusy(true)
    setRestoreError(null)
    setError(null)
    try {
      const body: { destination_id: string; snapshot_id: string; passphrase?: string } = {
        destination_id: destination.id,
        snapshot_id: snapshot.id,
      }
      if (passphraseRequired && passphrase) body.passphrase = passphrase
      const next = await prepareBackupRestore(body)
      onStatus(next)
      setRestoreTarget(null)
    } catch (err) {
      setRestoreError(messageOf(err, 'Could not check this backup.'))
    } finally {
      // Never keep the passphrase in state after an attempt.
      setRestorePassphrase('')
      setRestoreBusy(false)
    }
  }

  async function loadSnapshots() {
    setSnapshotsLoading(true)
    setSnapshotsError(null)
    try {
      const result = await listBackupSnapshots(destination.id)
      setSnapshots(result.snapshots)
    } catch (err) {
      setSnapshotsError(messageOf(err, 'Could not load the backups.'))
    } finally {
      setSnapshotsLoading(false)
    }
  }

  function toggleSnapshots() {
    if (showSnapshots) {
      setShowSnapshots(false)
      return
    }
    setShowSnapshots(true)
    setSnapshots(null)
    void loadSnapshots()
  }

  // A run for this place just finished — refresh the open list.
  const wasRunningHere = useRef(false)
  useEffect(() => {
    if (wasRunningHere.current && !isRunningHere && showSnapshots) {
      void loadSnapshots()
    }
    wasRunningHere.current = isRunningHere
    // loadSnapshots is recreated each render but only reads stable setters + id
  }, [isRunningHere, showSnapshots])

  function openEdit() {
    setShowEdit(true)
    setEditName(destination.name)
    setEditHeartbeat('')
    setEditClearHeartbeat(false)
    setEditAccessKey('')
    setEditSecretKey('')
    setEditError(null)
    setError(null)
  }

  async function saveEdit(e: FormEvent) {
    e.preventDefault()
    const body: BackupTargetPatchBody = { name: editName.trim() }
    if (editHeartbeat.trim()) body.heartbeat_url = editHeartbeat.trim()
    else if (editClearHeartbeat) body.heartbeat_url = ''
    if (destination.kind === 's3') {
      if (editAccessKey.trim()) body.access_key = editAccessKey.trim()
      if (editSecretKey) body.secret_key = editSecretKey
    }
    setBusy('save')
    setEditError(null)
    try {
      onStatus(await patchBackupDestination(destination.id, body))
      setShowEdit(false)
      setEditHeartbeat('')
      setEditAccessKey('')
      setEditSecretKey('')
    } catch (err) {
      setEditError(messageOf(err, 'Could not save this place.'))
    } finally {
      setBusy(null)
    }
  }

  async function remove() {
    setBusy('remove')
    setError(null)
    try {
      onStatus(await deleteBackupDestination(destination.id))
    } catch (err) {
      setError(messageOf(err, 'Could not remove this place.'))
      setConfirmRemove(false)
    } finally {
      setBusy(null)
    }
  }

  return (
    <article className="kd-card p-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="font-serif text-base tracking-tight break-words">{destination.name}</h3>
          <p className="text-xs text-ink3">{KIND_LABEL[destination.kind] ?? destination.kind}</p>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <span className={`kd-badge ${badge.className}`}>{badge.label}</span>
        </div>
      </div>

      <p className="mt-1.5 break-all font-mono text-xs text-ink2">{destination.location}</p>

      <dl className="mt-3 grid gap-x-4 gap-y-1 text-xs text-ink2 sm:grid-cols-2">
        <div>
          <dt className="text-ink3">Last checked</dt>
          <dd>{fmtDateTime(destination.last_checked_at)}</dd>
        </div>
        <div>
          <dt className="text-ink3">Last backup</dt>
          <dd>{fmtDateTime(destination.last_backup_at)}</dd>
        </div>
        <div>
          <dt className="text-ink3">Last test</dt>
          <dd>{fmtDateTime(destination.last_verified_at)}</dd>
        </div>
        <div>
          <dt className="text-ink3">Next run</dt>
          <dd>
            {destination.enabled
              ? destination.next_run_at
                ? fmtDateTime(destination.next_run_at)
                : 'Not scheduled'
              : 'Paused'}
          </dd>
        </div>
      </dl>

      {checkedAfterBackup && (
        <p className="mt-2 text-xs text-ink3">Nothing had changed since.</p>
      )}

      {isRunningHere && (
        <p role="status" className="mt-2 flex items-center gap-2 text-xs text-ink2">
          <Loader2 size={13} className="animate-spin" />
          {running?.action === 'backup'
            ? 'Making a backup…'
            : running?.action === 'restore'
              ? 'Restoring from this place…'
              : 'Testing this backup…'}
        </p>
      )}

      {destination.last_error && (
        <p role="alert" className="kd-badge kd-badge-bad mt-2.5 whitespace-normal py-1.5">
          {destination.last_error}
          {destination.last_error_at ? ` · ${fmtDateTime(destination.last_error_at)}` : ''}
        </p>
      )}

      <div className="mt-3 flex flex-wrap gap-2">
        <button
          type="button"
          className="kd-btn kd-btn-outline px-3 py-1 text-xs"
          onClick={() => void act('run')}
          disabled={busy !== null || anyRunning || restoreBlocks}
        >
          {busy === 'run' ? <Loader2 size={13} className="animate-spin" /> : <Play size={13} />}
          Back up now
        </button>
        <button
          type="button"
          className="kd-btn kd-btn-outline px-3 py-1 text-xs"
          onClick={() => void act('check')}
          disabled={busy !== null || anyRunning || restoreBlocks}
        >
          {busy === 'check' ? <Loader2 size={13} className="animate-spin" /> : <RefreshCw size={13} />}
          Test this backup
        </button>
        <button
          type="button"
          className="kd-btn kd-btn-outline px-3 py-1 text-xs"
          onClick={() => void toggleSnapshots()}
          aria-expanded={showSnapshots}
        >
          {showSnapshots ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
          Show backups
        </button>
        <button
          type="button"
          className="kd-btn kd-btn-outline px-3 py-1 text-xs"
          onClick={() => void act('toggle')}
          disabled={busy !== null}
        >
          {busy === 'toggle' ? (
            <Loader2 size={13} className="animate-spin" />
          ) : destination.enabled ? (
            <Pause size={13} />
          ) : (
            <Play size={13} />
          )}
          {destination.enabled ? 'Pause' : 'Resume'}
        </button>
        <button
          type="button"
          className="kd-btn kd-btn-outline px-3 py-1 text-xs"
          onClick={() => (showEdit ? setShowEdit(false) : openEdit())}
          aria-expanded={showEdit}
          disabled={busy !== null}
        >
          <Pencil size={13} />
          Edit
        </button>
        <button
          type="button"
          className="kd-btn kd-btn-danger px-3 py-1 text-xs"
          onClick={() => {
            setShowEdit(false)
            setConfirmRemove(true)
          }}
          disabled={busy !== null || confirmRemove}
        >
          <Trash2 size={13} />
          Remove
        </button>
      </div>

      {error && (
        <p role="alert" className="kd-badge kd-badge-bad mt-2.5 whitespace-normal py-1.5">
          {error}
        </p>
      )}

      {confirmRemove && (
        <div className="mt-3 rounded-xl border border-[var(--kd-bad-border)] bg-[var(--kd-bad-bg)] p-3">
          <p className="text-xs text-ink2">
            Remove this place? Your existing backups are not deleted.
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            <button
              type="button"
              className="kd-btn kd-btn-danger px-3 py-1 text-xs"
              onClick={() => void remove()}
              disabled={busy !== null}
            >
              {busy === 'remove' && <Loader2 size={13} className="animate-spin" />}
              Remove place
            </button>
            <button
              type="button"
              className="kd-btn kd-btn-outline px-3 py-1 text-xs"
              onClick={() => setConfirmRemove(false)}
              disabled={busy !== null}
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {showSnapshots && (
        <div className="mt-3 rounded-xl border border-line p-3">
          <p className="text-xs font-medium text-ink2">Backups in this place</p>
          {snapshotsLoading && (
            <p className="mt-2 flex items-center gap-2 text-xs text-ink3">
              <Loader2 size={13} className="animate-spin" /> Loading…
            </p>
          )}
          {snapshotsError && (
            <p role="alert" className="mt-2 text-xs" style={{ color: 'var(--kd-bad)' }}>
              {snapshotsError}
            </p>
          )}
          {snapshots && snapshots.length === 0 && (
            <p className="mt-2 text-xs text-ink3">No backups yet.</p>
          )}
          {snapshots && snapshots.length > 0 && (
            <ul className="mt-2 space-y-1.5">
              {snapshots.map((snapshot) => (
                <li key={snapshot.id} className="rounded-lg bg-raised px-2.5 py-1.5 text-xs">
                  <p className="flex flex-wrap items-baseline gap-x-2">
                    <span className="break-all font-mono">{fmtDateTime(snapshot.created_at)}</span>
                    <span className="font-mono text-[11px] text-ink3" title={snapshot.id}>
                      {snapshot.id.slice(0, 8)}
                    </span>
                  </p>
                  <p className="text-ink3">
                    {snapshot.members !== null
                      ? `${snapshot.members} member${snapshot.members === 1 ? '' : 's'}`
                      : 'Members unknown'}{' '}
                    ·{' '}
                    {snapshot.documents !== null
                      ? `${snapshot.documents} document${snapshot.documents === 1 ? '' : 's'}`
                      : 'Documents unknown'}
                    {!snapshot.this_vault ? ' · from another KinDesk' : ''}
                  </p>
                  {restoreTarget?.id === snapshot.id ? (
                    <div className="mt-2 rounded-lg border border-[var(--kd-warn-border)] bg-[var(--kd-warn-bg)] p-2.5">
                      <p className="text-xs font-medium">
                        Restore the backup from {fmtDateTime(snapshot.created_at)}
                      </p>
                      <p className="mt-1 text-xs text-ink2">
                        {snapshot.members !== null
                          ? `${snapshot.members} member${snapshot.members === 1 ? '' : 's'}`
                          : 'Members unknown'}{' '}
                        ·{' '}
                        {snapshot.documents !== null
                          ? `${snapshot.documents} document${snapshot.documents === 1 ? '' : 's'}`
                          : 'Documents unknown'}
                        {!snapshot.this_vault ? ' · from another KinDesk' : ''}
                        {' · '}
                        <span className="font-mono">{snapshot.id.slice(0, 8)}</span>
                      </p>
                      <p className="mt-2 text-xs text-ink2">
                        This replaces all records in KinDesk with this backup. Anything added
                        after {fmtDateTime(snapshot.created_at)} will not be in it. Your current
                        records are kept in a separate copy on this computer until you delete it.
                      </p>
                      {passphraseRequired && (
                        <div className="mt-2">
                          <label
                            htmlFor={`backup-restore-passphrase-${uid}`}
                            className="mb-1 block text-xs font-medium text-ink2"
                          >
                            KinDesk passphrase
                          </label>
                          <input
                            id={`backup-restore-passphrase-${uid}`}
                            type="password"
                            className="kd-input max-w-72"
                            value={restorePassphrase}
                            onChange={(e) => setRestorePassphrase(e.target.value)}
                            autoComplete="current-password"
                            disabled={restoreBusy}
                          />
                        </div>
                      )}
                      {restoreError && (
                        <p role="alert" className="kd-badge kd-badge-bad mt-2 whitespace-normal py-1.5">
                          {restoreError}
                        </p>
                      )}
                      <div className="mt-2 flex flex-wrap gap-2">
                        <button
                          type="button"
                          className="kd-btn kd-btn-primary px-3 py-1 text-xs"
                          onClick={() => void startRestore(snapshot)}
                          disabled={
                            restoreBusy || (passphraseRequired && restorePassphrase.length === 0)
                          }
                        >
                          {restoreBusy && <Loader2 size={13} className="animate-spin" />}
                          Check this backup
                        </button>
                        <button
                          type="button"
                          className="kd-btn kd-btn-outline px-3 py-1 text-xs"
                          onClick={() => {
                            setRestoreTarget(null)
                            setRestorePassphrase('')
                            setRestoreError(null)
                          }}
                          disabled={restoreBusy}
                        >
                          Cancel
                        </button>
                      </div>
                    </div>
                  ) : (
                    <button
                      type="button"
                      className="kd-btn kd-btn-outline mt-1.5 px-3 py-1 text-xs"
                      onClick={() => {
                        setRestoreTarget(snapshot)
                        setRestorePassphrase('')
                        setRestoreError(null)
                      }}
                      disabled={
                        anyRunning || restore.state !== 'none' || busy !== null || restoreBusy
                      }
                    >
                      Restore
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      {showEdit && (
        <form
          onSubmit={(e) => void saveEdit(e)}
          className="mt-3 space-y-2.5 rounded-xl border border-line p-3"
        >
          <div>
            <label
              htmlFor={`backup-edit-name-${uid}`}
              className="mb-1 block text-xs font-medium text-ink2"
            >
              Name
            </label>
            <input
              id={`backup-edit-name-${uid}`}
              className="kd-input"
              value={editName}
              onChange={(e) => setEditName(e.target.value)}
              maxLength={60}
              required
              disabled={busy !== null}
            />
          </div>
          <div>
            <label
              htmlFor={`backup-edit-heartbeat-${uid}`}
              className="mb-1 block text-xs font-medium text-ink2"
            >
              Heartbeat URL (optional)
            </label>
            <input
              id={`backup-edit-heartbeat-${uid}`}
              className="kd-input font-mono"
              placeholder={destination.has_heartbeat ? 'Type a new one to replace it' : 'https://…'}
              value={editHeartbeat}
              onChange={(e) => setEditHeartbeat(e.target.value)}
              disabled={busy !== null || editClearHeartbeat}
            />
            <p className="mt-1 text-[11px] text-ink3">
              Called after every successful check. Use it with Uptime Kuma or a similar service.
            </p>
            {destination.has_heartbeat && (
              <label
                htmlFor={`backup-edit-clear-heartbeat-${uid}`}
                className="mt-1.5 flex cursor-pointer items-center gap-2 text-xs text-ink2"
              >
                <input
                  id={`backup-edit-clear-heartbeat-${uid}`}
                  type="checkbox"
                  checked={editClearHeartbeat}
                  onChange={(e) => {
                    setEditClearHeartbeat(e.target.checked)
                    if (e.target.checked) setEditHeartbeat('')
                  }}
                  disabled={busy !== null}
                />
                Remove the heartbeat
              </label>
            )}
          </div>
          {destination.kind === 's3' && (
            <>
              <div>
                <label
                  htmlFor={`backup-edit-access-${uid}`}
                  className="mb-1 block text-xs font-medium text-ink2"
                >
                  Access key
                </label>
                <input
                  id={`backup-edit-access-${uid}`}
                  className="kd-input font-mono"
                  placeholder="Leave empty to keep the current key"
                  value={editAccessKey}
                  onChange={(e) => setEditAccessKey(e.target.value)}
                  autoComplete="off"
                  disabled={busy !== null}
                />
              </div>
              <div>
                <label
                  htmlFor={`backup-edit-secret-${uid}`}
                  className="mb-1 block text-xs font-medium text-ink2"
                >
                  Secret key
                </label>
                <input
                  id={`backup-edit-secret-${uid}`}
                  type="password"
                  className="kd-input font-mono"
                  placeholder="Leave empty to keep the current key"
                  value={editSecretKey}
                  onChange={(e) => setEditSecretKey(e.target.value)}
                  autoComplete="off"
                  disabled={busy !== null}
                />
              </div>
            </>
          )}
          <div className="flex flex-wrap gap-2">
            <button
              type="submit"
              className="kd-btn kd-btn-primary px-3 py-1 text-xs"
              disabled={busy !== null || editName.trim().length === 0}
            >
              {busy === 'save' && <Loader2 size={13} className="animate-spin" />}
              Save
            </button>
            <button
              type="button"
              className="kd-btn kd-btn-outline px-3 py-1 text-xs"
              onClick={() => setShowEdit(false)}
              disabled={busy !== null}
            >
              Cancel
            </button>
          </div>
          {editError && (
            <p role="alert" className="kd-badge kd-badge-bad whitespace-normal py-1.5">
              {editError}
            </p>
          )}
        </form>
      )}
    </article>
  )
}
