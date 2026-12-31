/**
 * TypeScript mirrors of the KinDesk backend API contracts (M1–M3).
 * Field names match the FastAPI/pydantic/SQLite responses exactly —
 * see backend/routers/*.py, backend/agent.py, backend/ingestion.py.
 */

// ---------------------------------------------------------------------------
// Auth (backend/routers/auth.py)
// ---------------------------------------------------------------------------

export interface AuthStatus {
  authenticated: boolean
  auth_disabled: boolean
}

// ---------------------------------------------------------------------------
// Members (backend/routers/members.py + db._member_to_dict)
// ---------------------------------------------------------------------------

export type SexAtBirth = 'unspecified' | 'female' | 'male' | 'other' | string

export interface Member {
  id: string
  name: string
  /** Previous legal/maiden/alternate names for matching older reports. */
  former_names: string[]
  relationship: string | null
  birth_year: number | null
  /** ABO/Rh, e.g. "O+" — free text so rare groups stay recordable. */
  blood_group: string | null
  /** ISO YYYY-MM-DD when known; birth_year remains the coarse fallback. */
  date_of_birth: string | null
  sex_at_birth: string | null
  avatar_color: string | null
  allergies: string[]
  medications: string[]
  conditions: string[]
  is_demo: number
  created_at: string
  updated_at: string
}

export interface MemberCreateBody {
  name: string
  former_names?: string[]
  relationship?: string | null
  birth_year?: number | null
  blood_group?: string | null
  date_of_birth?: string | null
  sex_at_birth?: string | null
  avatar_color?: string | null
  allergies?: string[]
  medications?: string[]
  conditions?: string[]
}

export interface MemberPatchBody extends Partial<MemberCreateBody> {
  /** When renaming a member, automatically append their previous name to former_names. */
  keep_previous_name?: boolean
}

// ---------------------------------------------------------------------------
// Visual range bar (normalizer.compute_visual_bar)
// ---------------------------------------------------------------------------

export interface VisualBar {
  min: number
  max: number
  healthy_start_pct: number | null
  healthy_end_pct: number | null
  marker_pct: number | null
}

// ---------------------------------------------------------------------------
// Overview key markers (agent._marker_view)
// ---------------------------------------------------------------------------

export type MarkerStatus = 'normal' | 'high' | 'low' | 'unknown' | string

export interface SparkPoint {
  date: string | null
  value: number | null
}

export interface KeyMarker {
  canonical_key: string | null
  display_name: string
  unit: string | null
  latest_value: number | null
  latest_value_text?: string | null
  comparator?: string | null
  latest_date: string | null
  previous_value: number | null
  previous_date: string | null
  delta_text: string | null
  sparkline: SparkPoint[]
  visual_bar: VisualBar
  status: MarkerStatus
  status_label: string
}

export interface OverviewMember {
  id: string
  name: string
  relationship: string | null
  age: number | null
  sex_at_birth: string | null
  avatar_color: string | null
}

export interface RecentDocument {
  id: string
  title: string | null
  kind: string | null
  modality: string | null
  report_date: string | null
  created_at?: string | null
  status: string | null
  summary: string | null
  biomarker_count: number
}

export interface MemberOverview {
  member: OverviewMember
  hero_headline: string
  key_markers: KeyMarker[]
  recent_documents: RecentDocument[]
  doctor_questions: string[]
  latest_report_label: string | null
}

// ---------------------------------------------------------------------------
// Documents (documents table + routers/documents.py)
// ---------------------------------------------------------------------------

export type DocumentStatus =
  | 'queued'
  | 'processing'
  | 'password_required'
  | 'completed'
  | 'failed'
  | 'not_analyzed'
  | string

