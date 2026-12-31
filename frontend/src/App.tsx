import { useCallback, useEffect, useState } from 'react'
import { AlertTriangle, Loader2 } from 'lucide-react'
import type { Member, MemberOverview, ProfileTab, SystemStatus } from './types'
import {
  getAuthStatus,
  getOverview,
  getSystemStatus,
  listMembers,
  logout as apiLogout,
  registerUnauthorizedHandler,
  reportActivity,
} from './lib/api'
import { LoginGate } from './components/LoginGate'
import { Header } from './components/Header'
import { NavBar, type RouteName } from './components/NavBar'
import { OverviewView } from './components/OverviewView'
import { TimelineView } from './components/TimelineView'
import { ReportsStudioView } from './components/ReportsStudioView'
import { LabsView } from './components/LabsView'
import { ClinicalProfileView } from './components/ClinicalProfileView'
import { AskKinDeskView } from './components/AskKinDeskView'
import { PrintBriefView } from './components/PrintBriefView'
import { BackupsView } from './components/BackupsView'
import { SettingsModal } from './components/SettingsModal'
import { MemberModal } from './components/MemberModal'
import { UploadModal } from './components/UploadModal'

// ---------------------------------------------------------------------------
// Lightweight History API routing: / · /timeline · /reports · /ask · /print-brief/:id
// Deep links carry their selection in the query string so back/forward works.
// ---------------------------------------------------------------------------

type Route =
  | { name: 'overview' }
  | {
      name: 'timeline'
      year: string | null
      scenarioId: number | null
      conditionId: number | null
    }
  | {
      name: 'reports'
      docId: string | null
      scenarioId: number | null
      conditionId: number | null
    }
  | { name: 'labs'; key: string | null }
  | { name: 'profile'; tab: ProfileTab | null; itemId: number | null }
  | { name: 'ask' }
  | { name: 'backups' }
  | { name: 'print'; memberId: string }

const PROFILE_TABS: ProfileTab[] = [
  'medications',
  'allergies',
  'conditions',
  'vitals',
  'vaccinations',
]

/** Positive integer query param (`scenario_id`, `id`), else null. */
function parseId(value: string | null): number | null {
  if (!value) return null
  const parsed = Number(value)
  return Number.isInteger(parsed) && parsed > 0 ? parsed : null
}

