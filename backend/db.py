"""SQLite (WAL + foreign_keys=ON + FTS5) schema and member CRUD for KinDesk."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from .normalizer import detect_patient_mismatch, parse_indian_date
from .vault import delete_member_files, harden_db_files

_SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    sync_uid            TEXT,
    lists_done_json     TEXT,
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    former_names_json   TEXT NOT NULL DEFAULT '[]',
    relationship        TEXT,
    birth_year          INTEGER,
    blood_group         TEXT,
    date_of_birth       TEXT,
    sex_at_birth        TEXT,
    avatar_color        TEXT,
    allergies_json      TEXT NOT NULL DEFAULT '[]',
    medications_json    TEXT NOT NULL DEFAULT '[]',
    conditions_json     TEXT NOT NULL DEFAULT '[]',
    is_demo             INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    sync_uid            TEXT,
    id                      TEXT PRIMARY KEY,
    member_id               TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    kind                    TEXT,
    modality                TEXT,
    title                   TEXT,
    original_filename       TEXT,
    mime_type               TEXT,
    file_uuid               TEXT,
    page_count              INTEGER,
    report_date             TEXT,
    extracted_patient_name  TEXT,
    patient_mismatch        INTEGER NOT NULL DEFAULT 0,
    patient_mismatch_note   TEXT,
    summary                 TEXT,
    notes                   TEXT,
    sha256                  TEXT,
    structured_notes_json   TEXT,
    reasoning_trace         TEXT,
    provider_org            TEXT,
    status                  TEXT,
    error_message           TEXT,
    llm_tier_used           TEXT,
    is_demo                 INTEGER NOT NULL DEFAULT 0,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS document_pages (
    sync_uid            TEXT,
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id     TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_num        INTEGER NOT NULL,
    image_relpath   TEXT,
    extracted_text  TEXT
);

CREATE TABLE IF NOT EXISTS biomarkers (
    sync_uid            TEXT,
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id         TEXT REFERENCES documents(id) ON DELETE CASCADE,
    member_id           TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    canonical_key       TEXT,
    display_name        TEXT,
    raw_name            TEXT,
    method              TEXT,
    loinc_code          TEXT,
    value_num           REAL,
    value_text          TEXT,
    comparator          TEXT,
    unit                TEXT,
    ucum_code           TEXT,
    raw_value_num       REAL,
    raw_unit            TEXT,
    ref_low             REAL,
    ref_high            REAL,
    ref_text            TEXT,
    status              TEXT,
    page_num            INTEGER,
    observed_on         TEXT,
    verified            INTEGER NOT NULL DEFAULT 0,
    original_ai_value   TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingestion_jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT REFERENCES documents(id) ON DELETE CASCADE,
    member_id   TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    state       TEXT NOT NULL DEFAULT 'queued',
    stage       TEXT,
    progress    REAL NOT NULL DEFAULT 0,
    error       TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id          TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    role               TEXT NOT NULL,
    content            TEXT,
    thinking           TEXT,
    tool_traces_json   TEXT,
    llm_tier           TEXT,
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS medications (
    sync_uid            TEXT,
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id       TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    document_id     TEXT REFERENCES documents(id) ON DELETE SET NULL,
    condition_id    INTEGER REFERENCES conditions(id) ON DELETE SET NULL,
    name            TEXT NOT NULL,
    dose            TEXT,
    route           TEXT,
    frequency       TEXT,
    started_on      TEXT,
    ended_on        TEXT,
    indication      TEXT,
    prescriber      TEXT,
    notes           TEXT,
    active          INTEGER NOT NULL DEFAULT 1,
    verified        INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS allergies (
    sync_uid            TEXT,
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id       TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    document_id     TEXT REFERENCES documents(id) ON DELETE SET NULL,
    substance       TEXT NOT NULL,
    reaction        TEXT,
    severity        TEXT NOT NULL DEFAULT 'unknown',
    noted_on        TEXT,
    notes           TEXT,
    verified        INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS conditions (
    sync_uid            TEXT,
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id               TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    document_id             TEXT REFERENCES documents(id) ON DELETE SET NULL,
    name                    TEXT NOT NULL,
    icd10                   TEXT,
    diagnosed_on            TEXT,
    resolved_on             TEXT,
    status                  TEXT NOT NULL DEFAULT 'active',
    course                  TEXT NOT NULL DEFAULT 'chronic',
    tracked_biomarkers_json TEXT NOT NULL DEFAULT '[]',
    notes                   TEXT,
    verified                INTEGER NOT NULL DEFAULT 1,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vitals (
    sync_uid            TEXT,
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id       TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    document_id     TEXT REFERENCES documents(id) ON DELETE SET NULL,
    kind            TEXT NOT NULL,
    value_num       REAL NOT NULL,
    unit            TEXT,
    observed_at     TEXT NOT NULL,
    notes           TEXT,
    verified        INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS immunizations (
    sync_uid            TEXT,
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id        TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    document_id      TEXT REFERENCES documents(id) ON DELETE SET NULL,
    vaccine_key      TEXT,
    vaccine_name     TEXT NOT NULL,
    brand_name       TEXT,
    antigens_json    TEXT NOT NULL DEFAULT '[]',
    dose_label       TEXT,
    administered_on  TEXT,
    due_on           TEXT,
    status           TEXT NOT NULL DEFAULT 'completed',
    lot_number       TEXT,
    provider_org     TEXT,
    notes            TEXT,
    verified         INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scenarios (
    sync_uid            TEXT,
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    member_id   TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    condition_id INTEGER REFERENCES conditions(id) ON DELETE SET NULL,
    title       TEXT NOT NULL,
    description TEXT,
    started_on  TEXT,
    ended_on    TEXT,
    status      TEXT NOT NULL DEFAULT 'active',
    color       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scenario_documents (
    scenario_id INTEGER NOT NULL REFERENCES scenarios(id) ON DELETE CASCADE,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    PRIMARY KEY (scenario_id, document_id)
);

CREATE TABLE IF NOT EXISTS condition_documents (
    condition_id INTEGER NOT NULL REFERENCES conditions(id) ON DELETE CASCADE,
    document_id  TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    PRIMARY KEY (condition_id, document_id)
);

CREATE TABLE IF NOT EXISTS dicom_studies (
    sync_uid            TEXT,
    document_id         TEXT PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    member_id           TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    study_uid           TEXT NOT NULL,
    study_date          TEXT,
    study_description   TEXT,
    modalities_json     TEXT NOT NULL DEFAULT '[]',
    body_part           TEXT,
    institution_name    TEXT,
    patient_name_raw    TEXT,
    series_count        INTEGER NOT NULL DEFAULT 0,
    instance_count      INTEGER NOT NULL DEFAULT 0,
    total_bytes         INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dicom_series (
    sync_uid            TEXT,
    id                  TEXT PRIMARY KEY,
    document_id         TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    member_id           TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    series_uid          TEXT NOT NULL,
    series_number       INTEGER,
    series_description  TEXT,
    modality            TEXT,
    body_part           TEXT,
    rows                INTEGER,
    cols                INTEGER,
    slice_count         INTEGER NOT NULL DEFAULT 0,
    window_center       REAL,
    window_width        REAL,
    pixel_spacing_y     REAL,
    pixel_spacing_x     REAL,
    slice_thickness     REAL,
    created_at          TEXT NOT NULL,
    UNIQUE(document_id, series_uid)
);

CREATE TABLE IF NOT EXISTS dicom_instances (
    sync_uid            TEXT,
    id                  TEXT PRIMARY KEY,
    series_id           TEXT NOT NULL REFERENCES dicom_series(id) ON DELETE CASCADE,
    document_id         TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    member_id           TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    sop_instance_uid    TEXT NOT NULL,
    instance_number     INTEGER,
    slice_location      REAL,
    relpath             TEXT NOT NULL,
    rows                INTEGER,
    cols                INTEGER,
    num_frames          INTEGER NOT NULL DEFAULT 1,
    window_center       REAL,
    window_width        REAL,
    rescale_slope       REAL NOT NULL DEFAULT 1.0,
    rescale_intercept   REAL NOT NULL DEFAULT 0.0,
    photometric         TEXT,
    pixel_spacing_y     REAL,
    pixel_spacing_x     REAL,
    slice_thickness     REAL,
    file_size           INTEGER,
    sha256              TEXT,
    created_at          TEXT NOT NULL,
    UNIQUE(series_id, sop_instance_uid)
);

CREATE VIRTUAL TABLE IF NOT EXISTS guidelines_fts USING fts5(
    topic, source_org, title, content, biomarkers,
    tokenize='porter unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    document_id UNINDEXED,
    member_id UNINDEXED,
    title,
    notes,
    summary,
    provider_org,
    body_text,
    tokenize='porter unicode61'
);

CREATE INDEX IF NOT EXISTS idx_documents_member_id ON documents(member_id);
CREATE INDEX IF NOT EXISTS idx_documents_member_sha256 ON documents(member_id, sha256);
CREATE INDEX IF NOT EXISTS idx_document_pages_document_id ON document_pages(document_id);
CREATE INDEX IF NOT EXISTS idx_biomarkers_member_id ON biomarkers(member_id);
CREATE INDEX IF NOT EXISTS idx_biomarkers_document_id ON biomarkers(document_id);
CREATE INDEX IF NOT EXISTS idx_biomarkers_canonical_key ON biomarkers(canonical_key);
CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_member_id ON ingestion_jobs(member_id);
CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_document_id ON ingestion_jobs(document_id);
CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_state ON ingestion_jobs(state);
CREATE INDEX IF NOT EXISTS idx_chat_messages_member_id ON chat_messages(member_id);
CREATE INDEX IF NOT EXISTS idx_medications_member_active ON medications(member_id, active);
CREATE INDEX IF NOT EXISTS idx_allergies_member_id ON allergies(member_id);
CREATE INDEX IF NOT EXISTS idx_conditions_member_id ON conditions(member_id);
CREATE INDEX IF NOT EXISTS idx_vitals_member_kind_observed ON vitals(member_id, kind, observed_at);
CREATE INDEX IF NOT EXISTS idx_immunizations_member_id ON immunizations(member_id);
CREATE INDEX IF NOT EXISTS idx_immunizations_member_date ON immunizations(member_id, administered_on);
CREATE INDEX IF NOT EXISTS idx_scenarios_member_id ON scenarios(member_id);
CREATE INDEX IF NOT EXISTS idx_scenario_documents_document_id ON scenario_documents(document_id);
CREATE INDEX IF NOT EXISTS idx_condition_documents_document_id ON condition_documents(document_id);
CREATE INDEX IF NOT EXISTS idx_medications_condition_id ON medications(condition_id);
CREATE INDEX IF NOT EXISTS idx_scenarios_condition_id ON scenarios(condition_id);
CREATE INDEX IF NOT EXISTS idx_dicom_studies_member_id ON dicom_studies(member_id);
CREATE INDEX IF NOT EXISTS idx_dicom_series_document_id ON dicom_series(document_id);
CREATE INDEX IF NOT EXISTS idx_dicom_series_member_id ON dicom_series(member_id);
CREATE INDEX IF NOT EXISTS idx_dicom_instances_series_id ON dicom_instances(series_id);
CREATE INDEX IF NOT EXISTS idx_dicom_instances_document_id ON dicom_instances(document_id);

-- Logos phase 2a: immutable sync_uid (UUIDv7) on every synced entity table.
-- The unique indexes below reference a column a pre-phase-2 vault does not have,
-- so init_db() widens legacy tables with ALTER TABLE *before* this script runs.
CREATE UNIQUE INDEX IF NOT EXISTS idx_members_sync_uid ON members(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_documents_sync_uid ON documents(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_document_pages_sync_uid ON document_pages(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_biomarkers_sync_uid ON biomarkers(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_medications_sync_uid ON medications(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_allergies_sync_uid ON allergies(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_conditions_sync_uid ON conditions(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_vitals_sync_uid ON vitals(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_immunizations_sync_uid ON immunizations(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_scenarios_sync_uid ON scenarios(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dicom_studies_sync_uid ON dicom_studies(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dicom_series_sync_uid ON dicom_series(sync_uid);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dicom_instances_sync_uid ON dicom_instances(sync_uid);

CREATE TABLE IF NOT EXISTS sync_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_events (
    seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id       TEXT NOT NULL UNIQUE,
    hlc            TEXT NOT NULL,
    kind           TEXT NOT NULL,
    origin_device  TEXT NOT NULL,
    payload        TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_events_hlc ON sync_events(hlc, event_id);

CREATE TABLE IF NOT EXISTS sync_field_clocks (
    entity_table    TEXT NOT NULL,
    entity_sync_uid TEXT NOT NULL,
    field_name      TEXT NOT NULL,
    hlc             TEXT NOT NULL,
    event_id        TEXT NOT NULL,
    PRIMARY KEY (entity_table, entity_sync_uid, field_name)
);

CREATE TABLE IF NOT EXISTS sync_tombstones (
    entity_table    TEXT NOT NULL,
    entity_sync_uid TEXT NOT NULL,
    hlc             TEXT NOT NULL,
    event_id        TEXT NOT NULL,
    hard_deleted    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (entity_table, entity_sync_uid)
);

CREATE TABLE IF NOT EXISTS sync_deferred_events (
    event_id       TEXT PRIMARY KEY,
    hlc            TEXT NOT NULL,
    kind           TEXT NOT NULL,
    origin_device  TEXT NOT NULL,
    payload        TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    reason         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_deferred_hlc ON sync_deferred_events(hlc, event_id);

CREATE TABLE IF NOT EXISTS sync_extraction_runs (
    document_sync_uid  TEXT NOT NULL,
    extraction_run_id  TEXT NOT NULL,
    hlc                TEXT NOT NULL,
    is_reextract       INTEGER NOT NULL DEFAULT 0,
    is_winner          INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (document_sync_uid, extraction_run_id)
);

CREATE TABLE IF NOT EXISTS sync_extraction_rows (
    document_sync_uid  TEXT NOT NULL,
    extraction_run_id  TEXT NOT NULL,
    entity_table       TEXT NOT NULL,
    entity_sync_uid    TEXT NOT NULL,
    PRIMARY KEY (document_sync_uid, extraction_run_id, entity_table, entity_sync_uid)
);

CREATE TABLE IF NOT EXISTS blob_refs (
    blob_id      TEXT PRIMARY KEY,
    storage_cid  TEXT,
    relpath      TEXT,
    size         INTEGER NOT NULL DEFAULT 0,
    chunk_count  INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

-- Local-only approval for downloading a held-back DICOM study. Never synced.
CREATE TABLE IF NOT EXISTS file_fetch_approvals (
    document_id TEXT PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    created_at  TEXT NOT NULL
);
"""