export interface DocumentRecord {
  id: string
  member_id: string
  kind: string | null
  modality: string | null
  title: string | null
  original_filename: string | null
  mime_type: string | null
  file_uuid: string | null
  page_count: number | null
  report_date: string | null
  /** DICOM StudyDate for imaging docs (routers/documents.py joins dicom_studies). */
  study_date?: string | null
  extracted_patient_name: string | null
  patient_mismatch: number
  patient_mismatch_note: string | null
  summary: string | null
  structured_notes_json: string | null
  reasoning_trace: string | null
  provider_org: string | null
  /** Household-authored note; editable via PATCH. */
  notes?: string | null
  /** SHA-256 of the uploaded bytes — the per-member duplicate key. */
  sha256?: string | null
  status: DocumentStatus
  error_message: string | null
  llm_tier_used: string | null
  is_demo: number
  created_at: string
  updated_at: string
  /** Present on list endpoints only. */
  biomarker_count?: number
  /** Clinical episodes this document is grouped into (P5); [] when none. */
  scenario_ids?: number[]
  /** Long-term conditions this document is linked to (Phase B); [] when none. */
  condition_ids?: number[]
}

export interface PageMeta {
  page_num: number
  image_relpath: string | null
  has_image: boolean
  text_length: number
}

export interface BiomarkerPreviousValue {
  value_num: number | null
  value_text?: string | null
  comparator?: string | null
  unit: string | null
  observed_on: string | null
  document_id: string | null
}

export interface BiomarkerRow {
  id: number
  document_id: string
  member_id: string
  canonical_key: string | null
  display_name: string | null
  raw_name: string | null
  method?: string | null
  loinc_code: string | null
  value_num: number | null
  value_text: string | null
  comparator: string | null
  unit: string | null
  ucum_code: string | null
  raw_value_num: number | null
  raw_unit: string | null
  ref_low: number | null
  ref_high: number | null
  ref_text: string | null
  status: MarkerStatus
  page_num: number | null
  observed_on: string | null
  verified: number
  original_ai_value: string | null
  created_at: string
  updated_at: string
  /** Added server-side by _enriched_biomarker. */
  visual_bar?: VisualBar
  previous_value?: BiomarkerPreviousValue | null
}

export interface BiomarkerPatchBody {
  value_num?: number | null
  value_text?: string | null
  comparator?: string | null
  unit?: string | null
  ref_low?: number | null
  ref_high?: number | null
}

export interface StructuredNote {
  title: string
  note: string
}

export interface IngestionJob {
  id: number
  document_id: string
  member_id: string
  state: 'queued' | 'running' | 'completed' | 'failed' | string
  stage: string | null
  progress: number | null
  error: string | null
  attempts: number | null
  created_at: string
  updated_at: string
}

/** Which of a report's files are on this device (file sync between devices). */
export interface DocumentFiles {
  state: 'complete' | 'waiting' | 'held_back' | 'missing'
  missing: number
  total: number
  missing_bytes: number | null
}

export interface DocumentDetailResponse {
  document: DocumentRecord
  pages: PageMeta[]
  files: DocumentFiles
  biomarkers: BiomarkerRow[]
  structured_notes: StructuredNote[] | null
  job: IngestionJob | null
}

export interface AnalysisOverview {
  waiting: number
  ready: number
  reason: 'needs_vision' | 'files_pending' | 'model_missing' | 'no_server' | null | string
  model: string | null
}

export interface DocumentStatusPoll {
  document: {
    id: string
    status: DocumentStatus
    error_message: string | null
    page_count: number | null
    llm_tier_used: string | null
    patient_mismatch: number
  }
  job: IngestionJob | null
}

export interface UploadResult {
  document: DocumentRecord
  job: IngestionJob | null
  status: 'queued' | 'password_required' | string
}

export interface DocumentPatchBody {
  title?: string | null
  report_date?: string | null
  kind?: string | null
  notes?: string | null
}

// ---------------------------------------------------------------------------
// Clinical episodes / scenarios (scenarios + scenario_documents)
// ---------------------------------------------------------------------------

export type ScenarioStatus = 'active' | 'monitoring' | 'resolved' | 'archived'

export interface Scenario {
  id: number
  member_id: string
  title: string
  description: string | null
  started_on: string | null
  ended_on: string | null
  status: ScenarioStatus | string
  color: string | null
  created_at: string
  updated_at: string
  /** Number of documents attached to this episode. */
  document_count: number
  /** Parent long-term condition this episode belongs to (Phase B). */
  condition_id?: number | null
  condition_name?: string | null
}

export interface ScenarioCreateBody {
  title: string
  description?: string | null
  started_on?: string | null
  ended_on?: string | null
  status?: ScenarioStatus | string
  color?: string | null
  condition_id?: number | null
}

