/**
 * Typed KinDesk API client. Every request carries the HttpOnly session cookie
 * (credentials: 'include') and talks only to same-origin /api endpoints —
 * strict `connect-src 'self'` CSP, zero cloud calls.
 */

import type {
  AiServerConfig,
  AiServerTestResult,
  Allergy,
  AnalysisOverview,
  AllergyCreateBody,
  AllergyPatchBody,
  AuthStatus,
  BackupKeyResult,
  BackupSchedule,
  BackupSnapshot,
  BackupStatus,
  BackupTargetInput,
  BackupTargetPatchBody,
  BiomarkerParameterSummary,
  BiomarkerPatchBody,
  BiomarkerRow,
  BiomarkerSeries,
  ChatMessage,
  Condition,
  ConditionCreateBody,
  ConditionPatchBody,
  ConditionSummary,
  DemoClearResult,
  DemoResetResult,
  DecodedDicomPixels,
  DicomBatchUploadResult,
  DicomStudyPayload,
  DoctorBrief,
  DocumentDetailResponse,
  DocumentFiles,
  DocumentPatchBody,
  DocumentRecord,
  DocumentSearchResponse,
  DocumentStatusPoll,
  Immunization,
  ImmunizationCreateBody,
  ImmunizationPatchBody,
  Medication,
  MedicationCreateBody,
  MedicationPatchBody,
  Member,
  MemberCreateBody,
  MemberOverview,
  MemberPatchBody,
  SSEEvent,
  Scenario,
  ScenarioCreateBody,
  ScenarioMatchingDocumentsResponse,
  ScenarioPatchBody,
  SystemStatus,
  TimelineParams,
  TimelineResponse,
  UploadResult,
  VaccinationStatusResponse,
  VaccineScheduleId,
  Vital,
  VitalCreateBody,
} from '../types'

export class ApiError extends Error {
  status: number
  passwordRequired: boolean
  /** Parsed JSON error body, when the server sent one (e.g. 409 duplicate payload). */
  data?: Record<string, unknown>

  constructor(
    message: string,
    status: number,
    passwordRequired = false,
    data?: Record<string, unknown>,
  ) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.passwordRequired = passwordRequired
    this.data = data
  }
}

// ---------------------------------------------------------------------------
// 401 session-expiry hook
// ---------------------------------------------------------------------------

const unauthorizedHandlers = new Set<() => void>()

/**
 * Register a callback fired whenever an API call returns 401 (session expired
 * or logged out elsewhere). Login attempts (/api/auth/login) are excluded.
 * Returns an unregister function.
 */
export function registerUnauthorizedHandler(cb: () => void): () => void {
  unauthorizedHandlers.add(cb)
  return () => {
    unauthorizedHandlers.delete(cb)
  }
}