# The 13 entity tables that carry a sync_uid and take part in the event log.
# ``ingestion_jobs`` / ``chat_messages`` stay local-only; the two join tables
# have no surrogate id of their own and are synced as link events.
SYNCED_ENTITY_TABLES = (
    "members",
    "documents",
    "document_pages",
    "biomarkers",
    "medications",
    "allergies",
    "conditions",
    "vitals",
    "immunizations",
    "scenarios",
    "dicom_studies",
    "dicom_series",
    "dicom_instances",
)

# Closed vocabularies shared by the clinical router and the ingestion worker.
ALLERGY_SEVERITIES = ("mild", "moderate", "severe", "unknown")
CONDITION_STATUSES = ("active", "resolved", "remission", "suspected")
CONDITION_COURSES = ("chronic", "acute", "recurrent")
SCENARIO_STATUSES = ("active", "monitoring", "resolved", "archived")
IMMUNIZATION_STATUSES = ("completed", "scheduled", "skipped", "contraindicated")
VACCINE_SCHEDULES = ("iap", "uip")
VITAL_KINDS = (
    "bp_systolic",
    "bp_diastolic",
    "pulse",
    "weight_kg",
    "height_cm",
    "spo2",
    "temp_c",
    "glucose_mg_dl",
)


def normalize_vital_kind(raw: str | None) -> str | None:
    """Canonical snake_case for the known vital kinds; free text is preserved.

    ``"BP Systolic"`` / ``"bp-systolic"`` both become ``bp_systolic`` so one
    kind filter finds every spelling; anything unknown is kept verbatim.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    candidate = re.sub(r"[\s\-]+", "_", text.lower())
    return candidate if candidate in VITAL_KINDS else text


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_connection(db_path: Path) -> sqlite3.Connection:
    """Open a hardened connection: Row factory, FK enforcement, WAL, busy timeout."""
    conn = sqlite3.connect(db_path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 15000;")
    return conn


def init_db(db_path: Path) -> None:
    """Create the full schema (idempotent) and lock db + sidecar file modes to 0600."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(db_path)
    try:
        # Idempotent, non-destructive migration for databases created before the
        # documents.notes / documents.sha256 columns existed. Runs BEFORE the
        # schema script: a legacy documents table would otherwise make
        # idx_documents_member_sha256 fail with "no such column: sha256".
        doc_columns = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
        if doc_columns:  # empty when the table does not exist yet
            if "notes" not in doc_columns:
                conn.execute("ALTER TABLE documents ADD COLUMN notes TEXT;")
            if "sha256" not in doc_columns:
                conn.execute("ALTER TABLE documents ADD COLUMN sha256 TEXT;")
            if "report_date" not in doc_columns:
                conn.execute("ALTER TABLE documents ADD COLUMN report_date TEXT;")
            conn.commit()
        # Same rule for the P4 profile columns: CREATE TABLE IF NOT EXISTS never
        # widens an existing members table, so pre-P4 vaults are widened here.
        member_columns = {row[1] for row in conn.execute("PRAGMA table_info(members)")}
        if member_columns:
            if "blood_group" not in member_columns:
                conn.execute("ALTER TABLE members ADD COLUMN blood_group TEXT;")
            if "date_of_birth" not in member_columns:
                conn.execute("ALTER TABLE members ADD COLUMN date_of_birth TEXT;")
            if "former_names_json" not in member_columns:
                conn.execute(
                    "ALTER TABLE members ADD COLUMN former_names_json TEXT NOT NULL DEFAULT '[]';"
                )
            conn.commit()
        # Phase B: long-term conditions. idx_medications_condition_id /
        # idx_scenarios_condition_id reference columns a pre-Phase-B table does
        # not have, so the widening has to happen before the schema script.
        condition_columns = {row[1] for row in conn.execute("PRAGMA table_info(conditions)")}
        if condition_columns:
            if "course" not in condition_columns:
                conn.execute(
                    "ALTER TABLE conditions ADD COLUMN course TEXT NOT NULL DEFAULT 'chronic';"
                )
            if "tracked_biomarkers_json" not in condition_columns:
                conn.execute(
                    "ALTER TABLE conditions ADD COLUMN tracked_biomarkers_json"
                    " TEXT NOT NULL DEFAULT '[]';"
                )
            conn.commit()
        medication_columns = {row[1] for row in conn.execute("PRAGMA table_info(medications)")}
        if medication_columns and "condition_id" not in medication_columns:
            conn.execute(
                "ALTER TABLE medications ADD COLUMN condition_id INTEGER"
                " REFERENCES conditions(id) ON DELETE SET NULL;"
            )
            conn.commit()
        scenario_columns = {row[1] for row in conn.execute("PRAGMA table_info(scenarios)")}
        if scenario_columns and "condition_id" not in scenario_columns:
            conn.execute(
                "ALTER TABLE scenarios ADD COLUMN condition_id INTEGER"
                " REFERENCES conditions(id) ON DELETE SET NULL;"
            )
            conn.commit()
        # Logos phase 2a: every synced table gets an immutable sync_uid (UUIDv7)
        # with a UNIQUE index. The index references a column a pre-phase-2 vault
        # does not have, so the widening MUST happen before the schema script.
        for table in SYNCED_ENTITY_TABLES:
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if columns and "sync_uid" not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN sync_uid TEXT;")
                conn.commit()
        member_columns = {row[1] for row in conn.execute("PRAGMA table_info(members)")}
        if member_columns and "lists_done_json" not in member_columns:
            conn.execute("ALTER TABLE members ADD COLUMN lists_done_json TEXT;")
            conn.commit()
        conn.executescript(_SCHEMA)
        # Idempotent, non-destructive migration for databases created before
        # the biomarkers.method (assay method) column existed.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(biomarkers)")}
        if "method" not in columns:
            conn.execute("ALTER TABLE biomarkers ADD COLUMN method TEXT;")
        conn.commit()
        _migrate_legacy_clinical_lists(conn)
        # Logos phase 2a: every existing row gets a UUIDv7 sync_uid and every
        # vault a persistent device id. Both are idempotent and run on each boot.
        from .sync_fold import backfill_sync_uids, ensure_device_id

        backfill_sync_uids(conn)
        ensure_device_id(conn)
        # Heal legacy/non-ISO report_date values and fill missing dates from
        # DICOM study_date / biomarker observed_on evidence.
        _backfill_document_dates(conn)
        # Pre-P1 documents stored on disk before sha256 existed get hashed here
        # so byte-exact duplicate detection catches re-uploads of older files too.
        _backfill_document_sha256(conn, db_path.parent / "files")
        # Pre-P3 databases (and any row whose FTS mirror drifted) are healed here.
        backfill_documents_fts(conn)
        harden_db_files(db_path)
    finally:
        conn.close()


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _backfill_document_dates(conn: sqlite3.Connection) -> int:
    """Idempotent startup backfill for ``documents.report_date``.

    1. Normalizes non-ISO ``report_date`` values (``03/04/2026``, ``March 2024``,
       ``20260403``, …) to ISO ``YYYY-MM-DD`` via :func:`parse_indian_date`.
    2. Fills empty/NULL ``report_date`` from evidence: the linked DICOM
       ``study_date`` first, else the ``max`` of the document's biomarker
       ``observed_on`` dates.

    Returns the number of updated rows; commits only when rows changed.
    """
    count = 0
    rows = conn.execute(
        "SELECT id, report_date FROM documents"
        " WHERE report_date IS NOT NULL AND TRIM(report_date) != ''"
    ).fetchall()
    for row in rows:
        raw = row["report_date"]
        if _ISO_DATE_RE.match(raw):
            continue
        parsed = parse_indian_date(raw)
        if parsed is not None and parsed != raw:
            conn.execute(
                "UPDATE documents SET report_date = ? WHERE id = ?",
                (parsed, row["id"]),
            )
            count += 1
    for row in conn.execute(
        "SELECT id, member_id FROM documents"
        " WHERE report_date IS NULL OR TRIM(report_date) = ''"
    ).fetchall():
        healed = None
        study = conn.execute(
            "SELECT study_date FROM dicom_studies"
            " WHERE document_id = ? AND member_id = ?",
            (row["id"], row["member_id"]),
        ).fetchone()
        if study is not None and study["study_date"]:
            healed = parse_indian_date(study["study_date"])
        if healed is None:
            parsed_dates = (
                parse_indian_date(b["observed_on"])
                for b in conn.execute(
                    "SELECT observed_on FROM biomarkers"
                    " WHERE document_id = ? AND member_id = ?"
                    " AND observed_on IS NOT NULL AND TRIM(observed_on) != ''",
                    (row["id"], row["member_id"]),
                )
            )
            dates = [d for d in parsed_dates if d]
            if dates:
                healed = max(dates)
        if healed is not None:
            conn.execute(
                "UPDATE documents SET report_date = ? WHERE id = ?",
                (healed, row["id"]),
            )
            count += 1
    if count:
        conn.commit()
    return count