export type ScenarioPatchBody = Partial<ScenarioCreateBody>

export interface ScenarioMatchingDocument {
  id: string
  title: string | null
  report_date: string | null
  kind: string | null
  modality: string | null
  provider_org: string | null
  already_attached: boolean
}

export interface ScenarioMatchingDocumentsResponse {
  started_on: string | null
  ended_on: string | null
  documents: ScenarioMatchingDocument[]
}

/** One BM25 hit from GET /api/members/{id}/search (backend/db.search_documents_fts). */
export interface DocumentSearchHit {
  document_id: string
  title: string | null
  kind: string | null
  modality: string | null
  report_date: string | null
  provider_org: string | null
  status: string | null
  /** Plain-text snippet; matched terms are wrapped in [[ and ]] (never HTML). */
  snippet: string
  /** BM25 score (lower = better; rows arrive best-first). */
  score: number
}

export interface DocumentSearchResponse {
  query: string
  hits: DocumentSearchHit[]
}

export interface SseIngestEvent {
  type: 'status' | 'password_required' | 'completed' | 'failed' | 'not_analyzed' | string
  state?: string
  stage?: string | null
  progress?: number | null
  error?: string | null
}

// ---------------------------------------------------------------------------
// Structured clinical profile (routers/clinical.py)
// ---------------------------------------------------------------------------

export type AllergySeverity = 'mild' | 'moderate' | 'severe' | 'unknown'
export type ConditionStatus = 'active' | 'resolved' | 'remission' | 'suspected'
export type ConditionCourse = 'chronic' | 'acute' | 'recurrent'

/** Known vital kinds; the server also stores free text. */
export type VitalKind =
  | 'bp_systolic'
  | 'bp_diastolic'
  | 'pulse'
  | 'weight_kg'
  | 'height_cm'
  | 'spo2'
  | 'temp_c'
  | 'glucose_mg_dl'
  | string

export interface Medication {
  id: number
  member_id: string
  document_id: string | null
  name: string
  dose: string | null
  route: string | null
  frequency: string | null
  started_on: string | null
  ended_on: string | null
  indication: string | null
  prescriber: string | null
  notes: string | null
  /** 1 = currently taken, 0 = stopped. */
  active: number
  /** 0 = AI-extracted and still "Needs review". */
  verified: number
  /** Long-term condition this medication treats (Phase B). */
  condition_id?: number | null
  condition_name?: string | null
  created_at: string
  updated_at: string
}

export interface MedicationCreateBody {
  name: string
  dose?: string | null
  route?: string | null
  frequency?: string | null
  started_on?: string | null
  ended_on?: string | null
  indication?: string | null
  prescriber?: string | null
  notes?: string | null
  active?: boolean
  verified?: boolean
  document_id?: string | null
  condition_id?: number | null
}

export type MedicationPatchBody = Partial<MedicationCreateBody>

export interface Allergy {
  id: number
  member_id: string
  document_id: string | null
  substance: string
  reaction: string | null
  severity: AllergySeverity
  noted_on: string | null
  notes: string | null
  verified: number
  created_at: string
  updated_at: string
}

export interface AllergyCreateBody {
  substance: string
  reaction?: string | null
  severity?: AllergySeverity | null
  noted_on?: string | null
  notes?: string | null
  verified?: boolean
}

export type AllergyPatchBody = Partial<AllergyCreateBody>

export interface Condition {
  id: number
  member_id: string
  document_id: string | null
  name: string
  icd10: string | null
  diagnosed_on: string | null
  resolved_on: string | null
  status: ConditionStatus
  /** Long-term (chronic), recurrent, or one-off (acute) — Phase B. */
  course: ConditionCourse
  /** Pinned lab keys, matched case-insensitively against biomarker names. */
  tracked_biomarkers: string[]
  /** Distinct linked reports (direct, source report, or child-episode report). */
  document_count: number
  medication_count: number
  scenario_count: number
  notes: string | null
  verified: number
  created_at: string
  updated_at: string
}

export interface ConditionCreateBody {
  name: string
  icd10?: string | null
  diagnosed_on?: string | null
  resolved_on?: string | null
  status?: ConditionStatus | null
  course?: ConditionCourse | null
  tracked_biomarkers?: string[] | null
  notes?: string | null
  verified?: boolean
  document_id?: string | null
}

