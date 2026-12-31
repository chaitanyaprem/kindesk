import { useEffect, useState, type FormEvent } from 'react'
import { Loader2, Plus } from 'lucide-react'
import type { BackupKind, BackupStatus, BackupTargetInput } from '../types'
import { ApiError, createBackupDestination, listRcloneRemotes } from '../lib/api'
import { CommandBox } from './CommandBox'

interface Props {
  status: BackupStatus
  onStatus: (status: BackupStatus) => void
}

const KINDS: { value: BackupKind; label: string }[] = [
  { value: 'local', label: 'Folder or USB disk' },
  { value: 'sftp', label: 'Another computer over SSH' },
  { value: 's3', label: 'S3-compatible storage' },
  { value: 'rclone', label: 'Other cloud with rclone' },
]

function messageOf(err: unknown, fallback: string): string {
  return err instanceof ApiError ? err.message : fallback
}

export function BackupAddPlace({ status, onStatus }: Props) {
  const [open, setOpen] = useState(false)
  const [kind, setKind] = useState<BackupKind>('local')
  const [name, setName] = useState('')
  const [path, setPath] = useState('')
  const [host, setHost] = useState('')
  const [user, setUser] = useState('')
  const [port, setPort] = useState('')
  const [endpoint, setEndpoint] = useState('')
  const [bucket, setBucket] = useState('')
  const [prefix, setPrefix] = useState('')
  const [region, setRegion] = useState('')
  const [accessKey, setAccessKey] = useState('')
  const [secretKey, setSecretKey] = useState('')
  const [remote, setRemote] = useState('')
  const [heartbeat, setHeartbeat] = useState('')

  const [remotes, setRemotes] = useState<string[] | null>(null)
  const [remotesLoading, setRemotesLoading] = useState(false)
  const [remotesError, setRemotesError] = useState<string | null>(null)

  const [adding, setAdding] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function loadRemotes() {
    setRemotesLoading(true)
    setRemotesError(null)
    try {
      const result = await listRcloneRemotes()
      setRemotes(result.remotes)
    } catch (err) {
      setRemotesError(messageOf(err, 'Could not read the rclone remotes.'))
    } finally {
      setRemotesLoading(false)
    }
  }

  useEffect(() => {
    if (open && kind === 'rclone' && status.tools.rclone && remotes === null && !remotesLoading) {
      void loadRemotes()
    }
  }, [open, kind, status.tools.rclone, remotes])

  function resetForm() {
    setName('')
    setPath('')
    setHost('')
    setUser('')
    setPort('')
    setEndpoint('')
    setBucket('')
    setPrefix('')
    setRegion('')
    setAccessKey('')
    setSecretKey('')
    setRemote('')
    setHeartbeat('')
    setError(null)
  }

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (adding) return
    setError(null)
    const body: BackupTargetInput = { name: name.trim(), kind }
    if (heartbeat.trim()) body.heartbeat_url = heartbeat.trim()
    if (kind === 'local') {
      body.path = path.trim()
    } else if (kind === 'sftp') {
      body.host = host.trim()
      if (user.trim()) body.user = user.trim()
      if (port.trim()) {
        const parsedPort = Number(port.trim())
        if (!Number.isInteger(parsedPort) || parsedPort <= 0 || parsedPort > 65535) {
          setError('Port must be a whole number between 1 and 65535.')
          return
        }
        body.port = parsedPort
      }
      body.path = path.trim()
    } else if (kind === 's3') {
      body.endpoint = endpoint.trim()
      body.bucket = bucket.trim()
      if (prefix.trim()) body.prefix = prefix.trim()
      if (region.trim()) body.region = region.trim()
      body.access_key = accessKey.trim()
      body.secret_key = secretKey
    } else {
      body.remote = remote.trim()
      body.path = path.trim()
    }

    setAdding(true)
    try {
      const next = await createBackupDestination(body)
      onStatus(next)
      resetForm()
      setOpen(false)
    } catch (err) {
      setError(messageOf(err, 'Could not add this place.'))
    } finally {
      setAdding(false)
    }
  }

  const rcloneMissing = status.tools.rclone === null
  const rcloneNoRemotes = kind === 'rclone' && !rcloneMissing && remotes !== null && remotes.length === 0
  const cannotSubmit = adding || (kind === 'rclone' && (rcloneMissing || rcloneNoRemotes || !remotes))

  return (
    <section className="kd-card p-5" aria-labelledby="backup-add-heading">
      <h2 id="backup-add-heading" className="font-serif text-lg tracking-tight">
        Add a place
      </h2>
      <p className="mt-1.5 text-sm text-ink2">
        Where should the backups go? You can add more than one place.
      </p>

      {!open ? (
        <button
          type="button"
          className="kd-btn kd-btn-primary mt-3"
          onClick={() => {
            setOpen(true)
            setError(null)
          }}
        >
          <Plus size={14} /> Add a place
        </button>
      ) : (
        <form onSubmit={(e) => void submit(e)} className="mt-3 space-y-3">
          <div>
            <label htmlFor="backup-add-kind" className="mb-1 block text-xs font-medium text-ink2">
              Type
            </label>
            <select
              id="backup-add-kind"
              className="kd-input"
              value={kind}
              onChange={(e) => {
                setKind(e.target.value as BackupKind)
                setError(null)
              }}
              disabled={adding}
            >
              {KINDS.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
          </div>

          {kind === 'rclone' && rcloneMissing ? (
            <div>
              <p className="text-sm text-ink2">
                <span className="font-mono">rclone</span> is needed for other cloud storage. Install
                version 1.67 or newer from rclone.org/downloads. Some Linux packages are too old for
                OneDrive.
              </p>
            </div>
          ) : (
            <>
              <div>
                <label htmlFor="backup-add-name" className="mb-1 block text-xs font-medium text-ink2">
                  Name
                </label>
                <input
                  id="backup-add-name"
                  className="kd-input"
                  placeholder="USB disk in the study"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  maxLength={60}
                  required
                  disabled={adding}
                />
              </div>

              {kind === 'local' && (
                <div>
                  <label htmlFor="backup-add-path" className="mb-1 block text-xs font-medium text-ink2">
                    Folder
                  </label>
                  <input
                    id="backup-add-path"
                    className="kd-input font-mono"
                    placeholder="/mnt/usb/kindesk"
                    value={path}
                    onChange={(e) => setPath(e.target.value)}
                    required
                    disabled={adding}
                  />
                  <p className="mt-1 text-[11px] text-ink3">
                    Must be on another disk to protect against this disk failing.
                  </p>
                </div>
              )}

              {kind === 'sftp' && (
                <>
                  <div>
                    <label htmlFor="backup-add-host" className="mb-1 block text-xs font-medium text-ink2">
                      Computer
                    </label>
                    <input
                      id="backup-add-host"
                      className="kd-input font-mono"
                      placeholder="backup-pc.local"
                      value={host}
                      onChange={(e) => setHost(e.target.value)}
                      required
                      disabled={adding}
                    />
                  </div>
                  <div className="flex flex-wrap gap-3">
                    <div className="min-w-0 flex-1">
                      <label htmlFor="backup-add-user" className="mb-1 block text-xs font-medium text-ink2">
                        User (optional)
                      </label>
                      <input
                        id="backup-add-user"
                        className="kd-input font-mono"
                        value={user}
                        onChange={(e) => setUser(e.target.value)}
                        autoComplete="off"
                        disabled={adding}
                      />
                    </div>
                    <div className="w-28">
                      <label htmlFor="backup-add-port" className="mb-1 block text-xs font-medium text-ink2">
                        Port (optional)
                      </label>
                      <input
                        id="backup-add-port"
                        type="number"
                        min={1}
                        max={65535}
                        className="kd-input font-mono"
                        value={port}
                        onChange={(e) => setPort(e.target.value)}
                        disabled={adding}
                      />
                    </div>
                  </div>
                  <div>
                    <label htmlFor="backup-add-path" className="mb-1 block text-xs font-medium text-ink2">
                      Folder
                    </label>
                    <input
                      id="backup-add-path"
                      className="kd-input font-mono"
                      placeholder="/srv/backups/kindesk"
                      value={path}
                      onChange={(e) => setPath(e.target.value)}
                      required
                      disabled={adding}
                    />
                  </div>
                  <p className="text-[11px] text-ink3">
                    The user running KinDesk must already be able to{' '}
                    <span className="font-mono">ssh</span> to that computer without a password.
                  </p>
                </>
              )}

              {kind === 's3' && (
                <>
                  <div>
                    <label htmlFor="backup-add-endpoint" className="mb-1 block text-xs font-medium text-ink2">
                      Address
                    </label>
                    <input
                      id="backup-add-endpoint"
                      className="kd-input font-mono"
                      placeholder="https://s3.example.com"
                      value={endpoint}
                      onChange={(e) => setEndpoint(e.target.value)}
                      required
                      disabled={adding}
                    />
                  </div>
                  <div>
                    <label htmlFor="backup-add-bucket" className="mb-1 block text-xs font-medium text-ink2">
                      Bucket
                    </label>
                    <input
                      id="backup-add-bucket"
                      className="kd-input font-mono"
                      value={bucket}
                      onChange={(e) => setBucket(e.target.value)}
                      required
                      disabled={adding}
                    />
                  </div>
                  <div className="flex flex-wrap gap-3">
                    <div className="min-w-0 flex-1">
                      <label htmlFor="backup-add-prefix" className="mb-1 block text-xs font-medium text-ink2">
                        Folder in the bucket (optional)
                      </label>
                      <input
                        id="backup-add-prefix"
                        className="kd-input font-mono"
                        value={prefix}
                        onChange={(e) => setPrefix(e.target.value)}
                        disabled={adding}
                      />
                    </div>
                    <div className="w-36">
                      <label htmlFor="backup-add-region" className="mb-1 block text-xs font-medium text-ink2">
                        Region (optional)
                      </label>
                      <input
                        id="backup-add-region"
                        className="kd-input font-mono"
                        value={region}
                        onChange={(e) => setRegion(e.target.value)}
                        disabled={adding}
                      />
                    </div>
                  </div>
                  <div>
                    <label htmlFor="backup-add-access" className="mb-1 block text-xs font-medium text-ink2">
                      Access key
                    </label>
                    <input
                      id="backup-add-access"
                      className="kd-input font-mono"
                      value={accessKey}
                      onChange={(e) => setAccessKey(e.target.value)}
                      autoComplete="off"
                      required
                      disabled={adding}
                    />
                  </div>
                  <div>
                    <label htmlFor="backup-add-secret" className="mb-1 block text-xs font-medium text-ink2">
                      Secret key
                    </label>
                    <input
                      id="backup-add-secret"
                      type="password"
                      className="kd-input font-mono"
                      value={secretKey}
                      onChange={(e) => setSecretKey(e.target.value)}
                      autoComplete="off"
                      required
                      disabled={adding}
                    />
                  </div>
                </>
              )}

              {kind === 'rclone' && (
                <>
                  {remotesLoading && (
                    <p className="flex items-center gap-2 text-xs text-ink3">
                      <Loader2 size={13} className="animate-spin" /> Looking for rclone remotes…
                    </p>
                  )}
                  {remotesError && (
                    <p role="alert" className="kd-badge kd-badge-bad whitespace-normal py-1.5">
                      {remotesError}
                    </p>
                  )}
                  {rcloneNoRemotes ? (
                    <div>
                      <p className="text-sm text-ink2">
                        No rclone remotes yet. Add one in a terminal, then check again.
                      </p>
                      <CommandBox command={status.rclone_config_command} />
                      <button
                        type="button"
                        className="kd-btn kd-btn-outline mt-2 px-3 py-1 text-xs"
                        onClick={() => void loadRemotes()}
                        disabled={remotesLoading}
                      >
                        {remotesLoading ? (
                          <Loader2 size={13} className="animate-spin" />
                        ) : (
                          <Plus size={13} />
                        )}
                        Check again
                      </button>
                    </div>
                  ) : (
                    <>
                      <div>
                        <label htmlFor="backup-add-remote" className="mb-1 block text-xs font-medium text-ink2">
                          Remote
                        </label>
                        <select
                          id="backup-add-remote"
                          className="kd-input font-mono"
                          value={remote}
                          onChange={(e) => setRemote(e.target.value)}
                          required
                          disabled={adding || !remotes}
                        >
                          <option value="">Choose a remote</option>
                          {(remotes ?? []).map((item) => (
                            <option key={item} value={item}>
                              {item}
                            </option>
                          ))}
                        </select>
                      </div>
                      <div>
                        <label htmlFor="backup-add-path" className="mb-1 block text-xs font-medium text-ink2">
                          Folder in the remote
                        </label>
                        <input
                          id="backup-add-path"
                          className="kd-input font-mono"
                          placeholder="kindesk"
                          value={path}
                          onChange={(e) => setPath(e.target.value)}
                          required
                          disabled={adding}
                        />
                      </div>
                    </>
                  )}
                </>
              )}

              {!rcloneNoRemotes && (
                <>
                  <div>
                    <label htmlFor="backup-add-heartbeat" className="mb-1 block text-xs font-medium text-ink2">
                      Heartbeat URL (optional)
                    </label>
                    <input
                      id="backup-add-heartbeat"
                      className="kd-input font-mono"
                      placeholder="https://…"
                      value={heartbeat}
                      onChange={(e) => setHeartbeat(e.target.value)}
                      disabled={adding}
                    />
                    <p className="mt-1 text-[11px] text-ink3">
                      Called after every successful check. Use it with Uptime Kuma or a similar
                      service.
                    </p>
                  </div>

                  {adding && (
                    <p role="status" className="flex items-start gap-2 text-xs text-ink2">
                      <Loader2 size={13} className="mt-0.5 animate-spin" />
                      Connecting and preparing this place. This can take up to 90 seconds.
                    </p>
                  )}
                </>
              )}
            </>
          )}

          {!(kind === 'rclone' && rcloneMissing) && (
            <div className="flex flex-wrap gap-2">
              {!rcloneNoRemotes && (
                <button type="submit" className="kd-btn kd-btn-primary" disabled={cannotSubmit}>
                  {adding && <Loader2 size={14} className="animate-spin" />}
                  Add this place
                </button>
              )}
              <button
                type="button"
                className="kd-btn kd-btn-outline"
                onClick={() => {
                  setOpen(false)
                  resetForm()
                }}
                disabled={adding}
              >
                Cancel
              </button>
            </div>
          )}

          {error && (
            <p role="alert" className="kd-badge kd-badge-bad whitespace-normal py-1.5">
              {error}
            </p>
          )}
        </form>
      )}
    </section>
  )
}