function notifyUnauthorized(path: string): void {
  if (path.startsWith('/api/auth/login')) return
  for (const cb of unauthorizedHandlers) cb()
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(path, { credentials: 'include', ...init })
  if (!res.ok) {
    if (res.status === 401) notifyUnauthorized(path)
    let detail = `${res.status} ${res.statusText}`
    let passwordRequired = false
    let data: Record<string, unknown> | undefined
    try {
      const body = (await res.json()) as {
        detail?: unknown
        password_required?: boolean
      } | null
      if (typeof body?.detail === 'string') detail = body.detail
      passwordRequired = body?.password_required === true
      if (body && typeof body === 'object') data = body
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(detail, res.status, passwordRequired, data)
  }
  const ct = res.headers.get('content-type') ?? ''
  if (!ct.includes('application/json')) {
    return undefined as T
  }
  return (await res.json()) as Promise<T>
}

function jsonInit(method: string, body: unknown): RequestInit {
  return {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }
}

// ---------------------------------------------------------------------------
// Auth
// ---------------------------------------------------------------------------

/** Someone is using the page, so a Basecamp vault should not lock itself. */
export const reportActivity = () => request<void>('/api/system/activity', { method: 'POST' })

export const getAuthStatus = () => request<AuthStatus>('/api/auth/status')

export const login = (passphrase: string) =>
  request<{ authenticated: boolean }>('/api/auth/login', jsonInit('POST', { passphrase }))

export const logout = () => request<{ authenticated: boolean }>('/api/auth/logout', { method: 'POST' })

// ---------------------------------------------------------------------------
// Members
// ---------------------------------------------------------------------------

export const listMembers = () => request<Member[]>('/api/members')

export const createMember = (body: MemberCreateBody) =>
  request<Member>('/api/members', jsonInit('POST', body))

export const patchMember = (memberId: string, body: MemberPatchBody) =>
  request<Member>(`/api/members/${encodeURIComponent(memberId)}`, jsonInit('PATCH', body))

export const deleteMember = (memberId: string) =>
  request<{ deleted: boolean; id: string }>(`/api/members/${encodeURIComponent(memberId)}`, { method: 'DELETE' })

export const getOverview = (memberId: string) =>
  request<MemberOverview>(`/api/members/${encodeURIComponent(memberId)}/overview`)

export const getBrief = (memberId: string) =>
  request<DoctorBrief>(`/api/members/${encodeURIComponent(memberId)}/brief`)

// ---------------------------------------------------------------------------
// Structured clinical profile (medications / allergies / conditions / vitals)
// ---------------------------------------------------------------------------

const memberPath = (memberId: string) => `/api/members/${encodeURIComponent(memberId)}`

export const listMedications = (memberId: string, activeOnly = false) =>
  request<Medication[]>(`${memberPath(memberId)}/medications?active_only=${activeOnly}`)

export const createMedication = (memberId: string, body: MedicationCreateBody) =>
  request<Medication>(`${memberPath(memberId)}/medications`, jsonInit('POST', body))

export const patchMedication = (memberId: string, medId: number, body: MedicationPatchBody) =>
  request<Medication>(
    `${memberPath(memberId)}/medications/${medId}`,
    jsonInit('PATCH', body),
  )

export const deleteMedication = (memberId: string, medId: number) =>
  request<{ deleted: boolean; id: number }>(`${memberPath(memberId)}/medications/${medId}`, {
    method: 'DELETE',
  })

export const listAllergies = (memberId: string) =>
  request<Allergy[]>(`${memberPath(memberId)}/allergies`)

export const createAllergy = (memberId: string, body: AllergyCreateBody) =>
  request<Allergy>(`${memberPath(memberId)}/allergies`, jsonInit('POST', body))

export const patchAllergy = (memberId: string, allergyId: number, body: AllergyPatchBody) =>
  request<Allergy>(`${memberPath(memberId)}/allergies/${allergyId}`, jsonInit('PATCH', body))

export const deleteAllergy = (memberId: string, allergyId: number) =>
  request<{ deleted: boolean; id: number }>(`${memberPath(memberId)}/allergies/${allergyId}`, {
    method: 'DELETE',
  })

export const listConditions = (memberId: string) =>
  request<Condition[]>(`${memberPath(memberId)}/conditions`)

export const createCondition = (memberId: string, body: ConditionCreateBody) =>
  request<Condition>(`${memberPath(memberId)}/conditions`, jsonInit('POST', body))

export const patchCondition = (
  memberId: string,
  conditionId: number,
  body: ConditionPatchBody,
) =>
  request<Condition>(
    `${memberPath(memberId)}/conditions/${conditionId}`,
    jsonInit('PATCH', body),
  )

export const deleteCondition = (memberId: string, conditionId: number) =>
  request<{ deleted: boolean; id: number }>(
    `${memberPath(memberId)}/conditions/${conditionId}`,
    { method: 'DELETE' },
  )

/** Idempotent link: this report becomes part of the condition's history. */
export const attachDocumentToCondition = (
  memberId: string,
  conditionId: number,
  docId: string,
) =>
  request<{ attached: boolean; condition_id: number; document_id: string }>(
    `${memberPath(memberId)}/conditions/${conditionId}/documents/${encodeURIComponent(docId)}`,
    { method: 'POST' },
  )

/** Idempotent unlink; the document itself is never touched. */
export const detachDocumentFromCondition = (
  memberId: string,
  conditionId: number,
  docId: string,
) =>
  request<{ detached: boolean; condition_id: number; document_id: string }>(
    `${memberPath(memberId)}/conditions/${conditionId}/documents/${encodeURIComponent(docId)}`,
    { method: 'DELETE' },
  )

/** Linked reports / medications / episodes + pinned lab marker series. */
export const getConditionSummary = (memberId: string, conditionId: number) =>
  request<ConditionSummary>(`${memberPath(memberId)}/conditions/${conditionId}/summary`)

/** Chronological (oldest → newest); pass a kind to narrow the series. */
export const listVitals = (memberId: string, kind?: string) =>
  request<Vital[]>(
    `${memberPath(memberId)}/vitals${kind ? `?kind=${encodeURIComponent(kind)}` : ''}`,
  )

export const createVital = (memberId: string, body: VitalCreateBody) =>
  request<Vital>(`${memberPath(memberId)}/vitals`, jsonInit('POST', body))

export const deleteVital = (memberId: string, vitalId: number) =>
  request<{ deleted: boolean; id: number }>(`${memberPath(memberId)}/vitals/${vitalId}`, {
    method: 'DELETE',
  })

// ---------------------------------------------------------------------------
// Immunizations & age-aware schedule status (Phase C)
// ---------------------------------------------------------------------------

/** Recorded doses for one member, newest first. */
export const listImmunizations = (memberId: string) =>
  request<Immunization[]>(`${memberPath(memberId)}/immunizations`)

/** Age-aware schedule status; `schedule` is 'iap' (default) or 'uip'. */
export const getVaccinationStatus = (memberId: string, schedule: VaccineScheduleId = 'iap') =>
  request<VaccinationStatusResponse>(
    `${memberPath(memberId)}/immunizations/status?schedule=${encodeURIComponent(schedule)}`,
  )

export const createImmunization = (memberId: string, body: ImmunizationCreateBody) =>
  request<Immunization>(`${memberPath(memberId)}/immunizations`, jsonInit('POST', body))

export const patchImmunization = (
  memberId: string,
  immunizationId: number,
  body: ImmunizationPatchBody,
) =>
  request<Immunization>(
    `${memberPath(memberId)}/immunizations/${immunizationId}`,
    jsonInit('PATCH', body),
  )

export const deleteImmunization = (memberId: string, immunizationId: number) =>
  request<{ deleted: boolean; id: number }>(
    `${memberPath(memberId)}/immunizations/${immunizationId}`,
    { method: 'DELETE' },
  )

// ---------------------------------------------------------------------------
// Documents & biomarkers
// ---------------------------------------------------------------------------

/**
 * Documents for one member. Pass a plain `kind` (backward compatible) or an
 * options object; `scenarioId` narrows the list to one clinical episode and
 * `conditionId` to one long-term condition.
 */
export const listDocuments = (
  memberId: string,
  opts?: string | { kind?: string; scenarioId?: number; conditionId?: number },
) => {
  const { kind, scenarioId, conditionId } =
    typeof opts === 'string' ? { kind: opts } : (opts ?? {})
  const params = new URLSearchParams()
  if (kind) params.set('kind', kind)
  if (scenarioId != null) params.set('scenario_id', String(scenarioId))
  if (conditionId != null) params.set('condition_id', String(conditionId))
  const query = params.toString()
  return request<DocumentRecord[]>(
    `/api/members/${encodeURIComponent(memberId)}/documents${query ? `?${query}` : ''}`,
  )
}

// ---------------------------------------------------------------------------
// Clinical episodes / scenarios
// ---------------------------------------------------------------------------

export const listScenarios = (memberId: string) =>
  request<Scenario[]>(`${memberPath(memberId)}/scenarios`)

export const createScenario = (memberId: string, body: ScenarioCreateBody) =>
  request<Scenario>(`${memberPath(memberId)}/scenarios`, jsonInit('POST', body))

export const patchScenario = (
  memberId: string,
  scenarioId: number,
  body: ScenarioPatchBody,
) =>
  request<Scenario>(`${memberPath(memberId)}/scenarios/${scenarioId}`, jsonInit('PATCH', body))

export const deleteScenario = (memberId: string, scenarioId: number) =>
  request<{ deleted: boolean; id: number }>(`${memberPath(memberId)}/scenarios/${scenarioId}`, {
    method: 'DELETE',
  })

export const attachDocumentToScenario = (
  memberId: string,
  scenarioId: number,
  docId: string,
) =>
  request<{ attached: boolean; scenario_id: number; document_id: string }>(
    `${memberPath(memberId)}/scenarios/${scenarioId}/documents/${encodeURIComponent(docId)}`,
    { method: 'POST' },
  )

export const detachDocumentFromScenario = (
  memberId: string,
  scenarioId: number,
  docId: string,
) =>
  request<{ detached: boolean; scenario_id: number; document_id: string }>(
    `${memberPath(memberId)}/scenarios/${scenarioId}/documents/${encodeURIComponent(docId)}`,
    { method: 'DELETE' },
  )

export const listMatchingScenarioDocuments = (
  memberId: string,
  opts: { startedOn?: string | null; endedOn?: string | null; scenarioId?: number | null },
) => {
  const params = new URLSearchParams()
  if (opts.startedOn) params.set('started_on', opts.startedOn)
  if (opts.endedOn) params.set('ended_on', opts.endedOn)
  if (opts.scenarioId != null) params.set('scenario_id', String(opts.scenarioId))
  const qs = params.toString()
  return request<ScenarioMatchingDocumentsResponse>(
    `${memberPath(memberId)}/scenarios/matching-documents${qs ? `?${qs}` : ''}`,
  )
}

export const bulkAttachDocumentsToScenario = (
  memberId: string,
  scenarioId: number,
  documentIds: string[],
) =>
  request<{ attached: number; scenario_id: number; scenario: Scenario }>(
    `${memberPath(memberId)}/scenarios/${scenarioId}/documents/bulk`,
    jsonInit('POST', { document_ids: documentIds }),
  )

export const patchDocument = (memberId: string, docId: string, body: DocumentPatchBody) =>
  request<DocumentRecord>(
    `/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}`,
    jsonInit('PATCH', body),
  )

export const getDocument = (memberId: string, docId: string) =>
  request<DocumentDetailResponse>(`/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}`)

/** BM25 full-text search over one member's documents (strictly member-scoped). */
export const searchDocuments = (memberId: string, query: string, limit = 30) =>
  request<DocumentSearchResponse>(
    `/api/members/${encodeURIComponent(memberId)}/search?q=${encodeURIComponent(query)}&limit=${limit}`,
  )

export const getDocumentStatus = (memberId: string, docId: string) =>
  request<DocumentStatusPoll>(
    `/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}/status`,
  )

export const deleteDocument = (memberId: string, docId: string) =>
  request<{ deleted: boolean; id: string; files_removed: number }>(
    `/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}`,
    { method: 'DELETE' },
  )

export const unlockDocument = (memberId: string, docId: string, password: string) =>
  request<UploadResult>(
    `/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}/unlock`,
    jsonInit('POST', { password }),
  )

export const reextractDocument = (memberId: string, docId: string) =>
  request<{ document: DocumentRecord; status: string }>(
    `/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}/reextract`,
    { method: 'POST' },
  )

export const downloadDocumentFiles = (memberId: string, docId: string) =>
  request<DocumentFiles>(
    `/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}/files/download`,
    { method: 'POST' },
  )

export const getAnalysisOverview = (memberId: string) =>
  request<AnalysisOverview>(`${memberPath(memberId)}/analysis`)

export const analyseSavedReports = (memberId: string) =>
  request<{ queued: number; overview: AnalysisOverview }>(
    `${memberPath(memberId)}/analysis`,
    { method: 'POST' },
  )

export const getFhirBundle = (memberId: string, docId: string) =>
  request<Record<string, unknown>>(`/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}/fhir`)

export const patchBiomarker = (
  memberId: string,
  biomarkerId: number,
  body: BiomarkerPatchBody,
) => request<BiomarkerRow>(`/api/members/${encodeURIComponent(memberId)}/biomarkers/${biomarkerId}`, jsonInit('PATCH', body))

// ---------------------------------------------------------------------------
// Lab parameter directory & trend series
// ---------------------------------------------------------------------------

/** Distinct lab parameters for a member, out-of-range latest first. */
export const listBiomarkerParameters = (memberId: string) =>
  request<BiomarkerParameterSummary[]>(
    `/api/members/${encodeURIComponent(memberId)}/biomarkers/parameters`,
  )

/** Chronological readings for one parameter key (404 when the member has none). */
export const getBiomarkerSeries = (memberId: string, key: string) =>
  request<BiomarkerSeries>(
    `/api/members/${encodeURIComponent(memberId)}/biomarkers/series?key=${encodeURIComponent(key)}`,
  )

// ---------------------------------------------------------------------------
// Patient history timeline (Phase A)
// ---------------------------------------------------------------------------

/** One member's unified timeline; every filter is optional and server-side. */
export const getTimeline = (memberId: string, params: TimelineParams = {}) => {
  const qs = new URLSearchParams()
  if (params.types) qs.set('types', params.types)
  if (params.includeVitals) qs.set('include_vitals', 'true')
  if (params.scenarioId != null) qs.set('scenario_id', String(params.scenarioId))
  if (params.conditionId != null) qs.set('condition_id', String(params.conditionId))
  if (params.year) qs.set('year', params.year)
  if (params.dateFrom) qs.set('date_from', params.dateFrom)
  if (params.dateTo) qs.set('date_to', params.dateTo)
  const query = qs.toString()
  return request<TimelineResponse>(
    `${memberPath(memberId)}/timeline${query ? `?${query}` : ''}`,
  )
}

/** Direct URL for a rendered page PNG (cookie auth applies automatically). */
export const pageUrl = (memberId: string, docId: string, pageNum: number) =>
  `/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}/pages/${pageNum}`

/** Direct URL for the untouched uploaded bytes (cookie auth applies automatically). */
export const originalFileUrl = (memberId: string, docId: string) =>
  `/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}/file`

/** Multipart upload with real progress via XHR (fetch cannot report it). */
export function uploadDocument(
  memberId: string,
  file: File,
  opts: {
    kind?: string | null
    title?: string | null
    password?: string | null
    notes?: string | null
    force?: boolean
    /** Clinical episodes to group the new document into (member-owned ids only). */
    scenarioIds?: number[]
    /** Long-term conditions to link the new document to (member-owned ids only). */
    conditionIds?: number[]
    /** Optional report/exam date (YYYY-MM-DD); blank → auto-detect from content. */
    reportDate?: string | null
  },
  onProgress: (fraction: number | null) => void,
  signal?: AbortSignal,
): Promise<UploadResult> {
  const { promise, resolve, reject } = Promise.withResolvers<UploadResult>()
  const form = new FormData()
  form.append('file', file)
  if (opts.kind) form.append('kind', opts.kind)
  if (opts.title) form.append('title', opts.title)
  if (opts.password) form.append('password', opts.password)
  if (opts.notes) form.append('notes', opts.notes)
  const reportDate = opts.reportDate?.trim()
  if (reportDate) form.append('report_date', reportDate)
  if (opts.force) form.append('force', 'true')
  if (opts.scenarioIds && opts.scenarioIds.length > 0) {
    form.append('scenario_ids', opts.scenarioIds.join(','))
  }
  if (opts.conditionIds && opts.conditionIds.length > 0) {
    form.append('condition_ids', opts.conditionIds.join(','))
  }

  const xhr = new XMLHttpRequest()
  xhr.open('POST', `/api/members/${encodeURIComponent(memberId)}/documents`)
  xhr.withCredentials = true
  xhr.upload.onprogress = (e) => {
    onProgress(e.lengthComputable ? e.loaded / e.total : null)
  }
  xhr.onload = () => {
    if (xhr.status === 401) notifyUnauthorized(`/api/members/${memberId}/documents`)
    // Parse once and reuse the result — never re-parse outside try/catch.
    let parsed: unknown = null
    try {
      parsed = JSON.parse(xhr.responseText)
    } catch {
      /* non-JSON response body */
    }
    if (xhr.status >= 200 && xhr.status < 300) {
      resolve(parsed as UploadResult)
    } else {
      const body = parsed as ({ detail?: unknown; password_required?: boolean } & Record<string, unknown>) | null
      const detail =
        body && typeof body.detail === 'string'
          ? body.detail
          : `upload failed (${xhr.status})`
      reject(
        new ApiError(detail, xhr.status, body?.password_required === true, body ?? undefined),
      )
    }
  }
  xhr.onerror = () => reject(new ApiError('network error during upload', 0))
  xhr.onabort = () => reject(new DOMException('aborted', 'AbortError'))
  signal?.addEventListener('abort', () => xhr.abort())
  xhr.send(form)
  return promise
}

// ---------------------------------------------------------------------------
// Chat
// ---------------------------------------------------------------------------

export const getChatHistory = (memberId: string) =>
  request<ChatMessage[]>(`/api/members/${encodeURIComponent(memberId)}/chat/history`)

export const clearChatHistory = (memberId: string) =>
  request<{ deleted: boolean; count: number }>(
    `/api/members/${encodeURIComponent(memberId)}/chat/history`,
    { method: 'DELETE' },
  )

export const chatUrl = (memberId: string) => `/api/members/${encodeURIComponent(memberId)}/chat`

export const documentEventsUrl = (memberId: string, docId: string) =>
  `/api/members/${encodeURIComponent(memberId)}/documents/${encodeURIComponent(docId)}/events`

// ---------------------------------------------------------------------------
// System & demo
// ---------------------------------------------------------------------------

export const getSystemStatus = () => request<SystemStatus>('/api/system/status')

export const getAiServer = () => request<AiServerConfig>('/api/system/ai-server')

export const testAiServer = (url: string) =>
  request<AiServerTestResult>('/api/system/ai-server/test', jsonInit('POST', { url }))

export const saveAiServer = (body: { url: string; model: string; vision: boolean }) =>
  request<AiServerConfig>('/api/system/ai-server', jsonInit('PUT', body))

export const clearAiServer = () =>
  request<AiServerConfig>('/api/system/ai-server', { method: 'DELETE' })

export const resetDemoFamily = () =>
  request<DemoResetResult>('/api/system/demo/reset', { method: 'POST' })

export const clearDemoData = () =>
  request<DemoClearResult>('/api/system/demo/clear', { method: 'POST' })

// ---------------------------------------------------------------------------
// Backups (routers/backups.py)
// ---------------------------------------------------------------------------

export const getBackups = () => request<BackupStatus>('/api/backups')

/** Without a key: makes a new one (replaces an unconfirmed key). */
export const createBackupKey = (recoveryKey?: string) =>
  request<BackupKeyResult>(
    '/api/backups/key',
    jsonInit('POST', recoveryKey ? { recovery_key: recoveryKey } : {}),
  )

export const confirmBackupKey = (lastGroup: string) =>
  request<BackupStatus>('/api/backups/key/confirm', jsonInit('POST', { last_group: lastGroup }))

export const saveBackupSchedule = (schedule: BackupSchedule) =>
  request<BackupStatus>('/api/backups/schedule', jsonInit('PUT', schedule))

export const listRcloneRemotes = () =>
  request<{ remotes: string[] }>('/api/backups/rclone-remotes')

export const createBackupDestination = (body: BackupTargetInput) =>
  request<BackupStatus>('/api/backups/destinations', jsonInit('POST', body))

export const patchBackupDestination = (id: string, body: BackupTargetPatchBody) =>
  request<BackupStatus>(
    `/api/backups/destinations/${encodeURIComponent(id)}`,
    jsonInit('PATCH', body),
  )

export const deleteBackupDestination = (id: string) =>
  request<BackupStatus>(`/api/backups/destinations/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  })

export const runBackupNow = (destinationId?: string) =>
  request<BackupStatus>(
    '/api/backups/run',
    jsonInit('POST', destinationId ? { destination_id: destinationId } : {}),
  )

export const checkBackupDestination = (id: string) =>
  request<BackupStatus>(`/api/backups/destinations/${encodeURIComponent(id)}/check`, {
    method: 'POST',
  })

export const listBackupSnapshots = (id: string) =>
  request<{ snapshots: BackupSnapshot[] }>(
    `/api/backups/destinations/${encodeURIComponent(id)}/snapshots`,
  )

export const prepareBackupRestore = (body: {
  destination_id: string
  snapshot_id: string
  passphrase?: string
}) => request<BackupStatus>('/api/backups/restore/prepare', jsonInit('POST', body))

export const applyBackupRestore = () =>
  request<BackupStatus>('/api/backups/restore/apply', { method: 'POST' })

export const cancelBackupRestore = () =>
  request<BackupStatus>('/api/backups/restore/cancel', { method: 'POST' })

export const dismissBackupRestore = () =>
  request<BackupStatus>('/api/backups/restore/dismiss', { method: 'POST' })

export const deletePreviousCopies = (passphrase?: string) =>
  request<BackupStatus>(
    '/api/backups/restore/delete-previous',
    jsonInit('POST', passphrase ? { passphrase } : {}),
  )

/** Health check while KinDesk restarts: never throws, never signs out. */
export async function checkHealthQuiet(): Promise<boolean> {
  try {
    const res = await fetch('/api/health', {
      credentials: 'include',
      cache: 'no-store',
      signal: AbortSignal.timeout(4000),
    })
    return res.ok
  } catch {
    return false
  }
}

/** Raw status read while KinDesk restarts: never throws, never signs out. */
export async function getBackupsQuiet(): Promise<BackupStatus | null> {
  try {
    const res = await fetch('/api/backups', {
      credentials: 'include',
      cache: 'no-store',
      signal: AbortSignal.timeout(5000),
    })
    if (!res.ok) return null
    return (await res.json()) as BackupStatus
  } catch {
    return null
  }
}

// ---------------------------------------------------------------------------
// DICOM imaging studies (routers/dicom.py)
// ---------------------------------------------------------------------------

export const createDicomStudy = (
  memberId: string,
  body: {
    title?: string | null
    notes?: string | null
    original_filename?: string | null
    scenario_ids?: number[]
    /** Optional exam/report date (YYYY-MM-DD); blank → DICOM StudyDate. */
    reportDate?: string | null
  },
) => {
  const { reportDate, ...rest } = body
  return request<{ document_id: string; status: string }>(
    `${memberPath(memberId)}/dicom/studies`,
    jsonInit('POST', {
      ...rest,
      ...(reportDate?.trim() ? { report_date: reportDate.trim() } : {}),
    }),
  )
}

export const uploadDicomInstances = (
  memberId: string,
  docId: string,
  files: File[],
  onProgress?: (fraction: number | null) => void,
  signal?: AbortSignal,
): Promise<DicomBatchUploadResult> => {
  const form = new FormData()
  for (const f of files) {
    form.append('files', f, f.name)
  }
  const url = `${memberPath(memberId)}/dicom/studies/${encodeURIComponent(docId)}/instances`
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', url)
    xhr.withCredentials = true
    if (onProgress) {
      xhr.upload.onprogress = (ev) => {
        onProgress(ev.lengthComputable && ev.total > 0 ? ev.loaded / ev.total : null)
      }
    }
    const onAbort = () => xhr.abort()
    signal?.addEventListener('abort', onAbort, { once: true })
    const cleanup = () => signal?.removeEventListener('abort', onAbort)
    xhr.onabort = () => {
      cleanup()
      reject(new DOMException('Upload cancelled', 'AbortError'))
    }
    xhr.onerror = () => {
      cleanup()
      reject(new ApiError('Network error during DICOM upload.', 0))
    }
    xhr.onload = () => {
      cleanup()
      if (xhr.status === 401) notifyUnauthorized(url)
      let parsed: Record<string, unknown> | null = null
      try {
        parsed = JSON.parse(xhr.responseText) as Record<string, unknown>
      } catch {
        parsed = null
      }
      if (xhr.status >= 200 && xhr.status < 300 && parsed) {
        resolve(parsed as unknown as DicomBatchUploadResult)
        return
      }
      const detail =
        typeof parsed?.detail === 'string'
          ? parsed.detail
          : `${xhr.status} ${xhr.statusText || 'Upload failed'}`
      reject(new ApiError(detail, xhr.status, false, parsed ?? undefined))
    }
    xhr.send(form)
  })
}

export const finalizeDicomStudy = (
  memberId: string,
  docId: string,
  body: {
    title?: string | null
    notes?: string | null
    scenario_ids?: number[]
    /** Optional exam/report date override (YYYY-MM-DD); wins over StudyDate. */
    reportDate?: string | null
  },
) => {
  const { reportDate, ...rest } = body
  return request<DicomStudyPayload>(
    `${memberPath(memberId)}/dicom/studies/${encodeURIComponent(docId)}/finalize`,
    jsonInit('POST', {
      ...rest,
      ...(reportDate?.trim() ? { report_date: reportDate.trim() } : {}),
    }),
  )
}

export const getDicomStudy = (memberId: string, docId: string) =>
  request<DicomStudyPayload>(
    `${memberPath(memberId)}/dicom/studies/${encodeURIComponent(docId)}`,
  )

export const dicomSeriesThumbnailUrl = (
  memberId: string,
  docId: string,
  seriesId: string,
) =>
  `${memberPath(memberId)}/dicom/studies/${encodeURIComponent(docId)}/series/${encodeURIComponent(seriesId)}/thumbnail`

export async function fetchDicomPixels(
  memberId: string,
  docId: string,
  instanceId: string,
  frame = 0,
  signal?: AbortSignal,
): Promise<DecodedDicomPixels> {
  const url = `${memberPath(memberId)}/dicom/studies/${encodeURIComponent(docId)}/instances/${encodeURIComponent(instanceId)}/pixels?frame=${frame}`
  const res = await fetch(url, { credentials: 'include', signal })
  if (!res.ok) {
    if (res.status === 401) notifyUnauthorized(url)
    let detail = `Failed to load slice (${res.status})`
    try {
      const body = (await res.json()) as { detail?: unknown }
      if (typeof body?.detail === 'string') detail = body.detail
    } catch {
      /* non-JSON */
    }
    throw new ApiError(detail, res.status)
  }
  const buf = await res.arrayBuffer()
  const rows = Number(res.headers.get('X-Dicom-Rows') ?? '0')
  const cols = Number(res.headers.get('X-Dicom-Cols') ?? '0')
  const fmt = (res.headers.get('X-Dicom-Format') ?? 'int16') as 'int16' | 'rgb8'
  const windowCenter = Number(res.headers.get('X-Dicom-Window-Center') ?? '128')
  const windowWidth = Math.max(1, Number(res.headers.get('X-Dicom-Window-Width') ?? '255'))
  const photometric = res.headers.get('X-Dicom-Photometric') ?? 'MONOCHROME2'
  const minVal = Number(res.headers.get('X-Dicom-Min') ?? '0')
  const maxVal = Number(res.headers.get('X-Dicom-Max') ?? '255')
  if (fmt === 'rgb8') {
    return {
      rows,
      cols,
      format: 'rgb8',
      rgb8: new Uint8Array(buf),
      windowCenter,
      windowWidth,
      photometric,
      minVal,
      maxVal,
    }
  }
  return {
    rows,
    cols,
    format: 'int16',
    int16: new Int16Array(buf),
    windowCenter,
    windowWidth,
    photometric,
    minVal,
    maxVal,
  }
}

// ---------------------------------------------------------------------------
// SSE streaming (fetch + ReadableStream + TextDecoder, multi-line safe)
// ---------------------------------------------------------------------------
function parseSSEBlock(block: string): SSEEvent | null {
  let event = 'message'
  const dataLines: string[] = []
  for (const line of block.split('\n')) {
    if (line.startsWith(':')) continue // comment / keep-alive
    if (line.startsWith('event:')) {
      event = line.slice(6).trim()
    } else if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).replace(/^ /, ''))
    }
  }
  if (dataLines.length === 0) return null
  const text = dataLines.join('\n')
  let data: unknown = text
  try {
    data = JSON.parse(text)
  } catch {
    /* plain-text data payload */
  }
  return { event, data }
}

async function readSSEStream(
  body: ReadableStream<Uint8Array>,
  onEvent: (event: SSEEvent) => void,
): Promise<void> {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let sep: number
      while ((sep = buffer.indexOf('\n\n')) >= 0) {
        const raw = buffer.slice(0, sep)
        buffer = buffer.slice(sep + 2)
        const ev = parseSSEBlock(raw)
        if (ev) onEvent(ev)
      }
    }
  } finally {
    reader.cancel().catch(() => undefined)
  }
}

export async function streamPostSSE(
  url: string,
  payload: unknown,
  onEvent: (event: SSEEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(url, {
    method: 'POST',
    credentials: 'include',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  })
  if (!res.ok || !res.body) {
    if (res.status === 401) notifyUnauthorized(url)
    let detail = `stream failed (${res.status})`
    try {
      const body = (await res.json()) as { detail?: unknown }
      if (typeof body?.detail === 'string') detail = body.detail
    } catch {
      /* ignore */
    }
    throw new ApiError(detail, res.status)
  }
  await readSSEStream(res.body, onEvent)
}

export async function streamGetSSE(
  url: string,
  onEvent: (event: SSEEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(url, { credentials: 'include', signal })
  if (!res.ok || !res.body) {
    if (res.status === 401) notifyUnauthorized(url)
    throw new ApiError(`stream failed (${res.status})`, res.status)
  }
  await readSSEStream(res.body, onEvent)
}