_SHA256_MIME_EXT = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/tiff": ".tif",
}


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _backfill_document_sha256(conn: sqlite3.Connection, files_root: Path) -> int:
    """Idempotent startup backfill of ``documents.sha256`` for legacy uploads.

    Pre-P1 uploads have ``sha256 IS NULL`` even though their original bytes live
    under ``files/<member_id>/<file_uuid><ext>``. Hashing them once at startup
    makes byte-exact duplicate detection work for those older documents too.
    """
    doc_cols = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(documents)").fetchall()
    }
    if "sha256" not in doc_cols or "file_uuid" not in doc_cols:
        return 0
    modality_expr = "modality" if "modality" in doc_cols else "NULL AS modality"
    mime_expr = "mime_type" if "mime_type" in doc_cols else "NULL AS mime_type"
    rows = conn.execute(
        f"SELECT id, member_id, {modality_expr}, {mime_expr}, file_uuid FROM documents"
        " WHERE sha256 IS NULL OR TRIM(sha256) = ''"
    ).fetchall()
    if not rows:
        return 0

    count = 0
    for row in rows:
        doc_id = row["id"]
        member_id = row["member_id"]
        sha: str | None = None

        if row["modality"] == "dicom":
            inst_hashes = [
                r["sha256"] or ""
                for r in conn.execute(
                    "SELECT sha256 FROM dicom_instances"
                    " WHERE document_id = ? AND member_id = ?"
                    " ORDER BY sop_instance_uid",
                    (doc_id, member_id),
                ).fetchall()
            ]
            if inst_hashes:
                sha = hashlib.sha256(",".join(inst_hashes).encode("utf-8")).hexdigest()
        else:
            file_uuid = (row["file_uuid"] or "").strip()
            if not file_uuid or "/" in file_uuid or "\\" in file_uuid or ".." in file_uuid:
                continue
            member_dir = (files_root / member_id).resolve()
            if not member_dir.is_dir():
                continue
            ext = _SHA256_MIME_EXT.get(row["mime_type"] or "")
            candidates: list[Path] = []
            if ext:
                candidates.append(member_dir / f"{file_uuid}{ext}")
            candidates.extend(sorted(member_dir.glob(f"{file_uuid}.*")))
            for candidate in candidates:
                try:
                    resolved = candidate.resolve()
                    resolved.relative_to(member_dir)
                except (ValueError, OSError):
                    continue
                if resolved.is_file():
                    sha = _file_sha256(resolved)
                    break

        if sha:
            conn.execute(
                "UPDATE documents SET sha256 = ? WHERE id = ?",
                (sha, doc_id),
            )
            count += 1

    if count:
        conn.commit()
    return count