export type ConditionPatchBody = Partial<ConditionCreateBody>

/** One point of a pinned marker's sparkline (oldest → newest). */
export interface ConditionTrackedMarkerPoint {
  observed_on: string | null
  value_num: number | null
  status: string | null
}

/** Chronological series of one pinned lab key (Condition Lens). */
export interface ConditionTrackedMarker {
  key: string
  display_name: string
  unit: string | null
  latest_value_num: number | null
  latest_value_text: string | null
  latest_status: string | null
  latest_observed_on: string | null
  /** Total matching readings; `points` holds at most the newest 12. */
  point_count: number
  points: ConditionTrackedMarkerPoint[]
}

export interface ConditionSummaryDocument {
  id: string
  title: string | null
  report_date: string | null
  kind: string | null
  modality: string | null
  provider_org: string | null
  status: string | null
}

export interface ConditionSummary {
  condition: Condition
  documents: ConditionSummaryDocument[]
  medications: Medication[]
  scenarios: Scenario[]
  tracked_markers: ConditionTrackedMarker[]
}

export interface Vital {
  id: number
  member_id: string
  document_id: string | null
  kind: VitalKind
  value_num: number
  unit: string | null
  observed_at: string
  notes: string | null
  verified: number
  created_at: string
  updated_at: string
}

export interface VitalCreateBody {
  kind: VitalKind
  value_num: number
  observed_at: string
  unit?: string | null
  notes?: string | null
  verified?: boolean
}

// ---------------------------------------------------------------------------
// Immunizations & age-aware schedule status (backend/routers/clinical.py — Phase C)
// ---------------------------------------------------------------------------

export type ImmunizationStatus = 'completed' | 'scheduled' | 'skipped' | 'contraindicated'

export interface Immunization {
  id: number
  member_id: string
  document_id: string | null
  /** Normalized catalog key ('hexavalent', 'pcv', …); null when unrecognized. */
  vaccine_key: string | null
  vaccine_name: string
  brand_name: string | null
  /** Resolved antigens, e.g. ['dtap','ipv','hib','hepb'] — never a JSON string. */
  antigens: string[]
  dose_label: string | null
  /** YYYY-MM-DD */
  administered_on: string | null
  /** YYYY-MM-DD */
  due_on: string | null
  status: ImmunizationStatus
  lot_number: string | null
  provider_org: string | null
  notes: string | null
  /** false = AI-extracted, still "Needs review". */
  verified: boolean
  created_at: string
  updated_at: string
}

export interface ImmunizationCreateBody {
  vaccine_name: string
  brand_name?: string | null
  dose_label?: string | null
  administered_on?: string | null
  due_on?: string | null
  status?: ImmunizationStatus
  lot_number?: string | null
  provider_org?: string | null
  notes?: string | null
  verified?: boolean
  document_id?: string | null
  /** Omit to let the server normalize them from vaccine_name + brand_name. */
  vaccine_key?: string | null
  antigens?: string[]
}

export type ImmunizationPatchBody = Partial<ImmunizationCreateBody>

export type VaccineScheduleId = 'iap' | 'uip'

export type VaccineAntigenState =
  | 'up_to_date'
  | 'due'
  | 'due_soon'
  | 'overdue'
  | 'upcoming'
  | 'past_window'
  | 'unknown'

/** A milestone satisfied by a verified completed dose reports 'completed'. */
export type VaccineMilestoneState = VaccineAntigenState | 'completed'

export interface VaccineMilestone {
  dose_label: string
  age_label: string
  status: VaccineMilestoneState
  /** YYYY-MM-DD when the exact date of birth is known, else null. */
  expected_date: string | null
  administered_on: string | null
  /** Id of the Immunization row that satisfies this milestone. */
  record_id: number | null
}

export interface VaccineAntigenRecord {
  id: number
  vaccine_name: string
  brand_name: string | null
  dose_label: string | null
  administered_on: string | null
  status: ImmunizationStatus
  verified: boolean
  document_id: string | null
}

