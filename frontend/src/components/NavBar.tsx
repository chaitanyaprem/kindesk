import type { SystemStatus } from '../types'

export type RouteName =
  | 'overview'
  | 'timeline'
  | 'reports'
  | 'labs'
  | 'profile'
  | 'ask'
  | 'backups'

interface Props {
  route: RouteName
  onNavigate: (path: string) => void
  status: SystemStatus | null
  onOpenSettings: () => void
}

const TABS: { key: RouteName; path: string; label: string }[] = [
  { key: 'overview', path: '/', label: 'Overview' },
  { key: 'timeline', path: '/timeline', label: 'Timeline' },
  { key: 'reports', path: '/reports', label: 'Reports & Scans' },
  { key: 'labs', path: '/labs', label: 'Lab Trends' },
  { key: 'profile', path: '/profile', label: 'Clinical Profile' },
  { key: 'ask', path: '/ask', label: 'Ask KinDesk' },
]

function tierPill(status: SystemStatus | null): {
  text: string
  tone: 'ok' | 'warn' | 'neutral'
  title: string
} {
  const llm = status?.llm
  const tier = llm?.active_tier
  if (!tier) {
    return {
      text: 'Local LLM router',
      tone: 'neutral',
      title: 'Checking the AI servers…',
    }
  }
  const probe = llm?.[tier]
  const online = probe?.status === 'online'
  const names: Record<string, string> = {
    primary: probe?.label === 'Your AI server' ? 'Your AI server' : 'Primary AI server',
    secondary: 'Secondary AI server',
    chat_fallback: 'Chat Fallback · MedPsy-4B',
    fallback: 'Fallback · Local Ollama',
  }
  return {
    text: names[tier] ?? tier,
    tone: tier === 'primary' && online ? 'ok' : 'warn',
    title: online
      ? `${names[tier]} — online · ${probe?.latency_ms ?? '?'} ms`
      : `${names[tier]} — failover active`,
  }
}

export function NavBar({ route, onNavigate, status, onOpenSettings }: Props) {
  const pill = tierPill(status)
  const dotClass =
    pill.tone === 'ok'
      ? 'bg-sage'
      : pill.tone === 'warn'
        ? 'bg-[var(--kd-warn)]'
        : 'bg-ink3'

  return (
    <div className="mx-auto flex max-w-7xl flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3 sm:px-6">
      <nav aria-label="Views" className="flex items-center gap-1 rounded-full border border-line bg-card p-1">
        {TABS.map((tab) => (
          <button
            key={tab.key}
            onClick={() => onNavigate(tab.path)}
            className={`rounded-full px-4 py-1.5 text-sm font-medium transition ${
              route === tab.key
                ? 'kd-tab-active shadow-sm'
                : 'text-ink2 hover:text-ink'
            }`}
            aria-current={route === tab.key ? 'page' : undefined}
          >
            {tab.label}
          </button>
        ))}
      </nav>

      <div className="ml-auto flex items-center gap-3">
        <span className="hidden text-xs text-ink3 lg:inline">
          Private family organizer · Not a substitute for a doctor
        </span>
        <button
          onClick={onOpenSettings}
          className={`kd-badge ${
            pill.tone === 'ok'
              ? 'kd-badge-ok'
              : pill.tone === 'warn'
                ? 'kd-badge-warn'
                : 'kd-badge-neutral'
          } cursor-pointer`}
          title={pill.title}
        >
          <span className={`h-2 w-2 rounded-full ${dotClass}`} aria-hidden="true" />
          {pill.text}
        </button>
      </div>
    </div>
  )
}