# Legacy free-text profile lists -> normalized P4 tables.
_LEGACY_CLINICAL_LISTS = (
    ("medications_json", "medications", "name"),
    ("allergies_json", "allergies", "substance"),
    ("conditions_json", "conditions", "name"),
)


def mark_typed_lists_handled(conn: sqlite3.Connection, member_id: str) -> None:
    """Remember every name now in the member's lists, so a start never re-adds it."""
    member = conn.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
    done = json.loads(member["lists_done_json"] or "{}")
    for column, table, _field in _LEGACY_CLINICAL_LISTS:
        names = {str(value).strip().lower() for value in json.loads(member[column] or "[]")}
        done[table] = sorted((set(done.get(table, [])) | names) - {""})
    conn.execute(
        "UPDATE members SET lists_done_json = ? WHERE id = ?",
        (json.dumps({table: names for table, names in done.items() if names}), member_id),
    )


def _migrate_legacy_clinical_lists(conn: sqlite3.Connection) -> int:
    """Copy non-empty ``members.*_json`` strings into the P4 clinical tables.

    A member whose corresponding table already holds rows is left untouched, so
    a profile the household has curated (or cleared) through the Clinical
    Profile UI is never resurrected from the old free-text column. Within one
    legacy list, names are de-duplicated case-insensitively, which also keeps
    repeated ``init_db()`` calls from ever inserting a duplicate.

    Saving the member form adds the rows itself (``sync_fold.add_typed_list_items``);
    this covers lists saved by an older version.

    ``members.lists_done_json`` remembers, on this device only, the names already
    handled. Without it a member whose last row was deleted would get it back at
    the next start.

    The JSON columns are never rewritten — ``members.medications`` /
    ``allergies`` / ``conditions`` stay backward-compatible in API responses.
    """
    now = _utcnow()
    inserted = 0
    members = conn.execute(
        "SELECT id, medications_json, allergies_json, conditions_json, lists_done_json"
        " FROM members"
    ).fetchall()
    for member in members:
        try:
            done = json.loads(member["lists_done_json"] or "{}")
        except (TypeError, ValueError):
            done = {}
        handled = {key: list(names) for key, names in done.items()}
        for column, table, field in _LEGACY_CLINICAL_LISTS:
            raw = member[column]
            if not raw:
                continue
            try:
                values = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(values, list):
                continue
            names = {str(value).strip().lower() for value in values if value is not None}
            seen: set[str] = set(done.get(table, []))
            handled[table] = sorted(seen | (names - {""}))
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE member_id = ? LIMIT 1", (member["id"],)
            ).fetchone():
                continue
            for value in values:
                name = str(value).strip() if value is not None else ""
                if not name or name.lower() in seen:
                    continue
                seen.add(name.lower())
                conn.execute(
                    f"INSERT INTO {table} (member_id, {field}, verified, created_at, updated_at)"
                    " VALUES (?, ?, 1, ?, ?)",
                    (member["id"], name, now, now),
                )
                inserted += 1
        handled = {table: names for table, names in handled.items() if names}
        if handled != done:
            conn.execute(
                "UPDATE members SET lists_done_json = ? WHERE id = ?",
                (json.dumps(handled), member["id"]),
            )
    conn.commit()
    return inserted


