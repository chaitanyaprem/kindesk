import { useEffect, useState, type ReactNode } from 'react'
import {
  Database,
  Loader2,
  Monitor,
  Moon,
  RefreshCw,
  Server,
  ShieldCheck,
  Sun,
  Trash2,
  X,
} from 'lucide-react'
import type { SystemStatus, TierName } from '../types'
import { ApiError, clearDemoData, getSystemStatus, resetDemoFamily } from '../lib/api'
import { getThemeMode, setThemeMode, type ThemeMode } from '../lib/theme'
import { AiServerSettings } from './AiServerSettings'

interface Props {
  onClose: () => void
  /** Closes Settings and opens the Backups page. */
  onOpenBackups: () => void
  /** Called after demo reset/clear so App reloads members + status. */
  onDataChanged: () => void
}

const TIER_ROWS: { key: TierName; title: string; where: string; optional?: boolean }[] = [
  { key: 'primary', title: 'Primary', where: 'Default server' },
  { key: 'secondary', title: 'Secondary', where: 'Local llama.cpp :8103' },
  { key: 'chat_fallback', title: 'Chat fallback', where: 'MedPsy · chat only', optional: true },
  { key: 'fallback', title: 'Fallback', where: 'Local Ollama :11434' },
]

function SectionTitle({ children }: { children: ReactNode }) {
  return (
    <h2 className="text-[11px] font-semibold uppercase tracking-[0.18em] text-ink3">
      {children}
    </h2>
  )
}

