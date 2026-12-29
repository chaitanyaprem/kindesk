import { useEffect, useRef, useState } from 'react'
import {
  LogOut,
  Moon,
  Plus,
  Settings,
  ShieldCheck,
  Sun,
} from 'lucide-react'
import type { Member, SystemStatus } from '../types'
import { avatarColor, monogram } from '../lib/format'
import { effectiveTheme, toggleAppearance, type EffectiveTheme, THEME_CHANGE_EVENT } from '../lib/theme'
import { Crest } from './Crest'

interface Props {
  members: Member[]
  activeMemberId: string | null
  onSelectMember: (id: string) => void
  onAddMember: () => void
  status: SystemStatus | null
  onOpenSettings: () => void
  onLogout: () => void
}

const TIER_SHORT: Record<string, string> = {
  primary: 'Primary AI server',
  secondary: 'Secondary · Local llama.cpp',
  chat_fallback: 'Chat Fallback · MedPsy-4B',
  fallback: 'Fallback · Local Ollama',
}

function memberChipLabel(member: Member, allMembers: Member[]): string {
  const parts = member.name.trim().split(/\s+/).filter(Boolean)
  const first = parts[0] ?? member.name.trim()
  if (parts.length < 2) return first
  const collidingMembers = allMembers.filter((other) => {
    const otherParts = other.name.trim().split(/\s+/).filter(Boolean)
    const otherFirst = otherParts[0] ?? other.name.trim()
    return otherFirst.toLowerCase() === first.toLowerCase()
  })
  if (collidingMembers.length <= 1) return first
  const shortLabel = `${first} ${Array.from(parts[1])[0]}.`
  const matchingShortLabels = collidingMembers.filter((other) => {
    const otherParts = other.name.trim().split(/\s+/).filter(Boolean)
    if (otherParts.length < 2) return false
    return `${otherParts[0]} ${Array.from(otherParts[1])[0]}.`.toLowerCase() === shortLabel.toLowerCase()
  })
  return matchingShortLabels.length === 1 ? shortLabel : member.name.trim()
}