# ---------------------------------------------------------------------------
# Condition links (Phase B)
# ---------------------------------------------------------------------------


def parse_tracked_biomarkers(raw: str | None) -> list[str]:
    """``conditions.tracked_biomarkers_json`` -> a list (never None, never junk)."""
    try:
        values = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    return [str(value).strip() for value in values if str(value).strip()]


def condition_document_ids(
    conn: sqlite3.Connection, member_id: str, condition_id: int
) -> set[str]:
    """Every document of ``member_id`` linked to one of THEIR conditions.

    A document is linked through any of the three Phase B paths: the
    ``condition_documents`` join table, the condition's own ``document_id``
    (the report it was diagnosed from), or an episode grouped under the
    condition (``scenarios.condition_id``). Every branch is scoped by
    ``member_id`` AND by document ownership, so a cross-member id can never
    surface here.
    """
    rows = conn.execute(
        "SELECT cd.document_id FROM condition_documents cd"
        " JOIN conditions c ON c.id = cd.condition_id"
        " JOIN documents d ON d.id = cd.document_id"
        " WHERE cd.condition_id = ? AND c.member_id = ? AND d.member_id = ?"
        " UNION"
        " SELECT c.document_id FROM conditions c"
        " JOIN documents d ON d.id = c.document_id"
        " WHERE c.id = ? AND c.member_id = ? AND d.member_id = ?"
        " UNION"
        " SELECT sd.document_id FROM scenario_documents sd"
        " JOIN scenarios s ON s.id = sd.scenario_id"
        " JOIN documents d ON d.id = sd.document_id"
        " WHERE s.condition_id = ? AND s.member_id = ? AND d.member_id = ?",
        (condition_id, member_id, member_id) * 3,
    ).fetchall()
    return {row[0] for row in rows}