export function SettingsModal({ onClose, onOpenBackups, onDataChanged }: Props) {
  const [mode, setMode] = useState<ThemeMode>(getThemeMode())
  const [status, setStatus] = useState<SystemStatus | null>(null)
  const [refreshing, setRefreshing] = useState(false)
  const [demoBusy, setDemoBusy] = useState<'reset' | 'clear' | null>(null)
  const [demoFeedback, setDemoFeedback] = useState<string | null>(null)
  const [demoError, setDemoError] = useState<string | null>(null)
  const [customAiServer, setCustomAiServer] = useState(false)

  // Close on Escape.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  async function refresh() {
    setRefreshing(true)
    try {
      setStatus(await getSystemStatus())
    } catch {
      /* keep previous snapshot */
    } finally {
      setRefreshing(false)
    }
  }

  useEffect(() => {
    void refresh()
  }, [])

  async function runDemo(kind: 'reset' | 'clear') {
    setDemoBusy(kind)
    setDemoError(null)
    setDemoFeedback(null)
    try {
      if (kind === 'reset') {
        const r = await resetDemoFamily()
        setDemoFeedback(
          `Seeded synthetic demo family: ${r.members.length} members · ${r.documents} documents · ${r.biomarkers} biomarkers.`,
        )
      } else {
        const r = await clearDemoData()
        setDemoFeedback(`Removed ${r.cleared} demo member${r.cleared === 1 ? '' : 's'} and their files.`)
      }
      onDataChanged()
      await refresh()
    } catch (err) {
      setDemoError(err instanceof ApiError ? err.message : 'Demo operation failed.')
    } finally {
      setDemoBusy(null)
    }
  }

  const llm = status?.llm ?? null
  const backupsAvailable =
    status?.backups?.available === true && status?.logos?.logos_mode !== true

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/55 p-4 backdrop-blur-sm sm:p-8"
      role="dialog"
      aria-modal="true"
      aria-label="Settings"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className="kd-card w-full max-w-2xl p-6 shadow-2xl">
        <div className="flex items-center justify-between">
          <h1 className="font-serif text-2xl tracking-tight">Settings</h1>
          <button className="kd-btn kd-btn-ghost px-2.5" onClick={onClose} aria-label="Close settings">
            <X size={17} />
          </button>
        </div>

        {/* ---------------------------------------------------- Appearance */}
        <section className="mt-6">
          <SectionTitle>Appearance</SectionTitle>
          <div className="mt-2 flex gap-1 rounded-full border border-line bg-canvas p-1">
            {(
              [
                ['system', 'System', Monitor],
                ['light', 'Light', Sun],
                ['dark', 'Dark', Moon],
              ] as const
            ).map(([value, label, Icon]) => (
              <button
                key={value}
                className={`flex flex-1 items-center justify-center gap-1.5 rounded-full px-3 py-1.5 text-sm font-medium transition ${
                  mode === value ? 'kd-tab-active shadow-sm' : 'text-ink2 hover:text-ink'
                }`}
                onClick={() => {
                  setThemeMode(value)
                  setMode(value)
                }}
              >
                <Icon size={14} /> {label}
              </button>
            ))}
          </div>
          <p className="mt-2 text-xs text-ink3">
            1-Page Print Brief always exports on light paper.
          </p>
        </section>

        {/* ---------------------------------------------------------- AI server */}
        <AiServerSettings
          onChanged={() => {
            void refresh()
            onDataChanged()
          }}
          onCustomChange={setCustomAiServer}
        />

        {/* ------------------------------------------------- AI server status */}
        <section className="mt-6">
          <div className="flex items-center justify-between">
            <SectionTitle>AI server status</SectionTitle>
            <button
              className="kd-btn kd-btn-ghost px-2.5 py-1 text-xs"
              onClick={() => void refresh()}
              disabled={refreshing}
            >
              {refreshing ? (
                <Loader2 size={13} className="animate-spin" />
              ) : (
                <RefreshCw size={13} />
              )}
              Refresh
            </button>
          </div>
          <div className="mt-2 space-y-2">
            {!llm && (
              <p className="flex items-center gap-2 text-sm text-ink3">
                <Loader2 size={13} className="animate-spin" /> Probing tiers…
              </p>
            )}
            {TIER_ROWS.filter(({ key, optional }) => !optional || Boolean(llm?.[key])).map(({ key, title, where }) => {
              const probe = llm?.[key]
              const online = probe?.status === 'online'
              const isActive = llm?.active_tier === key
              const displayTitle = customAiServer && key === 'primary' ? 'Your AI server' : title
              const displayWhere =
                customAiServer && key === 'primary' ? 'Configured in Settings' : where
              return (
                <div
                  key={key}
                  className={`rounded-xl border p-3 ${isActive ? 'border-sage/50 bg-raised' : 'border-line'}`}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <Server size={14} className={online ? 'text-sage' : 'text-ink3'} />
                    <span className="text-sm font-semibold">{displayTitle}</span>
                    <span className="text-xs text-ink3">{displayWhere}</span>
                    {isActive && <span className="kd-badge kd-badge-ok">ACTIVE TIER</span>}
                    <span
                      className={`kd-badge ml-auto ${online ? 'kd-badge-ok' : probe?.status === 'not_probed' ? 'kd-badge-neutral' : 'kd-badge-warn'}`}
                    >
                      {probe?.status === 'not_probed' ? 'not probed' : probe?.status ?? 'unknown'}
                    </span>
                  </div>
                  <div className="mt-1.5 flex flex-wrap gap-x-4 gap-y-1 text-xs text-ink2">
                    <span className="font-mono">{probe?.url ?? '—'}</span>
                    <span>model: <span className="font-mono">{probe?.model ?? '—'}</span></span>
                    {typeof probe?.latency_ms === 'number' && (
                      <span className="font-mono">{probe.latency_ms} ms</span>
                    )}
                    {probe?.error && (
                      <span className="text-[var(--kd-warn)]" title={probe.error}>
                        {probe.error.slice(0, 60)}
                      </span>
                    )}
                  </div>
                </div>
              )
            })}
            {llm?.last_failover_at && (
              <p className="text-xs text-ink3">
                Last failover: {llm.last_failover_at}
                {llm.last_failover_reason ? ` · ${llm.last_failover_reason}` : ''}
              </p>
            )}
          </div>
        </section>

        {/* ------------------------------------------ Local Linux Vault */}
        <section className="mt-6">
          <SectionTitle>Local Linux Vault Status</SectionTitle>
          <div className="mt-2 rounded-xl border border-line p-3.5 text-sm">
            <p className="flex items-center gap-2 font-medium">
              <Database size={14} className="text-sage" /> Vault path
            </p>
            <p className="mt-1 break-all font-mono text-xs text-ink2">
              {status?.vault.path ?? '—'}
            </p>
            <div className="mt-2.5 flex flex-wrap gap-1.5">
              <span className="kd-badge kd-badge-ok font-mono" title="Directory permissions">
                dirs {status?.vault.dir_mode ?? '700'}
              </span>
              <span className="kd-badge kd-badge-ok font-mono" title="File permissions">
                files dir {status?.vault.files_dir_mode ?? '700'}
              </span>
              <span className="kd-badge kd-badge-ok font-mono" title="SQLite database permissions">
                db {status?.vault.db_mode ?? '600'}
              </span>
              <span className="kd-badge kd-badge-neutral">SQLite WAL</span>
            </div>
            <div className="mt-2.5 grid grid-cols-2 gap-2 text-xs text-ink2">
              <p>
                Members: <strong>{status?.counts.members ?? '—'}</strong>
              </p>
              <p>
                Documents: <strong>{status?.counts.documents ?? '—'}</strong>
              </p>
            </div>
            <p className="mt-2.5 flex items-center gap-2 border-t border-line pt-2.5 text-xs text-ink3">
              <ShieldCheck size={13} className="text-sage" />
              Strict CSP <span className="font-mono">connect-src 'self'</span> ·{' '}
              {backupsAvailable ? (
                <strong className="text-sage">No cloud uploads except backups you set up</strong>
              ) : (
                <strong className="text-sage">0 B cloud uploads</strong>
              )}
            </p>
          </div>
        </section>

        {/* -------------------------------------------------------- Backups */}
        {backupsAvailable && (
          <section className="mt-6">
            <SectionTitle>Backups</SectionTitle>
            <div className="mt-2 flex flex-wrap items-center justify-between gap-2 rounded-xl border border-line p-3.5 text-sm">
              <p className={status?.backups?.attention ? 'text-[var(--kd-warn)]' : 'text-ink2'}>
                {status?.backups?.attention
                  ? 'Backups need attention'
                  : status?.backups?.configured
                    ? 'Backups are on'
                    : 'Backups are not set up'}
              </p>
              <button
                type="button"
                className="kd-btn kd-btn-outline px-3 py-1 text-xs"
                onClick={onOpenBackups}
              >
                Open backups
              </button>
            </div>
          </section>
        )}

        {/* ------------------------------------------ Logos Sync Engine */}
        {status?.logos?.logos_mode && (
          <section className="mt-6">
            <SectionTitle>Logos Sync Engine</SectionTitle>
            <div className="mt-2 rounded-xl border border-line p-3.5 text-sm">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="kd-badge kd-badge-ok">Logos mode</span>
                {status.logos.uds_enabled && (
                  <span className="kd-badge kd-badge-ok">UDS control</span>
                )}
              </div>
              <div className="mt-2.5 grid grid-cols-2 gap-2 text-xs text-ink2">
                <p>
                  Events: <strong>{status.logos.sync_events_count}</strong>{' '}
                  <span className="font-mono">(seq {status.logos.latest_sync_seq})</span>
                </p>
                <p>
                  Deferred: <strong>{status.logos.deferred_events_count}</strong>
                </p>
                <p>
                  Tombstones: <strong>{status.logos.tombstones_count}</strong>
                </p>
                <p>
                  Blobs: <strong>{status.logos.blob_refs_count}</strong>
                </p>
              </div>
            </div>
          </section>
        )}

        {/* ------------------------------------------ Sample Demo Family */}
        <section className="mt-6">
          <SectionTitle>Sample Demo Family</SectionTitle>
          <p className="mt-1.5 text-xs text-ink3">
            100% synthetic Aarav &amp; Priya profiles with generated lab pages and teaching
            CXR/ECG images — no real PHI anywhere.
          </p>
          <div className="mt-2.5 flex flex-wrap gap-2">
            <button
              className="kd-btn kd-btn-outline"
              disabled={demoBusy !== null}
              onClick={() => void runDemo('reset')}
            >
              {demoBusy === 'reset' ? (
                <Loader2 size={14} className="animate-spin" />
              ) : (
                <RefreshCw size={14} />
              )}
              Reset Demo Family
            </button>
            <button
              className="kd-btn kd-btn-danger"
              disabled={demoBusy !== null}
              onClick={() => void runDemo('clear')}
            >
              {demoBusy === 'clear' ? (
                <Loader2 size={14} className="animate-spin" />
              ) : (
                <Trash2 size={14} />
              )}
              Clear Demo Data
            </button>
          </div>
          {demoFeedback && (
            <p className="kd-badge kd-badge-ok mt-2.5 whitespace-normal py-1.5">{demoFeedback}</p>
          )}
          {demoError && (
            <p role="alert" className="kd-badge kd-badge-bad mt-2.5 whitespace-normal py-1.5">
              {demoError}
            </p>
          )}
        </section>

        {/* ------------------------------------------------ HAI-DEF notice */}
        <footer className="mt-6 border-t border-line pt-4">
          <p className="text-[11px] leading-relaxed text-ink3">
            <strong className="text-ink2">HAI-DEF &amp; Medical Notice:</strong> KinDesk is a
            100% local, educational health organizer aligned with HAI-DEF principles. It helps a
            household understand its own records and prepare for clinic visits — it does not
            diagnose, treat, or provide emergency care. Always consult a qualified clinician for
            medical decisions. In an emergency, call your local emergency number (India 112/108,
            US/Canada 911, UK 999).
          </p>
        </footer>
      </div>
    </div>
  )
}