export function Header({
  members,
  activeMemberId,
  onSelectMember,
  onAddMember,
  status,
  onOpenSettings,
  onLogout,
}: Props) {
  const [dark, setDark] = useState(effectiveTheme() === 'dark')
  const [shieldOpen, setShieldOpen] = useState(false)
  const shieldRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!shieldOpen) return
    const onDown = (e: MouseEvent) => {
      if (shieldRef.current && !shieldRef.current.contains(e.target as Node)) {
        setShieldOpen(false)
      }
    }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [shieldOpen])

  // Keep the Sun/Moon icon in sync with SettingsModal and OS appearance changes.
  useEffect(() => {
    const onThemeChange = (e: Event) =>
      setDark((e as CustomEvent<EffectiveTheme>).detail === 'dark')
    window.addEventListener(THEME_CHANGE_EVENT, onThemeChange)
    return () => window.removeEventListener(THEME_CHANGE_EVENT, onThemeChange)
  }, [])

  const authEnabled = status ? !status.auth.auth_disabled : true
  const activeTier = status?.llm.active_tier ?? null

  return (
    <header className="sticky top-0 z-30 border-b border-line bg-canvas/95 backdrop-blur">
      <div className="mx-auto flex max-w-7xl flex-wrap items-center gap-x-4 gap-y-2 px-4 py-2.5 sm:px-6">
        {/* Brand */}
        <div className="flex shrink-0 items-center gap-2">
          <Crest size={26} />
          <span className="font-serif text-xl tracking-tight">KinDesk</span>
        </div>

        {/* Family member pill switcher */}
        <nav
          aria-label="Family members"
          className="order-3 -mx-1 flex w-full items-center gap-1 overflow-x-auto px-1 pb-1 sm:order-none sm:mx-0 sm:w-auto sm:flex-1 sm:justify-center-safe sm:pb-0"
        >
          {members.map((m) => {
            const active = m.id === activeMemberId
            const label = memberChipLabel(m, members)
            return (
              <button
                key={m.id}
                onClick={() => onSelectMember(m.id)}
                title={m.name}
                className={`flex shrink-0 items-center gap-2 rounded-full border py-1 pl-1 pr-3 text-sm transition ${
                  active
                    ? 'border-sage/50 bg-raised text-ink shadow-sm'
                    : 'border-transparent text-ink2 hover:bg-raised hover:text-ink'
                }`}
                aria-current={active ? 'true' : undefined}
              >
                <span
                  className="flex h-7 w-7 items-center justify-center rounded-full text-[11px] font-semibold text-white"
                  style={{ backgroundColor: avatarColor(m.name, m.avatar_color) }}
                >
                  {monogram(m.name)}
                </span>
                <span
                  className={`${label.includes(' ') ? 'max-w-36' : 'max-w-28'} truncate font-medium`}
                >
                  {label}
                </span>
              </button>
            )
          })}
          <button
            onClick={onAddMember}
            className="kd-btn kd-btn-outline shrink-0 px-3 py-1 text-xs"
            title="Add a family member"
          >
            <Plus size={14} /> Add
          </button>
        </nav>

        {/* Right controls */}
        <div className="ml-auto flex shrink-0 items-center gap-1 sm:ml-0">
          {/* Local Vault & Privacy Shield popover */}
          <div className="relative" ref={shieldRef}>
            <button
              onClick={() => setShieldOpen((o) => !o)}
              className="kd-btn kd-btn-ghost px-2.5"
              aria-haspopup="dialog"
              aria-expanded={shieldOpen}
              title="Local vault & privacy"
            >
              <ShieldCheck size={17} className="text-sage" />
            </button>
            {shieldOpen && (
              <div
                role="dialog"
                aria-label="Local vault and privacy"
                className="kd-card absolute right-0 z-40 mt-2 w-80 max-w-[calc(100vw-2rem)] p-4 text-sm shadow-xl"
              >
                <p className="flex items-center gap-2 font-serif text-base">
                  <ShieldCheck size={16} className="text-sage" />
                  Local Vault &amp; Privacy
                </p>
                <dl className="mt-3 space-y-2.5 text-[13px]">
                  <div>
                    <dt className="text-ink3">Vault path (Linux)</dt>
                    <dd className="break-all font-mono text-xs text-ink2">
                      {status?.vault.path ?? '—'}
                    </dd>
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    <span className="kd-badge kd-badge-ok font-mono">
                      dirs {status?.vault.dir_mode ?? '700'}
                    </span>
                    <span className="kd-badge kd-badge-ok font-mono">
                      files dir {status?.vault.files_dir_mode ?? '700'}
                    </span>
                    <span className="kd-badge kd-badge-ok font-mono">
                      db {status?.vault.db_mode ?? '600'}
                    </span>
                  </div>
                  <div>
                    <dt className="text-ink3">Storage engine</dt>
                    <dd className="text-ink2">SQLite WAL mode · foreign keys ON</dd>
                  </div>
                  <div>
                    <dt className="text-ink3">Network policy</dt>
                    <dd className="text-ink2">
                      Strict CSP <span className="font-mono text-xs">connect-src 'self'</span>{' '}
                      — zero external calls
                    </dd>
                  </div>
                  <div>
                    <dt className="text-ink3">Cloud uploads</dt>
                    <dd className="font-medium text-sage">0 B — everything stays local</dd>
                  </div>
                  <div>
                    <dt className="text-ink3">Active LLM tier</dt>
                    <dd className="text-ink2">
                      {activeTier === 'primary' && status?.llm.primary.label === 'Your AI server' ? 'Your AI server' : activeTier ? (TIER_SHORT[activeTier] ?? activeTier) : 'Probing router…'}
                    </dd>
                  </div>
                </dl>
                <button
                  onClick={() => {
                    setShieldOpen(false)
                    onOpenSettings()
                  }}
                  className="kd-btn kd-btn-outline mt-3 w-full py-1.5 text-xs"
                >
                  <Settings size={14} /> Open Settings
                </button>
              </div>
            )}
          </div>

          {/* 2-state dark/light comfort toggle */}
          <button
            onClick={() => toggleAppearance()}
            className="kd-btn kd-btn-ghost px-2.5"
            title={dark ? 'Switch to light paper' : 'Switch to botanical dark'}
            aria-label="Toggle appearance"
          >
            {dark ? <Sun size={17} /> : <Moon size={17} />}
          </button>

          <button
            onClick={onOpenSettings}
            className="kd-btn kd-btn-ghost px-2.5"
            title="Settings"
            aria-label="Settings"
          >
            <Settings size={17} />
          </button>

          {authEnabled && (
            <button
              onClick={onLogout}
              className="kd-btn kd-btn-ghost px-2.5"
              title="Log out"
              aria-label="Log out"
            >
              <LogOut size={17} />
            </button>
          )}
        </div>
      </div>
    </header>
  )
}