export interface VaccineAntigenStatus {
  antigen: string
  label: string
  description: string
  /** Worst active milestone status for this antigen. */
  status: VaccineAntigenState
  /** True for annual influenza / 10-yearly adult Tdap. */
  recurring: boolean
  completed_doses: number
  expected_doses: number
  milestones: VaccineMilestone[]
  records: VaccineAntigenRecord[]
}

export interface VaccinationStatusCounts {
  up_to_date: number
  due: number
  due_soon: number
  overdue: number
  upcoming: number
  /** Rows with verified === false. */
  pending_review: number
  total_recorded: number
}

export interface NextDueMilestone {
  antigen: string
  label: string
  dose_label: string
  age_label: string
  status: VaccineAntigenState
  expected_date: string | null
}

export interface VaccinationStatusResponse {
  member_id: string
  schedule: VaccineScheduleId
  schedule_label: string
  age_group: 'pediatric' | 'adult' | 'unknown'
  age_months: number | null
  dob_missing: boolean
  counts: VaccinationStatusCounts
  next_due: NextDueMilestone[]
  antigens: VaccineAntigenStatus[]
  /** Recorded rows whose antigens are not part of the active schedule. */
  other_records: Immunization[]
}

// ---------------------------------------------------------------------------
// Doctor brief (agent.build_member_brief)
// ---------------------------------------------------------------------------

export interface BriefMedication {
  id: number
  name: string
  dose: string | null
  frequency: string | null
  indication: string | null
  active: number
  verified: number
}

export interface BriefAllergy {
  id: number
  substance: string
  reaction: string | null
  severity: AllergySeverity
}

export interface BriefCondition {
  id: number
  name: string
  icd10: string | null
  status: ConditionStatus
  verified: number
}

export interface BriefVital {
  id: number
  kind: VitalKind
  value_num: number
  unit: string | null
  observed_at: string
}

export interface BriefReport extends RecentDocument {
  structured_notes: StructuredNote[] | null
  reasoning_trace: string | null
}

export interface DoctorBrief {
  member: {
    name: string
    former_names?: string[]
    relationship: string | null
    age: number | null
    sex_at_birth: string | null
    blood_group: string | null
    date_of_birth: string | null
  }
  generated_date: string
  /** Legacy free-text lists (kept for backward compatibility). */
  active_medications: string[]
  allergies: string[]
  conditions: string[]
  medications_structured: BriefMedication[]
  allergies_structured: BriefAllergy[]
  conditions_structured: BriefCondition[]
  vitals: BriefVital[]
  biomarker_trends: KeyMarker[]
  recent_imaging_and_reports: BriefReport[]
  questions_to_discuss: string[]
  hai_def_notice: string
  /** Phase C — verified vaccination rows only, newest first. */
  immunizations?: Immunization[]
  vaccination_status?: {
    schedule: VaccineScheduleId
    schedule_label: string
    age_group: 'pediatric' | 'adult' | 'unknown'
    counts: VaccinationStatusCounts
    next_due: NextDueMilestone[]
  }
}

// ---------------------------------------------------------------------------
// Chat (routers/chat.py + agent.stream_agent_chat)
// ---------------------------------------------------------------------------

export interface ToolTrace {
  tool: string
  arguments?: Record<string, unknown> | null
  call_id?: string
  summary: string | null
  duration_ms: number | null
  /** Present on calculate_clinical_score traces (equation trace string). */
  equation_trace?: string | null
}

export interface ChatMessage {
  id: number
  member_id: string
  role: 'user' | 'assistant' | 'emergency' | string
  content: string
  thinking: string | null
  tool_traces: ToolTrace[]
  llm_tier: string | null
  created_at: string
}

export interface Hotline {
  region: string
  label: string
  numbers: string[]
}

export interface EmergencyPayload {
  triggered: boolean
  category: string
  matched_phrase: string
  headline: string
  message: string
  hotlines: Hotline[]
}

export interface TierInfo {
  tier: string
  model: string | null
}

// Live client-side chat message (streaming placeholder + extras not persisted
// verbatim on reload).
export interface LiveChatMessage extends ChatMessage {
  streaming?: boolean
  stopped?: boolean
  error?: string | null
  emergency?: EmergencyPayload | null
  tier_model?: string | null
}

