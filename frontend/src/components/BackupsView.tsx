import { useCallback, useEffect, useRef, useState } from 'react'
import { Loader2 } from 'lucide-react'
import type { BackupStatus } from '../types'
import { ApiError, getBackups } from '../lib/api'
import { BackupKeyStep } from './BackupKeyStep'
import { BackupDestinationCard } from './BackupDestinationCard'
import { BackupAddPlace } from './BackupAddPlace'
import { BackupScheduleForm } from './BackupScheduleForm'
import { BackupRestorePanel } from './BackupRestorePanel'
import { CommandBox } from './CommandBox'

const RESTORE_COMMAND = '.venv/bin/python -m backend.backup_cli restore --destination "<name>"'

function messageOf(err: unknown, fallback: string): string {
  return err instanceof ApiError ? err.message : fallback
}

interface Props {
  /** Called when attention or the configured state changes. */
  onFlagsChanged?: () => void
}

export function BackupsView({ onFlagsChanged }: Props) {
  const [status, setStatus] = useState<BackupStatus | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const aliveRef = useRef(true)

  useEffect(() => {
    aliveRef.current = true
    return () => {
      aliveRef.current = false
    }
  }, [])

  // Set while KinDesk restarts: in-flight or future status reads are ignored so
  // a failed request never shows an error or reverts the restart notice.
  const restartingRef = useRef(false)

  const refresh = useCallback(async () => {
    try {
      const next = await getBackups()
      if (!aliveRef.current || restartingRef.current) return
      restartingRef.current = next.restore.state === 'restarting'
      setStatus(next)
      setLoadError(null)
    } catch (err) {
      if (!aliveRef.current || restartingRef.current) return
      setLoadError((prev) => prev ?? messageOf(err, 'Could not load backups.'))
    }
  }, [])

  useEffect(() => {
    void refresh()
  }, [refresh])

  // Every 2 s while a backup, test or restore check is running, otherwise every
  // 30 s. While KinDesk restarts no request is made here: the restore panel
  // waits for it quietly.
  const running = status?.running != null
  const restoreState = status?.restore.state ?? 'none'
  useEffect(() => {
    if (restoreState === 'restarting') return
    const fast = running || restoreState === 'preparing'
    const id = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refresh()
    }, fast ? 2000 : 30000)
    return () => window.clearInterval(id)
  }, [running, restoreState, refresh])

  const applyStatus = useCallback((next: BackupStatus) => {
    restartingRef.current = next.restore.state === 'restarting'
    setLoadError(null)
    setStatus(next)
  }, [])

  // Tell App when the flags it shows (attention, configured) change — not every poll.
  const flagsRef = useRef<string | null>(null)
  useEffect(() => {
    if (!status || status.restore.state === 'restarting') return
    const configured =
      status.key === 'ready' &&
      status.destinations.some((destination) => destination.enabled) &&
      status.schedule.enabled
    const flags = `${status.attention}|${configured}`
    if (flagsRef.current === flags) return
    flagsRef.current = flags
    onFlagsChanged?.()
  }, [status, onFlagsChanged])

  if (!status) {
    return (
      <div className="mx-auto max-w-5xl px-4 pb-16 sm:px-6">
        <h1 className="font-serif text-2xl tracking-tight">Backups</h1>
        {loadError ? (
          <p role="alert" className="kd-badge kd-badge-bad mt-4 whitespace-normal py-2">
            {loadError}
          </p>
        ) : (
          <p className="mt-4 flex items-center gap-2 text-sm text-ink3">
            <Loader2 size={15} className="animate-spin" /> Loading backups…
          </p>
        )}
      </div>
    )
  }

  const header = (
    <header>
      <h1 className="font-serif text-2xl tracking-tight">Backups</h1>
      <p className="mt-1 text-sm text-ink2">
        Keep an encrypted copy of your family&apos;s records somewhere else.
      </p>
    </header>
  )

  if (status.tools.restic === null) {
    return (
      <div className="mx-auto max-w-5xl space-y-6 px-4 pb-16 sm:px-6">
        {header}
        <BackupRestorePanel status={status} onStatus={applyStatus} />
        <section className="kd-card p-5" aria-labelledby="backup-restic-heading">
          <h2 id="backup-restic-heading" className="font-serif text-lg tracking-tight">
            restic is needed
          </h2>
          <p className="mt-1.5 text-sm text-ink2">
            KinDesk uses restic to make encrypted backups. Install it, then reload this page.
          </p>
          <CommandBox command="sudo apt install restic" />
        </section>
      </div>
    )
  }

  if (status.key !== 'ready') {
    return (
      <div className="mx-auto max-w-5xl space-y-6 px-4 pb-16 sm:px-6">
        {header}
        <BackupRestorePanel status={status} onStatus={applyStatus} />
        <BackupKeyStep
          keyState={status.key}
          hasDestinations={status.destinations.length > 0}
          onStatus={applyStatus}
          onRefresh={refresh}
        />
        <IncludedSection />
      </div>
    )
  }

  return (
    <div className="mx-auto max-w-5xl space-y-6 px-4 pb-16 sm:px-6">
      {header}
      <BackupRestorePanel status={status} onStatus={applyStatus} />
      {loadError && (
        <p role="alert" className="kd-badge kd-badge-bad whitespace-normal py-1.5">
          {loadError}
        </p>
      )}

      <section aria-labelledby="backup-places-heading">
        <h2 id="backup-places-heading" className="font-serif text-lg tracking-tight">
          {status.destinations.length === 0 ? 'Step 2 · Where backups go' : 'Where backups go'}
        </h2>
        {status.destinations.length === 0 ? (
          <p className="mt-1.5 text-sm text-ink3">
            No places yet. Add one below to start.
          </p>
        ) : (
          <div className="mt-3 space-y-3">
            {status.destinations.map((destination) => (
              <BackupDestinationCard
                key={destination.id}
                destination={destination}
                running={status.running}
                restore={status.restore}
                passphraseRequired={status.passphrase_required}
                onStatus={applyStatus}
              />
            ))}
          </div>
        )}
      </section>

      <BackupAddPlace status={status} onStatus={applyStatus} />

      <BackupScheduleForm status={status} onStatus={applyStatus} />

      <section className="kd-card p-5" aria-labelledby="backup-restore-heading">
        <h2 id="backup-restore-heading" className="font-serif text-lg tracking-tight">
          Restoring
        </h2>
        <p className="mt-1.5 text-sm text-ink2">
          Restoring is done with the Restore button on a backup under Show backups above. If
          KinDesk does not start, restore from a terminal instead. Run it in the KinDesk folder.
          Use the name of a place from above in place of{' '}
          <span className="font-mono">&lt;name&gt;</span>. To pick an older backup, add{' '}
          <span className="font-mono">--snapshot &lt;id&gt;</span> with the short id shown under
          Show backups.
        </p>
        <CommandBox command={RESTORE_COMMAND} />
      </section>

      <IncludedSection />
    </div>
  )
}

function IncludedSection() {
  return (
    <section className="kd-card p-5" aria-labelledby="backup-included-heading">
      <h2 id="backup-included-heading" className="font-serif text-lg tracking-tight">
        What is included
      </h2>
      <p className="mt-1.5 text-sm text-ink2">
        All records, chat history, reports, scans and in-app settings.
      </p>
      <p className="mt-1 text-sm text-ink2">
        Not included: the <span className="font-mono">.env</span> file, the app itself and AI
        models.
      </p>
    </section>
  )
}