def enrich_conditions(
    conn: sqlite3.Connection, member_id: str, rows: list[dict]
) -> list[dict]:
    """Condition rows -> payloads with ``tracked_biomarkers`` + linked counts.

    ``document_count`` counts DISTINCT documents over all three link paths, so
    a report attached both directly and through an episode counts once.
    """
    out: list[dict] = []
    for row in rows:
        data = dict(row)
        data.pop("tracked_biomarkers_json", None)
        condition_id = data["id"]
        data["tracked_biomarkers"] = parse_tracked_biomarkers(
            row.get("tracked_biomarkers_json")
        )
        data["document_count"] = len(
            condition_document_ids(conn, member_id, condition_id)
        )
        data["medication_count"] = int(
            conn.execute(
                "SELECT COUNT(*) FROM medications WHERE member_id = ? AND condition_id = ?",
                (member_id, condition_id),
            ).fetchone()[0]
        )
        data["scenario_count"] = int(
            conn.execute(
                "SELECT COUNT(*) FROM scenarios WHERE member_id = ? AND condition_id = ?",
                (member_id, condition_id),
            ).fetchone()[0]
        )
        out.append(data)
    return out


# ---------------------------------------------------------------------------
# Document full-text index (documents_fts)
# ---------------------------------------------------------------------------

_FTS_INSERT_SQL = (
    "INSERT INTO documents_fts"
    " (document_id, member_id, title, notes, summary, provider_org, body_text)"
    " VALUES (?, ?, ?, ?, ?, ?, ?)"
)

_FTS_COLUMNS = "document_id, member_id, title, notes, summary, provider_org, body_text"

# Token must contain at least one alphanumeric char: a quoted run of pure
# separators tokenizes to nothing and is not a usable FTS5 term.
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]*[A-Za-z0-9][A-Za-z0-9_]*")
_FTS_MAX_TOKENS = 16

# Column ordinals inside documents_fts (0-based) for snippet()/bm25().
_SNIPPET_COLUMNS = (6, 4, 3, 2)  # body_text, summary, notes, title

_SEARCH_SQL = (
    "SELECT documents_fts.document_id AS document_id,"
    " d.title AS title, d.kind AS kind, d.modality AS modality,"
    " d.report_date AS report_date, d.provider_org AS provider_org,"
    " d.status AS status,"
    + ", ".join(
        f"snippet(documents_fts, {ordinal}, '[[', ']]', '…', 12)"
        f" AS snippet_{ordinal}"
        for ordinal in _SNIPPET_COLUMNS
    )
    + ", bm25(documents_fts) AS score"
    " FROM documents_fts JOIN documents d ON d.id = documents_fts.document_id"
    " WHERE documents_fts MATCH ? AND documents_fts.member_id = ?"
    " ORDER BY bm25(documents_fts) ASC LIMIT ?"
)


def _sanitize_fts_query(query: str) -> str | None:
    """FTS5-safe match expression: unique alphanumeric/underscore tokens, each
    quoted and prefix-matched (``"token"*``), joined with OR. Returns None when
    nothing usable remains.

    Quoting every token makes FTS5 operators (``OR``/``NOT``/``NEAR``/``:``/
    ``*``/``"``/``)``) inert literals, so a hostile query can never raise
    ``sqlite3.OperationalError: fts5: syntax error``.
    """
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _FTS_TOKEN_RE.findall(query or ""):
        token = match.lower()
        if token not in seen:
            seen.add(token)
            tokens.append(token)
    if not tokens:
        return None
    return " OR ".join(f'"{token}"*' for token in tokens[:_FTS_MAX_TOKENS])


def _fts_values(conn: sqlite3.Connection, doc_id: str) -> tuple | None:
    """The documents_fts row for ``doc_id`` (None when the document is gone)."""
    row = conn.execute(
        "SELECT id, member_id, title, notes, summary, provider_org"
        " FROM documents WHERE id = ?",
        (doc_id,),
    ).fetchone()
    if row is None:
        return None
    body_text = "\n".join(
        text
        for (text,) in conn.execute(
            "SELECT extracted_text FROM document_pages WHERE document_id = ?"
            " ORDER BY page_num",
            (doc_id,),
        )
        if text
    )
    return (row[0], row[1], row[2], row[3], row[4], row[5], body_text)