// ---------------------------------------------------------------------------
// System status & LLM router (routers/system.py + llm_router.probe_health)
// ---------------------------------------------------------------------------

export type TierName = 'primary' | 'secondary' | 'chat_fallback' | 'fallback'

export interface LLMTierProbe {
  tier: TierName | string
  label: string | null
  status: 'online' | 'offline' | 'not_probed' | string
  latency_ms: number | null
  models_count: number | null
  url: string | null
  model: string | null
  model_available?: boolean | null
  error: string | null
  connect_timeout?: number | null
}

export interface SystemStatusLlm {
  active_tier: TierName | null
  last_failover_at: string | null
  last_failover_reason: string | null
  tier_errors: Record<string, string | null>
  primary: LLMTierProbe
  secondary: LLMTierProbe
  chat_fallback?: LLMTierProbe
  fallback: LLMTierProbe
}

/**
 * PHI-free Logos sync-engine counters (routers/system.py).
 * Never carries uds_path, control_token or the passphrase.
 */
export interface LogosStatus {
  logos_mode: boolean
  uds_enabled: boolean
  sync_events_count: number
  latest_sync_seq: number
  deferred_events_count: number
  tombstones_count: number
  blob_refs_count: number
}

export interface SystemStatus {
  vault: {
    path: string
    dir_mode: string | null
    files_dir_mode: string | null
    db_path: string
    db_mode: string | null
  }
  counts: { members: number; documents: number }
  auth: {
    auth_disabled: boolean
    cookie_secure: boolean
    authenticated: boolean
  }
  llm: SystemStatusLlm
  /** Present on every engine; absent only on a pre-Logos backend. */
  logos?: LogosStatus
  /** Backup feature flags — absent in Basecamp. */
  backups?: { available: boolean; configured: boolean; attention: boolean }
}

// ---------------------------------------------------------------------------
// Backups (routers/backups.py)
// ---------------------------------------------------------------------------

export type BackupKind = 'local' | 'sftp' | 's3' | 'rclone'
export type BackupFrequency = 'every_6_hours' | 'daily' | 'weekly'
export type BackupKeyState = 'none' | 'unconfirmed' | 'ready'
export type BackupDestinationStatus = 'never' | 'ok' | 'failed' | 'overdue' | 'paused'

export interface BackupSchedule {
  enabled: boolean
  frequency: BackupFrequency
  /** "HH:MM", server local time. */
  time: string
  /** 0 = Monday … 6 = Sunday; used only for weekly. */
  weekday: number
  keep_daily: number
  keep_weekly: number
  keep_monthly: number
  alert_after_days: number
}

export interface BackupTargetInput {
  name: string
  kind: BackupKind
  path?: string
  host?: string
  user?: string
  port?: number
  endpoint?: string
  bucket?: string
  prefix?: string
  region?: string
  access_key?: string
  secret_key?: string
  remote?: string
  heartbeat_url?: string
}

export interface BackupTargetPatchBody {
  name?: string
  enabled?: boolean
  heartbeat_url?: string
  access_key?: string
  secret_key?: string
}

export interface BackupDestination {
  id: string
  name: string
  kind: BackupKind
  enabled: boolean
  /** Display text, e.g. "/mnt/usb/kindesk", "user@host:/path"; never a secret. */
  location: string
  has_heartbeat: boolean
  status: BackupDestinationStatus
  /** Last successful scheduled/manual pass, changed or not. */
  last_checked_at: string | null
  /** Last time a snapshot was actually made. */
  last_backup_at: string | null
  last_verified_at: string | null
  /** Plain sentence, no paths or secrets. */
  last_error: string | null
  last_error_at: string | null
  next_run_at: string | null
}

export interface BackupRunning {
  destination_id: string
  action: 'backup' | 'check' | 'restore'
}

export type BackupRestoreState = 'none' | 'preparing' | 'ready' | 'restarting'

export interface BackupRestoreResult {
  ok: boolean
  at: string
  backup_created_at: string | null
  message: string
}

export interface BackupRestoreStatus {
  state: BackupRestoreState
  destination_name: string | null
  snapshot_id: string | null
  backup_created_at: string | null
  members: number | null
  documents: number | null
  /** Last preparation failure, plain sentence; cleared by the next attempt or cancel. */
  error: string | null
  /** False → the person must restart KinDesk themselves after confirming. */
  can_restart: boolean
  last_result: BackupRestoreResult | null
  previous_copies: { count: number; newest_at: string | null }
}