function parseRoute(path: string): Route {
  const qIndex = path.indexOf('?')
  const pathname = qIndex === -1 ? path : path.slice(0, qIndex)
  const query = qIndex === -1 ? '' : path.slice(qIndex + 1)
  const params = new URLSearchParams(query)
  const brief = /^\/print-brief\/([^/?#]+)/.exec(pathname)
  if (brief) return { name: 'print', memberId: decodeURIComponent(brief[1]) }
  if (pathname.startsWith('/timeline')) {
    // /timeline?year=2025&scenario_id=3&condition_id=7 pre-selects a year /
    // episode / condition lens.
    const year = params.get('year')
    return {
      name: 'timeline',
      year: year && year.trim() ? year : null,
      scenarioId: parseId(params.get('scenario_id')),
      conditionId: parseId(params.get('condition_id')),
    }
  }
  if (pathname.startsWith('/reports')) {
    // /reports?doc=<id>&scenario_id=3&condition_id=7 pre-selects a document /
    // episode / condition.
    const doc = params.get('doc')
    return {
      name: 'reports',
      docId: doc && doc.trim() ? doc : null,
      scenarioId: parseId(params.get('scenario_id')),
      conditionId: parseId(params.get('condition_id')),
    }
  }
  if (pathname.startsWith('/labs')) {
    // /labs?key=<encoded parameter key> pre-selects a parameter.
    const key = params.get('key')
    return { name: 'labs', key: key && key.trim() ? key : null }
  }
  if (pathname.startsWith('/profile')) {
    // /profile?tab=medications&id=7 pre-selects a tab and highlights one row.
    const tab = params.get('tab')
    return {
      name: 'profile',
      tab: PROFILE_TABS.find((candidate) => candidate === tab) ?? null,
      itemId: parseId(params.get('id')),
    }
  }
  if (pathname.startsWith('/ask')) return { name: 'ask' }
  if (pathname.startsWith('/backups')) return { name: 'backups' }
  return { name: 'overview' }
}

const ACTIVE_MEMBER_KEY = 'kindesk.activeMember'

export default function App() {
  const [phase, setPhase] = useState<'boot' | 'login' | 'app'>('boot')
  const [closedNotice, setClosedNotice] = useState<string | null>(null)
  const [route, setRoute] = useState<Route>(
    parseRoute(window.location.pathname + window.location.search),
  )

  const [members, setMembers] = useState<Member[]>([])
  const [activeMemberId, setActiveMemberId] = useState<string | null>(
    () => localStorage.getItem(ACTIVE_MEMBER_KEY),
  )
  const [overview, setOverview] = useState<MemberOverview | null>(null)
  const [overviewLoading, setOverviewLoading] = useState(false)
  const [status, setStatus] = useState<SystemStatus | null>(null)

  const [settingsOpen, setSettingsOpen] = useState(false)
  const [memberModal, setMemberModal] = useState<{ open: boolean; member: Member | null }>({
    open: false,
    member: null,
  })
  const [uploadModal, setUploadModal] = useState<{
    open: boolean
    kind: 'lab_pdf' | 'scan' | 'dicom' | null
  }>({ open: false, kind: null })

  const [selectedDocId, setSelectedDocId] = useState<string | null>(null)
  const [docsVersion, setDocsVersion] = useState(0)
  const [dataVersion, setDataVersion] = useState(0)
  const [chatVersion, setChatVersion] = useState(0)
  const [pendingQuestion, setPendingQuestion] = useState<string | null>(null)

  const navigate = useCallback((path: string) => {
    window.history.pushState({}, '', path)
    setRoute(parseRoute(path))
    window.scrollTo({ top: 0 })
  }, [])

  useEffect(() => {
    const onPop = () => setRoute(parseRoute(window.location.pathname + window.location.search))
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [])

  // A /reports?doc=… deep link (Timeline, Overview, Labs, back/forward) must
  // select that document — the URL is the source of truth for the selection.
  useEffect(() => {
    if (route.name === 'reports' && route.docId) setSelectedDocId(route.docId)
  }, [route])

  // ------------------------------------------------------------ boot & auth
  const enterApp = useCallback(async () => {
    try {
      const [memberList, systemStatus] = await Promise.all([listMembers(), getSystemStatus()])
      setMembers(memberList)
      setStatus(systemStatus)
      setActiveMemberId((prev) => {
        const valid = prev && memberList.some((m) => m.id === prev) ? prev : memberList[0]?.id ?? null
        if (valid) localStorage.setItem(ACTIVE_MEMBER_KEY, valid)
        return valid
      })
      setClosedNotice(null)
      setPhase('app')
    } catch {
      setPhase('login')
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    getAuthStatus()
      .then((auth) => {
        if (cancelled) return
        if (auth.authenticated || auth.auth_disabled) void enterApp()
        else setPhase('login')
      })
      .catch(() => {
        if (!cancelled) setPhase('login')
      })
    return () => {
      cancelled = true
    }
  }, [enterApp])

  // Every way out of the app takes the family's records off the screen.
  const leaveApp = useCallback(
    (notice: string | null = null) => {
      setClosedNotice(notice)
      setPhase('login')
      setMembers([])
      setOverview(null)
      setStatus(null)
      setActiveMemberId(null)
      setSelectedDocId(null)
      setPendingQuestion(null)
      setSettingsOpen(false)
      setMemberModal({ open: false, member: null })
      setUploadModal({ open: false, kind: null })
      navigate('/')
    },
    [navigate],
  )

  // Session expiry (401 anywhere) → clean transition back to the login gate.
  useEffect(() => registerUnauthorizedHandler(() => leaveApp()), [leaveApp])

  // In Basecamp, locking the vault stops the engine, so this tab gets network
  // errors rather than a 401. Watch for that: a locked vault must not leave
  // records on screen. The engine is on this computer, so a failed check means
  // it stopped; a self-hosted server may just be briefly out of reach.
  const inBasecamp = status?.logos?.logos_mode === true
  useEffect(() => {
    if (phase !== 'app' || !inBasecamp) return
    let stopped = false
    let checking = false
    const check = async () => {
      if (checking) return
      checking = true
      for (let attempt = 0; attempt < 2; attempt += 1) {
        const answered = await fetch('/api/auth/status', {
          credentials: 'include',
          cache: 'no-store',
          signal: AbortSignal.timeout(5000),
        }).then(
          () => true,
          (err: unknown) => err instanceof DOMException && err.name === 'TimeoutError',
        )
        if (stopped || answered) break
        if (attempt === 1) {
          leaveApp('KinDesk is locked. Unlock it in Logos Basecamp, then open it from there.')
        } else {
          await new Promise((resolve) => window.setTimeout(resolve, 500))
        }
      }
      checking = false
    }
    let reportedAt = 0
    const onInput = () => {
      if (Date.now() - reportedAt < 60_000) return
      reportedAt = Date.now()
      reportActivity().catch(() => undefined)
    }
    const inputs = ['pointerdown', 'keydown', 'wheel', 'touchstart'] as const
    for (const name of inputs) window.addEventListener(name, onInput, { passive: true })
    const timer = window.setInterval(() => void check(), 2000)
    const onVisible = () => {
      if (document.visibilityState === 'visible') void check()
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      stopped = true
      for (const name of inputs) window.removeEventListener(name, onInput)
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [phase, inBasecamp, leaveApp])

  // ------------------------------------------------------------- data loads
  const refreshAll = useCallback(async () => {
    try {
      const [memberList, systemStatus] = await Promise.all([listMembers(), getSystemStatus()])
      setMembers(memberList)
      setStatus(systemStatus)
      setActiveMemberId((prev) => {
        const valid = prev && memberList.some((m) => m.id === prev) ? prev : memberList[0]?.id ?? null
        if (valid) localStorage.setItem(ACTIVE_MEMBER_KEY, valid)
        return valid
      })
      setDataVersion((v) => v + 1)
    } catch {
      /* transient — keep current snapshot */
    }
  }, [])

  const refreshCounts = useCallback(() => {
    getSystemStatus()
      .then(setStatus)
      .catch(() => undefined)
  }, [])

  // Coming back to the tab after a long break: pick up any change in status.
  useEffect(() => {
    if (phase !== 'app') return
    let hiddenAt: number | null = null
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') {
        hiddenAt = Date.now()
      } else if (hiddenAt !== null) {
        if (Date.now() - hiddenAt > 5 * 60 * 1000) refreshCounts()
        hiddenAt = null
      }
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => document.removeEventListener('visibilitychange', onVisibility)
  }, [phase, refreshCounts])

  const onCountChanged = useCallback(() => {
    refreshCounts()
    setDataVersion((v) => v + 1)
  }, [refreshCounts])

  const activeMember = members.find((m) => m.id === activeMemberId) ?? null

  useEffect(() => {
    if (phase !== 'app' || !activeMemberId) {
      setOverview(null)
      return
    }
    let cancelled = false
    setOverviewLoading(true)
    getOverview(activeMemberId)
      .then((ov) => {
        if (!cancelled) setOverview(ov)
      })
      .catch(() => {
        if (!cancelled) setOverview(null)
      })
      .finally(() => {
        if (!cancelled) setOverviewLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [phase, activeMemberId, members.length, dataVersion])

  // Another person's page starts at the top, however far down the last one was.
  useEffect(() => {
    window.scrollTo({ top: 0, behavior: 'instant' })
  }, [activeMemberId])

  const selectMember = useCallback(
    (id: string) => {
      // No-op when the member is already active: clicking the active pill or
      // saving Edit Profile for it must never blank the Overview.
      if (id === activeMemberId) return
      setActiveMemberId(id)
      localStorage.setItem(ACTIVE_MEMBER_KEY, id)
      setSelectedDocId(null)
      setOverview(null)
    },
    [activeMemberId],
  )

  // ------------------------------------------------------------- handoffs
  const quickAsk = useCallback(
    (question: string) => {
      setPendingQuestion(question)
      navigate('/ask')
    },
    [navigate],
  )

  const openUpload = useCallback((kind: 'lab_pdf' | 'scan' | 'dicom') => {
    setUploadModal({ open: true, kind })
  }, [])

  const onUploaded = useCallback(
    (docId: string, closeModal = true) => {
      if (closeModal) setUploadModal({ open: false, kind: null })
      setSelectedDocId(docId)
      setDocsVersion((v) => v + 1)
      setDataVersion((v) => v + 1)
      if (closeModal) navigate('/reports')
      refreshCounts()
    },
    [navigate, refreshCounts],
  )

  async function onLogout() {
    try {
      await apiLogout()
    } finally {
      leaveApp()
    }
  }

  // ---------------------------------------------------------------- renders
  if (phase === 'boot') {
    return (
      <div className="flex min-h-screen items-center justify-center bg-backdrop">
        <Loader2 size={22} className="animate-spin text-sage" aria-label="Loading KinDesk" />
      </div>
    )
  }

  if (phase === 'login') {
    return <LoginGate onSuccess={enterApp} notice={closedNotice} />
  }

  // Print brief: standalone light-paper surface (no app chrome).
  if (route.name === 'print') {
    return <PrintBriefView memberId={route.memberId} onBack={() => navigate('/')} />
  }

  const backupsAvailable =
    status?.backups?.available === true && status?.logos?.logos_mode !== true
  const showOverview = route.name === 'overview' || (route.name === 'backups' && !backupsAvailable)
  const navRoute: RouteName = showOverview ? 'overview' : route.name

  return (
    <div className="min-h-screen bg-canvas">
      <Header
        members={members}
        activeMemberId={activeMemberId}
        onSelectMember={selectMember}
        onAddMember={() => setMemberModal({ open: true, member: null })}
        status={status}
        onOpenSettings={() => setSettingsOpen(true)}
        onLogout={() => void onLogout()}
      />
      <NavBar
        route={navRoute}
        onNavigate={navigate}
        status={status}
        onOpenSettings={() => setSettingsOpen(true)}
      />

      {backupsAvailable && status?.backups?.attention === true && (
        <div className="border-b border-[var(--kd-warn-border)] bg-[var(--kd-warn-bg)]">
          <div className="mx-auto flex max-w-7xl flex-wrap items-center gap-2 px-4 py-1.5 text-xs text-[var(--kd-warn)] sm:px-6">
            <AlertTriangle size={13} className="shrink-0" />
            <span className="font-medium">Backups need attention</span>
            <button
              type="button"
              className="underline underline-offset-2 hover:no-underline"
              onClick={() => navigate('/backups')}
            >
              Open backups
            </button>
          </div>
        </div>
      )}

      <main>
        {showOverview && (
          <OverviewView
            member={activeMember}
            hasMembers={members.length > 0}
            overview={overview}
            loading={overviewLoading}
            status={status}
            onEditProfile={() =>
              activeMember && setMemberModal({ open: true, member: activeMember })
            }
            onQuickAsk={quickAsk}
            onOpenUpload={openUpload}
            onOpenDoc={(docId) => navigate(`/reports?doc=${encodeURIComponent(docId)}`)}
            onOpenTimeline={() => navigate('/timeline')}
            onOpenLabTrend={(key) => navigate(`/labs?key=${encodeURIComponent(key)}`)}
            onOpenVaccinations={() => navigate('/profile?tab=vaccinations')}
            onPrintBrief={() => activeMember && navigate(`/print-brief/${activeMember.id}`)}
            onAddMember={() => setMemberModal({ open: true, member: null })}
            onMembersChanged={() => void refreshAll()}
          />
        )}

        {route.name === 'backups' && backupsAvailable && (
          <BackupsView onFlagsChanged={refreshCounts} />
        )}

        {route.name === 'timeline' &&
          (activeMember ? (
            <TimelineView
              key={activeMember.id}
              memberId={activeMember.id}
              firstName={activeMember.name.trim().split(/\s+/)[0]}
              initialYear={route.year}
              initialScenarioId={route.scenarioId}
              initialConditionId={route.conditionId}
              onOpenDoc={(docId) => navigate(`/reports?doc=${encodeURIComponent(docId)}`)}
              onOpenScenario={(scenarioId) => navigate(`/reports?scenario_id=${scenarioId}`)}
              onOpenLabTrend={(key) => navigate(`/labs?key=${encodeURIComponent(key)}`)}
              onOpenProfile={(tab, itemId) =>
                navigate(`/profile?tab=${tab}${itemId ? `&id=${itemId}` : ''}`)
              }
              onDataChanged={onCountChanged}
            />
          ) : (
            <p className="mx-auto max-w-7xl px-6 py-16 text-center text-sm text-ink3">
              Add a family member first to see their health timeline.
            </p>
          ))}

        {route.name === 'reports' &&
          (activeMember ? (
            <ReportsStudioView
              key={activeMember.id}
              memberId={activeMember.id}
              firstName={activeMember.name.trim().split(/\s+/)[0]}
              formerNames={activeMember.former_names ?? []}
              selectedDocId={selectedDocId}
              onSelectDoc={setSelectedDocId}
              initialScenarioId={route.scenarioId}
              initialConditionId={route.conditionId}
              onUploadRequest={openUpload}
              docsVersion={docsVersion}
              onCountChanged={onCountChanged}
              onMemberUpdated={() => void refreshAll()}
              onAskAboutDoc={quickAsk}
            />
          ) : (
            <p className="mx-auto max-w-7xl px-6 py-16 text-center text-sm text-ink3">
              Add a family member first to see their reports &amp; scans.
            </p>
          ))}

        {route.name === 'labs' &&
          (activeMember ? (
            <LabsView
              key={activeMember.id}
              memberId={activeMember.id}
              firstName={activeMember.name.trim().split(/\s+/)[0]}
              initialKey={route.key}
              onOpenDoc={(docId) => navigate(`/reports?doc=${encodeURIComponent(docId)}`)}
              onAskAboutLab={quickAsk}
            />
          ) : (
            <p className="mx-auto max-w-7xl px-6 py-16 text-center text-sm text-ink3">
              Add a family member first to see their lab trends.
            </p>
          ))}

        {route.name === 'profile' &&
          (activeMember ? (
            <ClinicalProfileView
              key={activeMember.id}
              memberId={activeMember.id}
              firstName={activeMember.name.trim().split(/\s+/)[0]}
              initialTab={route.tab}
              highlightItemId={route.itemId}
              onOpenDoc={(docId) => navigate(`/reports?doc=${encodeURIComponent(docId)}`)}
              onOpenConditionTimeline={(conditionId) =>
                navigate(`/timeline?condition_id=${conditionId}`)
              }
            />
          ) : (
            <p className="mx-auto max-w-7xl px-6 py-16 text-center text-sm text-ink3">
              Add a family member first to see their clinical profile.
            </p>
          ))}

        {route.name === 'ask' &&
          (activeMember ? (
            <AskKinDeskView
              key={`${activeMember.id}-${chatVersion}`}
              memberId={activeMember.id}
              firstName={activeMember.name.trim().split(/\s+/)[0]}
              autoQuestion={pendingQuestion}
              onAutoQuestionHandled={() => setPendingQuestion(null)}
            />
          ) : (
            <p className="mx-auto max-w-7xl px-6 py-16 text-center text-sm text-ink3">
              Add a family member first to start asking questions.
            </p>
          ))}
      </main>

      {settingsOpen && (
        <SettingsModal
          onClose={() => setSettingsOpen(false)}
          onOpenBackups={() => {
            setSettingsOpen(false)
            navigate('/backups')
          }}
          onDataChanged={() => {
            void refreshAll()
            setSelectedDocId(null)
            setDocsVersion((v) => v + 1)
            setChatVersion((v) => v + 1)
          }}
        />
      )}

      {memberModal.open && (
        <MemberModal
          member={memberModal.member}
          onClose={() => setMemberModal({ open: false, member: null })}
          onSaved={(saved) => {
            setMemberModal({ open: false, member: null })
            void refreshAll().then(() => {
              selectMember(saved.id)
            })
          }}
          onDeleted={(deletedId) => {
            setMemberModal({ open: false, member: null })
            if (activeMemberId === deletedId) setSelectedDocId(null)
            void refreshAll()
          }}
        />
      )}

      {uploadModal.open && activeMember && (
        <UploadModal
          memberId={activeMember.id}
          initialKind={uploadModal.kind}
          onClose={(uploadedAny) => {
            setUploadModal({ open: false, kind: null })
            if (uploadedAny) navigate('/reports')
          }}
          onUploaded={onUploaded}
        />
      )}
    </div>
  )
}