def sync_document_fts(conn: sqlite3.Connection, doc_id: str) -> None:
    """Rebuild this document's single FTS row from documents + document_pages.

    Deterministic and idempotent: any existing row(s) for ``doc_id`` are deleted
    first, so a document never accumulates duplicates. A deleted document leaves
    no row behind. Does NOT commit — the caller owns the transaction.
    """
    conn.execute("DELETE FROM documents_fts WHERE document_id = ?", (doc_id,))
    values = _fts_values(conn, doc_id)
    if values is None:
        return
    conn.execute(_FTS_INSERT_SQL, values)


def delete_document_fts(conn: sqlite3.Connection, doc_id: str) -> None:
    """Drop every FTS row for one document (call before/with the row delete)."""
    conn.execute("DELETE FROM documents_fts WHERE document_id = ?", (doc_id,))


def delete_member_documents_fts(conn: sqlite3.Connection, member_id: str) -> None:
    """Drop every FTS row for one member — member deletion must leave zero
    orphan rows behind."""
    conn.execute("DELETE FROM documents_fts WHERE member_id = ?", (member_id,))


def backfill_documents_fts(conn: sqlite3.Connection) -> int:
    """Idempotent full sync of documents_fts: writes a row for every document
    that is missing/stale/duplicated and removes orphans whose ``document_id``
    no longer exists in ``documents``. Returns the number of rows written or
    removed (0 when the index already matches the tables).
    """
    existing: dict[str, list[tuple]] = {}
    for row in conn.execute(f"SELECT {_FTS_COLUMNS} FROM documents_fts"):
        existing.setdefault(row[0], []).append(tuple(row))
    doc_ids = [row[0] for row in conn.execute("SELECT id FROM documents")]
    live = set(doc_ids)

    changes = 0
    for doc_id in doc_ids:
        values = _fts_values(conn, doc_id)
        if values is None:
            continue
        rows = existing.get(doc_id)
        if rows is not None and len(rows) == 1 and rows[0] == values:
            continue
        conn.execute("DELETE FROM documents_fts WHERE document_id = ?", (doc_id,))
        conn.execute(_FTS_INSERT_SQL, values)
        changes += 1
    for doc_id in existing:
        if doc_id not in live:
            delete_document_fts(conn, doc_id)
            changes += 1
    conn.commit()
    return changes


def _pick_snippet(row: sqlite3.Row) -> str:
    """First highlighted candidate (body → summary → notes → title); falls back
    to any non-empty candidate, then to metadata, so a hit always has text."""
    candidates = [
        str(row[f"snippet_{ordinal}"] or "").strip() for ordinal in _SNIPPET_COLUMNS
    ]
    for text in candidates:
        if "[[" in text and "]]" in text:
            return text
    for text in candidates:
        if text:
            return text
    fallback = str(row["title"] or row["provider_org"] or "").strip()
    return fallback or "No searchable text."