export interface BackupStatus {
  /** Version text, or null if missing. */
  tools: { restic: string | null; rclone: string | null }
  key: BackupKeyState
  schedule: BackupSchedule
  destinations: BackupDestination[]
  running: BackupRunning | null
  attention: boolean
  rclone_config_command: string
  restore: BackupRestoreStatus
  /** False when KINDESK_AUTH_DISABLED. */
  passphrase_required: boolean
}

export interface BackupSnapshot {
  id: string
  created_at: string
  members: number | null
  documents: number | null
  /** False when another KinDesk install made it. */
  this_vault: boolean
}

export interface BackupKeyResult {
  /** The text only when newly generated. */
  recovery_key: string | null
}

export interface AiServerConfig {
  custom: boolean
  url: string
  model: string
  vision: boolean
}

export interface AiServerTestResult {
  ok: boolean
  url?: string
  models?: string[]
  error?: string
}

// ---------------------------------------------------------------------------
// Demo family (routers/system.py demo endpoints)
// ---------------------------------------------------------------------------

export interface DemoResetResult {
  members: string[]
  documents: number
  biomarkers: number
}

export interface DemoClearResult {
  cleared: number
  member_ids: string[]
}

// ---------------------------------------------------------------------------
// Lab parameter directory & trend series (routers/labs.py)
// ---------------------------------------------------------------------------

/** One distinct lab parameter for a member (routers/labs.py). */
export interface BiomarkerParameterSummary {
  /** canonical_key, else display_name, else raw_name (trimmed). */
  key: string
  display_name: string
  loinc_code: string | null
  /** Total readings for this parameter. */
  count: number
  /** Readings whose status is 'high' or 'low'. */
  out_of_range_count: number
  /** Earliest / latest effective date (YYYY-MM-DD), or null when undated. */
  first_seen: string | null
  last_seen: string | null
  latest_value_num: number | null
  latest_value_text: string | null
  latest_comparator: string | null
  latest_unit: string | null
  latest_status: MarkerStatus | null
  latest_ref_low: number | null
  latest_ref_high: number | null
}

export interface BiomarkerSeriesPoint {
  id: number
  /** Effective date: observed_on → report_date → document/row created date. */
  observed_on: string | null
  value_num: number | null
  value_text: string | null
  comparator: string | null
  unit: string | null
  ref_low: number | null
  ref_high: number | null
  ref_text: string | null
  status: MarkerStatus | null
  method: string | null
  verified: number
  document_id: string | null
  document_title: string | null
}

export interface BiomarkerSeries {
  key: string
  display_name: string
  loinc_code: string | null
  /** From the most recent reading that has them (else catalog default). */
  unit: string | null
  ref_low: number | null
  ref_high: number | null
  /** Chronological (oldest → newest). */
  points: BiomarkerSeriesPoint[]
}

// ---------------------------------------------------------------------------
// DICOM imaging studies (routers/dicom.py)
// ---------------------------------------------------------------------------

export interface DicomInstanceMeta {
  id: string
  series_id: string
  sop_instance_uid: string
  instance_number: number | null
  slice_location: number | null
  rows: number | null
  cols: number | null
  num_frames: number
  window_center: number | null
  window_width: number | null
  photometric: string | null
  pixel_spacing_y: number | null
  pixel_spacing_x: number | null
  slice_thickness: number | null
  file_size: number | null
}

export interface DicomSeries {
  id: string
  document_id: string
  member_id: string
  series_uid: string
  series_number: number | null
  series_description: string | null
  modality: string | null
  body_part: string | null
  rows: number | null
  cols: number | null
  slice_count: number
  window_center: number | null
  window_width: number | null
  pixel_spacing_y: number | null
  pixel_spacing_x: number | null
  slice_thickness: number | null
  instances: DicomInstanceMeta[]
}

export interface DicomStudyMeta {
  document_id: string
  member_id: string
  study_uid: string
  study_date: string | null
  study_description: string | null
  modalities: string[]
  body_part: string | null
  institution_name: string | null
  patient_name_raw: string | null
  series_count: number
  instance_count: number
  total_bytes: number
}