def search_documents_fts(
    conn: sqlite3.Connection, member_id: str, query: str, limit: int = 30
) -> list[dict]:
    """BM25-ranked full-text search over ONE member's documents.

    Strictly member-scoped (``documents_fts.member_id = ?``); the query is
    sanitized so punctuation/operator-heavy input can never raise an FTS5
    syntax error. Returns ``[]`` when nothing usable remains of the query.
    """
    match = _sanitize_fts_query(query)
    if match is None:
        return []
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 30
    try:
        rows = conn.execute(_SEARCH_SQL, (match, member_id, limit)).fetchall()
    except sqlite3.Error:
        return []
    return [
        {
            "document_id": row["document_id"],
            "title": row["title"],
            "kind": row["kind"],
            "modality": row["modality"],
            "report_date": row["report_date"],
            "provider_org": row["provider_org"],
            "status": row["status"],
            "snippet": _pick_snippet(row),
            "score": float(row["score"]),
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Member CRUD
# ---------------------------------------------------------------------------

_LIST_SQL = (
    "SELECT m.*, (SELECT COUNT(*) FROM documents d WHERE d.member_id = m.id)"
    " AS document_count FROM members m"
)

_JSON_COLUMNS = {
    "former_names": "former_names_json",
    "allergies": "allergies_json",
    "medications": "medications_json",
    "conditions": "conditions_json",
}

_UPDATABLE_COLUMNS = {
    "name": "name",
    "former_names": "former_names_json",
    "relationship": "relationship",
    "birth_year": "birth_year",
    "blood_group": "blood_group",
    "date_of_birth": "date_of_birth",
    "sex_at_birth": "sex_at_birth",
    "avatar_color": "avatar_color",
    "allergies": "allergies_json",
    "medications": "medications_json",
    "conditions": "conditions_json",
}


def normalize_former_names(
    names: list[str] | tuple[str, ...] | None,
    *,
    current_name: str | None = None,
) -> list[str]:
    """Trim, drop blanks, de-duplicate case-insensitively, and omit the current name."""
    cur_norm = " ".join(str(current_name or "").strip().lower().split())
    out: list[str] = []
    seen: set[str] = set()
    for raw in names or ():
        text = " ".join(str(raw or "").strip().split())
        if not text:
            continue
        key = text.lower()
        if key == cur_norm or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def reconcile_member_document_mismatches(
    conn: sqlite3.Connection, member_id: str
) -> int:
    """Re-evaluate ``patient_mismatch`` for all of a member's documents against
    their current ``name`` and ``former_names``. Returns the number of rows updated.
    """
    member = get_member(conn, member_id)
    if member is None:
        return 0
    rows = conn.execute(
        "SELECT id, extracted_patient_name, patient_mismatch, patient_mismatch_note"
        " FROM documents WHERE member_id = ? AND extracted_patient_name IS NOT NULL",
        (member_id,),
    ).fetchall()
    changed = 0
    now = _utcnow()
    for row in rows:
        mismatch, note = detect_patient_mismatch(
            row["extracted_patient_name"],
            member["name"] or "",
            former_names=member.get("former_names") or (),
        )
        new_flag = int(mismatch)
        if new_flag != row["patient_mismatch"] or note != row["patient_mismatch_note"]:
            conn.execute(
                "UPDATE documents SET patient_mismatch = ?, patient_mismatch_note = ?,"
                " updated_at = ? WHERE id = ?",
                (new_flag, note, now, row["id"]),
            )
            changed += 1
    if changed:
        conn.commit()
    return changed


def _member_to_dict(row: sqlite3.Row) -> dict:
    data = dict(row)
    data.pop("lists_done_json", None)
    for key, column in _JSON_COLUMNS.items():
        raw = data.pop(column, None)
        try:
            parsed = json.loads(raw) if raw else []
        except (TypeError, ValueError):
            parsed = []
        data[key] = parsed if isinstance(parsed, list) else []
    return data


def list_members(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(f"{_LIST_SQL} ORDER BY m.created_at, m.id").fetchall()
    return [_member_to_dict(row) for row in rows]


def get_member(conn: sqlite3.Connection, member_id: str) -> dict | None:
    row = conn.execute(f"{_LIST_SQL} WHERE m.id = ?", (member_id,)).fetchone()
    return _member_to_dict(row) if row else None


def create_member(
    conn: sqlite3.Connection,
    member_id: str,
    *,
    name: str,
    former_names: list[str] | None = None,
    relationship: str | None = None,
    birth_year: int | None = None,
    blood_group: str | None = None,
    date_of_birth: str | None = None,
    sex_at_birth: str | None = None,
    avatar_color: str | None = None,
    allergies: list[str] | None = None,
    medications: list[str] | None = None,
    conditions: list[str] | None = None,
    is_demo: int = 0,
) -> dict:
    now = _utcnow()
    cleaned_former = normalize_former_names(former_names, current_name=name)
    conn.execute(
        "INSERT INTO members (id, name, former_names_json, relationship, birth_year,"
        " blood_group, date_of_birth, sex_at_birth, avatar_color, allergies_json,"
        " medications_json, conditions_json, is_demo, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            member_id,
            name,
            json.dumps(cleaned_former),
            relationship,
            birth_year,
            blood_group,
            date_of_birth,
            sex_at_birth,
            avatar_color,
            json.dumps(list(allergies or [])),
            json.dumps(list(medications or [])),
            json.dumps(list(conditions or [])),
            int(is_demo),
            now,
            now,
        ),
    )
    conn.commit()
    return get_member(conn, member_id)


def update_member(
    conn: sqlite3.Connection, member_id: str, updates: dict
) -> dict | None:
    """Apply a partial update; unknown keys are ignored. Returns the member or None.

    When ``name``, ``former_names``, or ``keep_previous_name`` changes the
    member's known names, existing documents for this member have their
    ``patient_mismatch`` flags reconciled immediately.
    """
    name_related = any(
        k in updates for k in ("name", "former_names", "keep_previous_name")
    )
    normalized_updates = dict(updates)
    keep_prev = bool(normalized_updates.pop("keep_previous_name", False))
    if name_related:
        existing = get_member(conn, member_id)
        if existing is None:
            return None
        target_name = (
            str(normalized_updates["name"]).strip()
            if "name" in normalized_updates
            else existing["name"]
        )
        base_former = (
            list(normalized_updates["former_names"] or [])
            if "former_names" in normalized_updates
            else list(existing.get("former_names") or [])
        )
        if keep_prev and existing["name"]:
            old_name = str(existing["name"]).strip()
            if old_name and old_name.lower() != target_name.lower():
                base_former.append(old_name)
        cleaned_former = normalize_former_names(base_former, current_name=target_name)
        if "former_names" in normalized_updates or cleaned_former != list(
            existing.get("former_names") or []
        ):
            normalized_updates["former_names"] = cleaned_former

    assignments: list[str] = []
    params: list[object] = []
    for key, value in normalized_updates.items():
        column = _UPDATABLE_COLUMNS.get(key)
        if column is None:
            continue
        if key in _JSON_COLUMNS:
            value = json.dumps(list(value or []))
        assignments.append(f"{column} = ?")
        params.append(value)
    if not assignments:
        return get_member(conn, member_id)
    assignments.append("updated_at = ?")
    params.append(_utcnow())
    params.append(member_id)
    cur = conn.execute(
        f"UPDATE members SET {', '.join(assignments)} WHERE id = ?", tuple(params)
    )
    conn.commit()
    if cur.rowcount == 0:
        return None
    if name_related:
        reconcile_member_document_mismatches(conn, member_id)
    return get_member(conn, member_id)


def delete_member_with_cleanup(
    db_path: Path,
    data_dir: Path,
    member_id: str,
    *,
    capture: Callable[[sqlite3.Connection], None] | None = None,
    before_delete: Callable[[sqlite3.Connection], None] | None = None,
) -> bool:
    """Cascade-delete member rows (FK ON), then remove member files.

    ``before_delete`` runs inside the SAME transaction, immediately BEFORE the
    row delete: the caller uses it to read the sync uids the FK cascade is about
    to remove, so there is no window in which a concurrent writer can change
    what the purge covers. ``capture`` then runs after the delete in that same
    transaction (M13) to emit the PHI-free ``hard_delete`` event and purge the
    sync log, so a purge failure rolls the whole delete back instead of leaving
    deleted PHI behind. ``secure_delete`` is forced on, and the WAL is
    checkpointed only AFTER the purge has committed and the files are gone.
    """
    conn = get_connection(db_path)
    deleted = False
    try:
        conn.execute("PRAGMA secure_delete = ON;")
        if before_delete is not None:
            before_delete(conn)
        # FTS mirror has no FK, so it must be cleaned explicitly — a deleted
        # member must leave zero searchable rows behind.
        delete_member_documents_fts(conn, member_id)
        cur = conn.execute("DELETE FROM members WHERE id = ?", (member_id,))
        deleted = cur.rowcount > 0
        if deleted and capture is not None:
            capture(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if deleted:
        delete_member_files(data_dir, member_id)
        checkpoint = get_connection(db_path)
        try:
            checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        finally:
            checkpoint.close()
    return deleted