export interface DicomStudyPayload {
  document: DocumentRecord
  study: DicomStudyMeta
  series: DicomSeries[]
  added?: number
  duplicates?: number
  skipped?: number
}

export interface DicomBatchUploadResult {
  document_id: string
  added: number
  duplicates: number
  skipped: number
  series_count: number
  total_instances: number
}

export interface DecodedDicomPixels {
  rows: number
  cols: number
  format: 'int16' | 'rgb8'
  int16?: Int16Array
  rgb8?: Uint8Array
  windowCenter: number
  windowWidth: number
  photometric: string
  minVal: number
  maxVal: number
}

// ---------------------------------------------------------------------------
// SSE plumbing
// ---------------------------------------------------------------------------

export interface SSEEvent {
  event: string
  data: unknown
}

// ---------------------------------------------------------------------------
// Patient history timeline (Phase A)
// ---------------------------------------------------------------------------

export type ProfileTab = 'medications' | 'allergies' | 'conditions' | 'vitals' | 'vaccinations'

export type TimelineEventType =
  | 'document'
  | 'condition'
  | 'medication'
  | 'allergy'
  | 'scenario'
  | 'vital'
  | 'immunization'

/** Where one event opens: a Reports document, an episode, or a Profile row. */
export interface TimelineLink {
  route: 'reports' | 'profile' | 'labs'
  doc_id: string | null
  scenario_id: number | null
  tab: ProfileTab | null
  item_id: number | null
}

export interface TimelineAbnormalMarker {
  key: string | null
  display_name: string | null
  value_num: number | null
  value_text: string | null
  unit: string | null
  status: string | null
}

export interface TimelineVitalEntry {
  id: number
  kind: string
  value_num: number
  unit: string | null
  observed_at: string
  verified: boolean
}

/** Source-specific payload; only the keys of the event's type are present. */
export interface TimelineEventMeta {
  // document
  doc_id?: string
  kind?: string | null
  modality?: string | null
  mime_type?: string | null
  provider_org?: string | null
  page_count?: number | null
  patient_mismatch?: boolean
  scenario_ids?: number[]
  condition_ids?: number[]
  is_dicom?: boolean
  dicom_series_count?: number
  dicom_instance_count?: number
  biomarker_count?: number
  abnormal_count?: number
  abnormal_markers?: TimelineAbnormalMarker[]
  // condition
  condition_id?: number
  icd10?: string | null
  course?: ConditionCourse | string
  tracked_biomarkers?: string[]
  /** Condition events carry the linked counts; scenario events carry their own. */
  document_count?: number
  medication_count?: number
  scenario_count?: number
  // medication (also carries condition_id)
  medication_id?: number
  dose?: string | null
  frequency?: string | null
  indication?: string | null
  prescriber?: string | null
  active?: boolean
  // allergy
  allergy_id?: number
  severity?: string | null
  reaction?: string | null
  // scenario (also carries condition_id)
  scenario_id?: number
  color?: string | null
  condition_name?: string | null
  // vital
  count?: number
  entries?: TimelineVitalEntry[]
  // immunization
  immunization_id?: number
  vaccine_key?: string | null
  antigens?: string[]
  brand_name?: string | null
  dose_label?: string | null
  due_on?: string | null
  lot_number?: string | null
}

export interface TimelineEvent {
  id: string
  event_type: TimelineEventType
  event_date: string | null
  end_date: string | null
  undated: boolean
  fallback_date: string | null
  title: string
  subtitle: string | null
  summary: string | null
  status: string | null
  verified: boolean
  link: TimelineLink
  source_doc_id: string | null
  meta: TimelineEventMeta
}

export interface TimelineResponse {
  member_id: string
  total: number
  available_years: number[]
  undated_count: number
  counts_by_type: Record<TimelineEventType, number>
  /** Every condition of the member, filter or not — the pinned strip. */
  ongoing_conditions: Condition[]
  events: TimelineEvent[]
}

export interface TimelineParams {
  types?: string | null
  includeVitals?: boolean
  scenarioId?: number | null
  conditionId?: number | null
  year?: string | null
  dateFrom?: string | null
  dateTo?: string | null
}
