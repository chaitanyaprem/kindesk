"""Logos phase 2a — sync_uid migration, event log and deterministic fold.

100% synthetic data in throwaway ``tmp_path`` vaults only. Nothing here reads
``data/`` or ``.env``; every name, value and file in this module is invented.
"""
from __future__ import annotations

import itertools
import json
import sqlite3
import time
import uuid
from pathlib import Path

import pytest

from backend import db as db_module
from backend.db import (
    SYNCED_ENTITY_TABLES,
    backfill_documents_fts,
    get_connection,
    init_db,
    search_documents_fts,
)
from backend.demo_seed import reset_demo_family
from backend.sync_fold import (
    apply_sync_events,
    backfill_sync_uids,
    canonical_synced_state,
    compare_clocks,
    emit_genesis_events,
    emit_local_delete,
    emit_local_extraction_completed,
    emit_local_upsert,
    format_hlc,
    generate_uuid7,
    hlc_tick,
    is_valid_sync_uid,
    parse_hlc,
    resolve_vault_member_relpath,
)
from backend.vault import init_vault

NOW = "2026-01-01T00:00:00+00:00"
DEVICE_A = "device-a"
DEVICE_B = "device-b"

_UID_NS = uuid.UUID("00000000-0000-0000-0000-0000000000ff")


def _uid(name: str) -> str:
    """A stable canonical UUID for a synthetic entity (strict sync_uid format)."""
    return str(uuid.uuid5(_UID_NS, name))


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _vault(tmp_path: Path, name: str) -> Path:
    db_path = tmp_path / name / "kindesk.db"
    init_db(db_path)
    return db_path


class _Clock:
    """A deterministic, strictly increasing HLC source."""

    def __init__(self, device: str = DEVICE_A, start_ms: int = 1_700_000_000_000) -> None:
        self.device = device
        self.ms = start_ms
        self.counter = 0

    def tick(self) -> str:
        self.counter += 1
        if self.counter > 999:
            self.counter = 0
            self.ms += 1
        return format_hlc(self.ms, self.counter, self.device)


def _event(
    event_id: str,
    kind: str,
    payload: dict,
    hlc: str,
    *,
    origin: str = DEVICE_A,
    created_at: str = NOW,
) -> dict:
    return {
        "event_id": event_id,
        "hlc": hlc,
        "kind": kind,
        "origin_device": origin,
        "payload": payload,
        "created_at": created_at,
    }


def _member_payload(uid: str, name: str, **extra) -> dict:
    fields = {"name": name, "created_at": NOW, "updated_at": NOW, "is_demo": 0}
    fields.update(extra)
    return {"table": "members", "sync_uid": uid, "fields": fields, "refs": {}}


def _document_payload(uid: str, member_uid: str, **extra) -> dict:
    fields = {"title": "Synthetic report", "created_at": NOW, "updated_at": NOW, "is_demo": 0}
    fields.update(extra)
    return {
        "table": "documents",
        "sync_uid": uid,
        "fields": fields,
        "refs": {"member_sync_uid": member_uid},
    }


def _child_payload(table: str, uid: str, refs: dict, **fields) -> dict:
    payload_fields = {"created_at": NOW, "updated_at": NOW}
    payload_fields.update(fields)
    return {"table": table, "sync_uid": uid, "fields": payload_fields, "refs": refs}


def _read_events(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT event_id, hlc, kind, origin_device, payload, created_at"
        " FROM sync_events ORDER BY seq"
    ).fetchall()
    events = []
    for row in rows:
        event = dict(row)
        event["payload"] = json.loads(event["payload"])
        events.append(event)
    return events


def _legacy_schema_sql() -> str:
    """The pre-phase-2 schema: no ``sync_uid`` column, no sync tables."""
    head = db_module._SCHEMA.split("-- Logos phase 2a")[0]
    return "\n".join(line for line in head.splitlines() if "sync_uid" not in line)


def _seed_legacy_rows(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        INSERT INTO members(id, name, created_at, updated_at)
            VALUES ('legacy-member', 'Legacy Synthetic', '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00');
        INSERT INTO documents(id, member_id, title, created_at, updated_at)
            VALUES ('legacy-doc', 'legacy-member', 'Legacy report',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO document_pages(document_id, page_num, extracted_text)
            VALUES ('legacy-doc', 1, 'legacy synthetic page text');
        INSERT INTO biomarkers(member_id, document_id, canonical_key, created_at, updated_at)
            VALUES ('legacy-member', 'legacy-doc', 'hemoglobin',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO conditions(member_id, name, created_at, updated_at)
            VALUES ('legacy-member', 'Legacy condition',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO medications(member_id, name, created_at, updated_at)
            VALUES ('legacy-member', 'Legacymed',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO allergies(member_id, substance, created_at, updated_at)
            VALUES ('legacy-member', 'Legacy substance',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO vitals(member_id, kind, value_num, observed_at, created_at, updated_at)
            VALUES ('legacy-member', 'pulse', 70.0, '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO immunizations(member_id, vaccine_name, created_at, updated_at)
            VALUES ('legacy-member', 'Legacy vaccine',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO scenarios(member_id, title, created_at, updated_at)
            VALUES ('legacy-member', 'Legacy scenario',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO dicom_studies(document_id, member_id, study_uid, created_at, updated_at)
            VALUES ('legacy-doc', 'legacy-member', '1.2.3.legacy',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO dicom_series(id, document_id, member_id, series_uid, created_at)
            VALUES ('legacy-series', 'legacy-doc', 'legacy-member', '1.2.3.legacy.1',
                    '2026-01-01T00:00:00+00:00');
        INSERT INTO dicom_instances(id, series_id, document_id, member_id,
                                    sop_instance_uid, relpath, created_at)
            VALUES ('legacy-instance', 'legacy-series', 'legacy-doc', 'legacy-member',
                    '1.2.3.legacy.1.1', 'files/legacy-member/legacy.dcm',
                    '2026-01-01T00:00:00+00:00');
        """
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 1. legacy vault migration
# ---------------------------------------------------------------------------


def test_legacy_vault_pre_schema_sync_uid_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy" / "kindesk.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(_legacy_schema_sql())
        _seed_legacy_rows(conn)
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(biomarkers)")
        }
        assert "sync_uid" not in columns
    finally:
        conn.close()

    init_db(db_path)
    conn = get_connection(db_path)
    try:
        for table in SYNCED_ENTITY_TABLES:
            rows = conn.execute(
                f"SELECT rowid, sync_uid FROM {table} ORDER BY rowid"
            ).fetchall()
            assert rows, f"{table} should keep its legacy row"
            previous = ""
            for _rowid, uid in rows:
                assert is_valid_sync_uid(uid), f"{table}: {uid!r}"
                assert uid > previous, "UUIDv7 must increase with insertion order"
                previous = uid
            index = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?",
                (f"idx_{table}_sync_uid",),
            ).fetchone()
            assert index is not None, f"missing unique index for {table}"
        before = {
            table: [
                row[0]
                for row in conn.execute(f"SELECT sync_uid FROM {table} ORDER BY rowid")
            ]
            for table in SYNCED_ENTITY_TABLES
        }
    finally:
        conn.close()

    init_db(db_path)  # second boot must be a no-op
    conn = get_connection(db_path)
    try:
        after = {
            table: [
                row[0]
                for row in conn.execute(f"SELECT sync_uid FROM {table} ORDER BY rowid")
            ]
            for table in SYNCED_ENTITY_TABLES
        }
        assert before == after
    finally:
        conn.close()


def test_generate_uuid7_is_strictly_monotonic() -> None:
    values = [generate_uuid7() for _ in range(2000)]
    assert all(is_valid_sync_uid(value) for value in values)
    assert values == sorted(values)
    assert len(set(values)) == len(values)


# ---------------------------------------------------------------------------
# 2. genesis snapshot + rebuild
# ---------------------------------------------------------------------------


def _seed_full_family(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        INSERT INTO members(id, name, former_names_json, relationship, birth_year,
                            created_at, updated_at)
            VALUES ('fam-1', 'Synthetic One', '["Synthetic Former"]', 'self', 1980,
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO documents(id, member_id, kind, title, notes, extracted_patient_name,
                              created_at, updated_at)
            VALUES ('doc-1', 'fam-1', 'lab', 'Synthetic lab report', 'synthetic note',
                    'Synthetic One', '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00');
        INSERT INTO document_pages(document_id, page_num, image_relpath, extracted_text)
            VALUES ('doc-1', 1, 'files/fam-1/doc-1_p1.png', 'synthetic hemoglobin panel');
        INSERT INTO conditions(member_id, document_id, name, status, course,
                               tracked_biomarkers_json, created_at, updated_at)
            VALUES ('fam-1', 'doc-1', 'Synthetic condition', 'active', 'chronic',
                    '["hemoglobin"]', '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00');
        INSERT INTO condition_documents(condition_id, document_id)
            VALUES ((SELECT id FROM conditions), 'doc-1');
        INSERT INTO medications(member_id, document_id, condition_id, name, dose,
                                created_at, updated_at)
            VALUES ('fam-1', 'doc-1', (SELECT id FROM conditions), 'Syntheticmed',
                    '5 mg', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO allergies(member_id, document_id, substance, severity,
                              created_at, updated_at)
            VALUES ('fam-1', 'doc-1', 'Synthetic substance', 'mild',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO biomarkers(member_id, document_id, canonical_key, display_name,
                               value_num, unit, observed_on, verified,
                               created_at, updated_at)
            VALUES ('fam-1', 'doc-1', 'hemoglobin', 'Hemoglobin', 13.5, 'g/dL',
                    '2026-01-01', 0, '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00');
        INSERT INTO vitals(member_id, document_id, kind, value_num, unit, observed_at,
                           created_at, updated_at)
            VALUES ('fam-1', 'doc-1', 'pulse', 72.0, 'bpm',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00',
                    '2026-01-01T00:00:00+00:00');
        INSERT INTO immunizations(member_id, document_id, vaccine_name, status,
                                  created_at, updated_at)
            VALUES ('fam-1', 'doc-1', 'Synthetic vaccine', 'completed',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO scenarios(member_id, condition_id, title, status, created_at,
                              updated_at)
            VALUES ('fam-1', (SELECT id FROM conditions), 'Synthetic scenario', 'active',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO scenario_documents(scenario_id, document_id)
            VALUES ((SELECT id FROM scenarios), 'doc-1');
        INSERT INTO dicom_studies(document_id, member_id, study_uid, study_date,
                                  created_at, updated_at)
            VALUES ('doc-1', 'fam-1', '1.2.840.synthetic', '2026-01-01',
                    '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        INSERT INTO dicom_series(id, document_id, member_id, series_uid, created_at)
            VALUES ('series-1', 'doc-1', 'fam-1', '1.2.840.synthetic.1',
                    '2026-01-01T00:00:00+00:00');
        INSERT INTO dicom_instances(id, series_id, document_id, member_id,
                                    sop_instance_uid, relpath, created_at)
            VALUES ('instance-1', 'series-1', 'doc-1', 'fam-1', '1.2.840.synthetic.1.1',
                    'files/fam-1/dicom/doc-1/instance-1.dcm',
                    '2026-01-01T00:00:00+00:00');
        """
    )
    conn.commit()
    backfill_documents_fts(conn)


def test_rebuild_from_genesis_events_matches_live_db(tmp_path: Path) -> None:
    # (a) demo rows never sync by default.
    demo_dir = tmp_path / "demo-vault"
    init_vault(demo_dir)
    demo_db = demo_dir / "kindesk.db"
    init_db(demo_db)
    reset_demo_family(demo_db, demo_dir)
    conn = get_connection(demo_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM members WHERE is_demo = 1").fetchone()[0]
        assert emit_genesis_events(conn) == 0
        assert conn.execute("SELECT COUNT(*) FROM sync_events").fetchone()[0] == 0
    finally:
        conn.close()

    # (b) a full synthetic non-demo family rebuilds from its genesis events.
    vault_a = _vault(tmp_path, "vault-a")
    vault_b = _vault(tmp_path, "vault-b")
    conn_a = get_connection(vault_a)
    conn_b = get_connection(vault_b)
    try:
        _seed_full_family(conn_a)
        emitted = emit_genesis_events(conn_a)
        assert emitted > 0
        assert emit_genesis_events(conn_a) == 0  # 100% idempotent

        events = _read_events(conn_a)
        assert len(events) == emitted
        result = apply_sync_events(conn_b, events)
        assert result["rejected"] == 0, result["errors"]
        assert result["deferred"] == 0
        assert result["applied"] == emitted

        state_a = canonical_synced_state(conn_a)
        state_b = canonical_synced_state(conn_b)
        assert state_a == state_b

        # The rebuilt vault's FTS mirror is derived, not copied.
        member_uid = next(iter(state_b["tables"]["members"]))
        member_id = conn_b.execute(
            "SELECT id FROM members WHERE sync_uid = ?", (member_uid,)
        ).fetchone()[0]
        hits = search_documents_fts(conn_b, member_id, "hemoglobin")
        assert hits and hits[0]["title"] == "Synthetic lab report"
    finally:
        conn_a.close()
        conn_b.close()


# ---------------------------------------------------------------------------
# 3. deferred FK buffering
# ---------------------------------------------------------------------------


def _family_events(clock: _Clock) -> list[dict]:
    return [
        _event(
            "e-member",
            "entity.upsert",
            _member_payload(_uid("member-sync-0001"), "Synthetic One"),
            clock.tick(),
        ),
        _event(
            "e-document",
            "entity.upsert",
            _document_payload(
                _uid("document-sync-0001"),
                _uid("member-sync-0001"),
                title="Synthetic lab report",
            ),
            clock.tick(),
        ),
        _event(
            "e-page",
            "entity.upsert",
            _child_payload(
                "document_pages",
                _uid("page-sync-0001"),
                {"document_sync_uid": _uid("document-sync-0001")},
                page_num=1,
                extracted_text="synthetic hemoglobin panel",
            ),
            clock.tick(),
        ),
        _event(
            "e-condition",
            "entity.upsert",
            _child_payload(
                "conditions",
                _uid("condition-sync-0001"),
                {"member_sync_uid": _uid("member-sync-0001")},
                name="Synthetic condition",
                status="active",
                course="chronic",
                tracked_biomarkers_json="[]",
                verified=1,
            ),
            clock.tick(),
        ),
        _event(
            "e-medication",
            "entity.upsert",
            _child_payload(
                "medications",
                _uid("medication-sync-0001"),
                {
                    "member_sync_uid": _uid("member-sync-0001"),
                    "condition_sync_uid": _uid("condition-sync-0001"),
                },
                name="Syntheticmed",
                active=1,
                verified=1,
            ),
            clock.tick(),
        ),
        _event(
            "e-scenario",
            "entity.upsert",
            _child_payload(
                "scenarios",
                _uid("scenario-sync-0001"),
                {
                    "member_sync_uid": _uid("member-sync-0001"),
                    "condition_sync_uid": _uid("condition-sync-0001"),
                },
                title="Synthetic scenario",
                status="active",
            ),
            clock.tick(),
        ),
        _event(
            "e-scenario-link",
            "link.upsert",
            {
                "table": "scenario_documents",
                "scenario_sync_uid": _uid("scenario-sync-0001"),
                "document_sync_uid": _uid("document-sync-0001"),
            },
            clock.tick(),
        ),
    ]


def test_out_of_order_deferred_fk_buffering_with_fks_on(tmp_path: Path) -> None:
    clock = _Clock()
    events = _family_events(clock)

    out_of_order = _vault(tmp_path, "out-of-order")
    in_order = _vault(tmp_path, "in-order")
    conn_ooo = get_connection(out_of_order)
    conn_in = get_connection(in_order)
    try:
        children = [events[2], events[4], events[6], events[3], events[5]]
        first = apply_sync_events(conn_ooo, children)
        assert conn_ooo.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert first["deferred"] == len(children)
        assert first["applied"] == 0
        buffered = conn_ooo.execute(
            "SELECT COUNT(*) FROM sync_deferred_events"
        ).fetchone()[0]
        assert buffered == len(children)
        assert conn_ooo.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0] == 0

        second = apply_sync_events(conn_ooo, events[:2])
        assert second["deferred"] == 0
        assert conn_ooo.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn_ooo.execute("SELECT COUNT(*) FROM sync_deferred_events").fetchone()[0] == 0

        ordered = apply_sync_events(conn_in, events)
        assert ordered["deferred"] == 0
        assert ordered["applied"] == len(events)

        assert canonical_synced_state(conn_ooo) == canonical_synced_state(conn_in)
        assert conn_ooo.execute("SELECT COUNT(*) FROM medications").fetchone()[0] == 1
        assert conn_ooo.execute("SELECT COUNT(*) FROM scenario_documents").fetchone()[0] == 1
    finally:
        conn_ooo.close()
        conn_in.close()


# ---------------------------------------------------------------------------
# 4. per-field LWW + sticky verified
# ---------------------------------------------------------------------------


def test_per_field_lww_and_sticky_verified(tmp_path: Path) -> None:
    clock = _Clock()
    db_path = _vault(tmp_path, "lww")
    conn = get_connection(db_path)
    try:
        apply_sync_events(
            conn,
            [
                _event(
                    "seed-member",
                    "entity.upsert",
                    _member_payload(_uid("member-sync-0001"), "Synthetic One"),
                    clock.tick(),
                ),
                _event(
                    "seed-document",
                    "entity.upsert",
                    _document_payload(_uid("document-sync-0001"), _uid("member-sync-0001")),
                    clock.tick(),
                ),
                _event(
                    "seed-biomarker",
                    "entity.upsert",
                    _child_payload(
                        "biomarkers",
                        _uid("biomarker-sync-0001"),
                        {
                            "member_sync_uid": _uid("member-sync-0001"),
                            "document_sync_uid": _uid("document-sync-0001"),
                        },
                        canonical_key="hemoglobin",
                        display_name="Hemoglobin",
                        value_num=13.5,
                        unit="g/dL",
                        verified=0,
                    ),
                    clock.tick(),
                ),
                _event(
                    "seed-vital",
                    "entity.upsert",
                    _child_payload(
                        "vitals",
                        _uid("vital-sync-0001"),
                        {"member_sync_uid": _uid("member-sync-0001")},
                        kind="pulse",
                        value_num=70.0,
                        observed_at=NOW,
                        verified=1,
                    ),
                    clock.tick(),
                ),
            ],
        )

        # Two devices patch two different fields of the same row: both survive.
        apply_sync_events(
            conn,
            [
                _event(
                    "patch-unit",
                    "entity.patch",
                    {
                        "table": "biomarkers",
                        "sync_uid": _uid("biomarker-sync-0001"),
                        "fields": {"unit": "g/L"},
                    },
                    clock.tick(),
                    origin=DEVICE_A,
                ),
                _event(
                    "patch-value",
                    "entity.patch",
                    {
                        "table": "biomarkers",
                        "sync_uid": _uid("biomarker-sync-0001"),
                        "fields": {"value_num": 14.2},
                    },
                    clock.tick(),
                    origin=DEVICE_B,
                ),
            ],
        )
        row = conn.execute(
            "SELECT unit, value_num, verified FROM biomarkers WHERE sync_uid = ?",
            (_uid("biomarker-sync-0001"),),
        ).fetchone()
        assert row["unit"] == "g/L"
        assert row["value_num"] == pytest.approx(14.2)

        # A stale patch cannot overwrite the newer field value.
        stale_clock = _Clock(start_ms=1_600_000_000_000)
        apply_sync_events(
            conn,
            [
                _event(
                    "patch-stale",
                    "entity.patch",
                    {
                        "table": "biomarkers",
                        "sync_uid": _uid("biomarker-sync-0001"),
                        "fields": {"value_num": 9.9},
                    },
                    stale_clock.tick(),
                    origin=DEVICE_B,
                )
            ],
        )
        assert conn.execute(
            "SELECT value_num FROM biomarkers WHERE sync_uid = ?",
            (_uid("biomarker-sync-0001"),),
        ).fetchone()[0] == pytest.approx(14.2)

        # verified is sticky: a NEWER patch carrying verified = 0 cannot downgrade.
        apply_sync_events(
            conn,
            [
                _event(
                    "verify-1",
                    "entity.patch",
                    {
                        "table": "biomarkers",
                        "sync_uid": _uid("biomarker-sync-0001"),
                        "fields": {"verified": 1},
                    },
                    clock.tick(),
                ),
                _event(
                    "verify-downgrade",
                    "entity.patch",
                    {
                        "table": "biomarkers",
                        "sync_uid": _uid("biomarker-sync-0001"),
                        "fields": {"verified": 0},
                    },
                    clock.tick(),
                ),
            ],
        )
        assert conn.execute(
            "SELECT verified FROM biomarkers WHERE sync_uid = ?",
            (_uid("biomarker-sync-0001"),),
        ).fetchone()[0] == 1

        # Only an explicit human unverify can clear it.
        apply_sync_events(
            conn,
            [
                _event(
                    "unverify",
                    "entity.unverify",
                    {"table": "biomarkers", "sync_uid": _uid("biomarker-sync-0001")},
                    clock.tick(),
                )
            ],
        )
        assert conn.execute(
            "SELECT verified FROM biomarkers WHERE sync_uid = ?",
            (_uid("biomarker-sync-0001"),),
        ).fetchone()[0] == 0

        # vitals is insert-and-delete only.
        rejected = apply_sync_events(
            conn,
            [
                _event(
                    "patch-vital",
                    "entity.patch",
                    {
                        "table": "vitals",
                        "sync_uid": _uid("vital-sync-0001"),
                        "fields": {"value_num": 80.0},
                    },
                    clock.tick(),
                )
            ],
        )
        assert rejected["rejected"] == 1
        assert conn.execute(
            "SELECT value_num FROM vitals WHERE sync_uid = ?", (_uid("vital-sync-0001"),)
        ).fetchone()[0] == pytest.approx(70.0)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. concurrent extraction reconciliation
# ---------------------------------------------------------------------------


def test_concurrent_extraction_earliest_wins_and_reextract_supersedes(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    db_path = _vault(tmp_path, "extraction")
    conn = get_connection(db_path)
    try:
        apply_sync_events(
            conn,
            [
                _event(
                    "seed-member",
                    "entity.upsert",
                    _member_payload(_uid("member-sync-0001"), "Synthetic One"),
                    clock.tick(),
                ),
                _event(
                    "seed-document",
                    "entity.upsert",
                    _document_payload(_uid("document-sync-0001"), _uid("member-sync-0001")),
                    clock.tick(),
                ),
            ],
        )

        def _biomarker(uid: str, run_id: str, verified: int) -> dict:
            payload = _child_payload(
                "biomarkers",
                uid,
                {
                    "member_sync_uid": _uid("member-sync-0001"),
                    "document_sync_uid": _uid("document-sync-0001"),
                },
                canonical_key="hemoglobin",
                value_num=13.5,
                verified=verified,
            )
            payload["extraction_run_id"] = run_id
            return payload

        run_a = "run-a@device-a"
        run_b = "run-b@device-b"
        run_c = "run-c@device-a"
        apply_sync_events(
            conn,
            [
                _event(
                    "a-1", "entity.upsert", _biomarker(_uid("bio-a-1"), run_a, 0), clock.tick()
                ),
                _event(
                    "b-1", "entity.upsert", _biomarker(_uid("bio-b-1"), run_b, 0), clock.tick()
                ),
                _event(
                    "b-2", "entity.upsert", _biomarker(_uid("bio-b-2"), run_b, 1), clock.tick()
                ),
                _event(
                    "a-2", "entity.upsert", _biomarker(_uid("bio-a-2"), run_a, 1), clock.tick()
                ),
            ],
        )
        assert conn.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0] == 4

        apply_sync_events(
            conn,
            [
                _event(
                    "run-a-done",
                    "extraction.completed",
                    {
                        "document_sync_uid": _uid("document-sync-0001"),
                        "extraction_run_id": run_a,
                        "is_reextract": False,
                    },
                    clock.tick(),
                ),
                _event(
                    "run-b-done",
                    "extraction.completed",
                    {
                        "document_sync_uid": _uid("document-sync-0001"),
                        "extraction_run_id": run_b,
                        "is_reextract": False,
                    },
                    clock.tick(),
                ),
            ],
        )
        surviving = {
            row[0]
            for row in conn.execute("SELECT sync_uid FROM biomarkers")
        }
        # earliest run wins; the loser's unverified row goes, its verified row stays.
        assert surviving == {_uid("bio-a-1"), _uid("bio-a-2"), _uid("bio-b-2")}

        # A late row from the losing run is ignored while unverified…
        apply_sync_events(
            conn,
            [
                _event(
                    "b-3", "entity.upsert", _biomarker(_uid("bio-b-3"), run_b, 0), clock.tick()
                ),
                _event(
                    "b-4", "entity.upsert", _biomarker(_uid("bio-b-4"), run_b, 1), clock.tick()
                ),
            ],
        )
        surviving = {row[0] for row in conn.execute("SELECT sync_uid FROM biomarkers")}
        assert _uid("bio-b-3") not in surviving
        assert _uid("bio-b-4") in surviving

        # …until an explicit re-extraction supersedes every earlier run.
        apply_sync_events(
            conn,
            [
                _event(
                    "c-1", "entity.upsert", _biomarker(_uid("bio-c-1"), run_c, 0), clock.tick()
                ),
                _event(
                    "run-c-done",
                    "extraction.reextract",
                    {
                        "document_sync_uid": _uid("document-sync-0001"),
                        "extraction_run_id": run_c,
                        "is_reextract": True,
                    },
                    clock.tick(),
                ),
            ],
        )
        surviving = {row[0] for row in conn.execute("SELECT sync_uid FROM biomarkers")}
        assert surviving == {_uid("bio-c-1"), _uid("bio-a-2"), _uid("bio-b-2"), _uid("bio-b-4")}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 6. hard delete + log purge
# ---------------------------------------------------------------------------


def test_hard_delete_purges_phi_from_sync_events_and_prevents_resurrection(
    tmp_path: Path,
) -> None:
    canary = "CANARY_DELETE_ME_PATIENT_42"
    data_dir = tmp_path / "hard-delete-vault"
    init_vault(data_dir)
    db_path = data_dir / "kindesk.db"
    init_db(db_path)
    member_files = data_dir / "files" / _uid("member-sync-0001")
    member_files.mkdir(parents=True, exist_ok=True)
    (member_files / "synthetic.bin").write_bytes(b"synthetic")

    clock = _Clock()
    conn = get_connection(db_path)
    try:
        upsert_member = _event(
            "seed-member",
            "entity.upsert",
            _member_payload(_uid("member-sync-0001"), canary),
            clock.tick(),
        )
        apply_sync_events(
            conn,
            [
                upsert_member,
                _event(
                    "seed-document",
                    "entity.upsert",
                    _document_payload(_uid("document-sync-0001"), _uid("member-sync-0001")),
                    clock.tick(),
                ),
                _event(
                    "seed-biomarker",
                    "entity.upsert",
                    _child_payload(
                        "biomarkers",
                        _uid("biomarker-sync-0001"),
                        {
                            "member_sync_uid": _uid("member-sync-0001"),
                            "document_sync_uid": _uid("document-sync-0001"),
                        },
                        canonical_key="hemoglobin",
                        verified=0,
                    ),
                    clock.tick(),
                ),
            ],
        )
        assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 1

        result = apply_sync_events(
            conn,
            [
                _event(
                    "hard-delete-member",
                    "hard_delete",
                    {"table": "members", "sync_uid": _uid("member-sync-0001")},
                    clock.tick(),
                )
            ],
            data_dir=data_dir,
        )
        assert result["applied"] == 1

        for table in SYNCED_ENTITY_TABLES:
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert not member_files.exists()

        for table in ("sync_events", "sync_deferred_events", "sync_field_clocks"):
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            for row in rows:
                assert canary not in json.dumps([tuple(row)]), table

        remaining = conn.execute("SELECT kind, payload FROM sync_events").fetchall()
        assert len(remaining) == 1
        assert remaining[0][0] == "hard_delete"
        assert json.loads(remaining[0][1]) == {
            "table": "members",
            "sync_uid": _uid("member-sync-0001"),
        }

        # An older upsert can never resurrect the deleted PHI.
        replay = apply_sync_events(conn, [upsert_member])
        assert replay["applied"] == 0
        assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 7. deterministic derived state
# ---------------------------------------------------------------------------


def test_derived_state_fts_and_member_rename_mismatch(tmp_path: Path) -> None:
    clock = _Clock()
    db_path = _vault(tmp_path, "derived")
    conn = get_connection(db_path)
    try:
        apply_sync_events(
            conn,
            [
                _event(
                    "seed-member",
                    "entity.upsert",
                    _member_payload(_uid("member-sync-0001"), "Synthetic One"),
                    clock.tick(),
                ),
                _event(
                    "seed-document",
                    "entity.upsert",
                    _document_payload(
                        _uid("document-sync-0001"),
                        _uid("member-sync-0001"),
                        title="Synthetic lab report",
                        extracted_patient_name="Synthetic One",
                    ),
                    clock.tick(),
                ),
                _event(
                    "seed-page",
                    "entity.upsert",
                    _child_payload(
                        "document_pages",
                        _uid("page-sync-0001"),
                        {"document_sync_uid": _uid("document-sync-0001")},
                        page_num=1,
                        extracted_text="synthetic hemoglobin panel",
                    ),
                    clock.tick(),
                ),
            ],
        )
        member_id = conn.execute(
            "SELECT id FROM members WHERE sync_uid = ?", (_uid("member-sync-0001"),)
        ).fetchone()[0]
        hits = search_documents_fts(conn, member_id, "hemoglobin")
        assert hits and hits[0]["title"] == "Synthetic lab report"
        assert conn.execute(
            "SELECT patient_mismatch FROM documents WHERE sync_uid = ?",
            (_uid("document-sync-0001"),),
        ).fetchone()[0] == 0

        apply_sync_events(
            conn,
            [
                _event(
                    "rename-member",
                    "entity.patch",
                    {
                        "table": "members",
                        "sync_uid": _uid("member-sync-0001"),
                        "fields": {"name": "Renamed Person"},
                    },
                    clock.tick(),
                )
            ],
        )
        assert conn.execute(
            "SELECT patient_mismatch FROM documents WHERE sync_uid = ?",
            (_uid("document-sync-0001"),),
        ).fetchone()[0] == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# misc unit coverage
# ---------------------------------------------------------------------------


def test_backfill_and_clock_helpers(tmp_path: Path) -> None:
    db_path = _vault(tmp_path, "helpers")
    conn = get_connection(db_path)
    try:
        conn.execute(
            "INSERT INTO members(id, name, created_at, updated_at)"
            " VALUES ('m', 'Synthetic', ?, ?)",
            (NOW, NOW),
        )
        conn.commit()
        assert backfill_sync_uids(conn) == 1
        assert backfill_sync_uids(conn) == 0
        assert compare_clocks("0000000000000001-000000-a", "e", "0000000000000001-000000-a", "e") == 0
        assert compare_clocks("0000000000000002-000000-a", "e", "0000000000000001-000000-a", "e") == 1
        assert compare_clocks("0000000000000001-000000-a", "a", "0000000000000001-000000-a", "b") == -1
        # An unknown kind is rejected without crashing the batch.
        result = apply_sync_events(
            conn,
            [
                {
                    "event_id": "bad",
                    "hlc": format_hlc(1, 0, DEVICE_A),
                    "kind": "entity.explode",
                    "origin_device": DEVICE_A,
                    "payload": {},
                    "created_at": NOW,
                }
            ],
        )
        assert result["rejected"] == 1
        assert result["applied"] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Phase 2 rev2 — regression probes for every blocker / major review finding
# ---------------------------------------------------------------------------


def _seed_family(conn: sqlite3.Connection, clock: "_Clock", member_uid: str, doc_uid: str) -> None:
    apply_sync_events(
        conn,
        [
            _event(
                f"seed-{member_uid}",
                "entity.upsert",
                _member_payload(member_uid, "Synthetic One"),
                clock.tick(),
            ),
            _event(
                f"seed-{doc_uid}",
                "entity.upsert",
                _document_payload(doc_uid, member_uid),
                clock.tick(),
            ),
        ],
    )


def _vault_with_files(tmp_path: Path, name: str) -> tuple[Path, Path]:
    data_dir = tmp_path / name
    init_vault(data_dir)
    db_path = data_dir / "kindesk.db"
    init_db(db_path)
    return data_dir, db_path


# B1 -----------------------------------------------------------------------


def test_rejects_path_traversal_image_relpath_and_page_route_containment(
    tmp_path: Path,
) -> None:
    conn = get_connection(_vault(tmp_path, "b1"))
    try:
        clock = _Clock()
        member_uid = _uid("b1-member")
        doc_uid = _uid("b1-document")
        _seed_family(conn, clock, member_uid, doc_uid)

        evil = _child_payload(
            "document_pages",
            _uid("b1-page-evil"),
            {"document_sync_uid": doc_uid},
            page_num=1,
            image_relpath="../../../../etc/passwd",
        )
        good = _child_payload(
            "document_pages",
            _uid("b1-page-good"),
            {"document_sync_uid": doc_uid},
            page_num=2,
            image_relpath=f"files/{member_uid}/ok.png",
        )
        result = apply_sync_events(
            conn,
            [
                _event("b1-evil", "entity.upsert", evil, clock.tick()),
                _event("b1-good", "entity.upsert", good, clock.tick()),
            ],
        )
        assert result["rejected"] == 1, result
        stored = conn.execute("SELECT sync_uid FROM document_pages").fetchall()
        assert [row[0] for row in stored] == [_uid("b1-page-good")]
    finally:
        conn.close()

    data_dir = tmp_path / "b1-vault"
    init_vault(data_dir)
    member_dir = data_dir / "files" / "m1"
    member_dir.mkdir(parents=True, exist_ok=True)
    (member_dir / "ok.png").write_bytes(b"synthetic")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"synthetic-secret")
    (member_dir / "link.png").symlink_to(outside)

    assert resolve_vault_member_relpath(data_dir, "m1", "files/m1/ok.png").is_file()
    for bad in (
        "files/m1/../../outside.png",
        "files/m1/../m1/ok.png",
        "/etc/passwd",
        "files/m1\\ok.png",
        "files/m1/ok.png\x00",
        None,
    ):
        with pytest.raises(ValueError):
            resolve_vault_member_relpath(data_dir, "m1", bad)
    # A symlink that points outside the member directory is refused too.
    with pytest.raises(ValueError):
        resolve_vault_member_relpath(data_dir, "m1", "files/m1/link.png")


# B2 -----------------------------------------------------------------------


def test_malformed_events_rejected_without_rolling_back_valid_events_in_batch(
    tmp_path: Path,
) -> None:
    conn = get_connection(_vault(tmp_path, "b2"))
    try:
        clock = _Clock()
        member_uid = _uid("b2-member")
        doc_uid = _uid("b2-document")

        malformed = {
            "event_id": "b2-malformed",
            "hlc": clock.tick(),
            "kind": "entity.upsert",
            "origin_device": DEVICE_A,
            "payload": {"table": "members"},  # no sync_uid
            "created_at": NOW,
        }
        exploding = _event(
            "b2-exploding",
            "entity.upsert",
            {
                "table": "documents",
                "sync_uid": _uid("b2-doc-exploding"),
                "fields": {"title": {"not": "a scalar"}},
                "refs": {"member_sync_uid": member_uid},
            },
            clock.tick(),
        )
        result = apply_sync_events(
            conn,
            [
                _event(
                    "b2-member",
                    "entity.upsert",
                    _member_payload(member_uid, "Synthetic One"),
                    clock.tick(),
                ),
                malformed,
                exploding,
                _event(
                    "b2-document",
                    "entity.upsert",
                    _document_payload(doc_uid, member_uid),
                    clock.tick(),
                ),
            ],
        )
        assert result["applied"] == 2, result
        assert result["rejected"] == 2, result
        assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
        # A rejected event never enters the log.
        logged = {
            row[0] for row in conn.execute("SELECT event_id FROM sync_events")
        }
        assert logged == {"b2-member", "b2-document"}
    finally:
        conn.close()


# B3 -----------------------------------------------------------------------


def test_hard_delete_purge_exact_uid_match_never_substring(tmp_path: Path) -> None:
    data_dir, db_path = _vault_with_files(tmp_path, "b3")
    conn = get_connection(db_path)
    try:
        clock = _Clock()
        a_uid = _uid("b3-member-a")
        b_uid = _uid("b3-member-b")
        doc_b_uid = _uid("b3-document-b")
        apply_sync_events(
            conn,
            [
                _event(
                    "b3-a",
                    "entity.upsert",
                    _member_payload(a_uid, "Synthetic A"),
                    clock.tick(),
                ),
                _event(
                    "b3-b",
                    "entity.upsert",
                    _member_payload(b_uid, "Synthetic B"),
                    clock.tick(),
                ),
                _event(
                    "b3-doc-b",
                    "entity.upsert",
                    # The note embeds A's uid inside a longer string: a substring
                    # purge would wrongly delete this unrelated event.
                    _document_payload(doc_b_uid, b_uid, notes=f"see {a_uid} above"),
                    clock.tick(),
                ),
            ],
        )

        apply_sync_events(
            conn,
            [
                _event(
                    "b3-hard-delete",
                    "hard_delete",
                    {"table": "members", "sync_uid": a_uid},
                    clock.tick(),
                )
            ],
            data_dir=data_dir,
        )

        assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
        rows = conn.execute("SELECT kind, payload FROM sync_events").fetchall()
        assert any(b_uid in payload for _kind, payload in rows)
        assert not any(
            kind != "hard_delete" and json.loads(payload).get("sync_uid") == a_uid
            for kind, payload in rows
        )
    finally:
        conn.close()


# B4 -----------------------------------------------------------------------


def test_replaying_old_events_after_hard_delete_never_resurrects_phi_in_log(
    tmp_path: Path,
) -> None:
    canary = "CANARY_B4_PATIENT"
    data_dir, db_path = _vault_with_files(tmp_path, "b4")
    conn = get_connection(db_path)
    try:
        clock = _Clock()
        member_uid = _uid("b4-member")
        doc_uid = _uid("b4-document")
        upsert_member = _event(
            "b4-member",
            "entity.upsert",
            _member_payload(member_uid, canary),
            clock.tick(),
        )
        upsert_doc = _event(
            "b4-document",
            "entity.upsert",
            _document_payload(doc_uid, member_uid),
            clock.tick(),
        )
        apply_sync_events(conn, [upsert_member, upsert_doc])
        apply_sync_events(
            conn,
            [
                _event(
                    "b4-hard-delete",
                    "hard_delete",
                    {"table": "members", "sync_uid": member_uid},
                    clock.tick(),
                )
            ],
            data_dir=data_dir,
        )

        replay = apply_sync_events(conn, [upsert_member, upsert_doc])
        assert replay["applied"] == 0
        assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
        for table in ("sync_events", "sync_deferred_events", "sync_field_clocks"):
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                assert canary not in json.dumps([tuple(row)]), table

        # A demo row is rejected outright and never logged.
        demo = _event(
            "b4-demo",
            "entity.upsert",
            _member_payload(_uid("b4-demo-member"), "Synthetic Demo", is_demo=1),
            clock.tick(),
        )
        result = apply_sync_events(conn, [demo])
        assert result["rejected"] == 1
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM sync_events WHERE event_id = 'b4-demo'"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()


# B5 -----------------------------------------------------------------------


def test_rejects_wildcard_file_uuid_and_ignores_remote_local_id(
    tmp_path: Path,
) -> None:
    conn = get_connection(_vault(tmp_path, "b5"))
    try:
        clock = _Clock()
        member_uid = _uid("b5-member")
        _seed_family(conn, clock, member_uid, _uid("b5-seed-document"))

        wildcard = apply_sync_events(
            conn,
            [
                _event(
                    "b5-wildcard",
                    "entity.upsert",
                    _document_payload(
                        _uid("b5-wildcard-doc"), member_uid, file_uuid="*"
                    ),
                    clock.tick(),
                )
            ],
        )
        assert wildcard["rejected"] == 1
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1

        doc_uid = _uid("b5-local-id-doc")
        payload = _document_payload(doc_uid, member_uid, file_uuid="abcdef0123456789abcdef")
        payload["local_id"] = ".."
        applied = apply_sync_events(
            conn, [_event("b5-local-id", "entity.upsert", payload, clock.tick())]
        )
        assert applied["applied"] == 1
        row = conn.execute(
            "SELECT id FROM documents WHERE sync_uid = ?", (doc_uid,)
        ).fetchone()
        assert row[0] == doc_uid, "the wire local_id must never become a local PK"
    finally:
        conn.close()


# B6 -----------------------------------------------------------------------


def test_local_reextraction_converges_across_two_peers_preserving_verified(
    tmp_path: Path,
) -> None:
    conn_a = get_connection(_vault(tmp_path, "b6-a"))
    conn_b = get_connection(_vault(tmp_path, "b6-b"))
    try:
        clock = _Clock()
        member_uid = _uid("b6-member")
        doc_uid = _uid("b6-document")
        _seed_family(conn_a, clock, member_uid, doc_uid)

        def _insert_biomarker(value: float, verified: int) -> tuple[int, str]:
            cur = conn_a.execute(
                "INSERT INTO biomarkers (document_id, member_id, canonical_key,"
                " value_num, verified, created_at, updated_at)"
                " VALUES (?, ?, 'hemoglobin', ?, ?, ?, ?)",
                (doc_uid, member_uid, value, verified, NOW, NOW),
            )
            row_id = cur.lastrowid
            uid = conn_a.execute(
                "SELECT sync_uid FROM biomarkers WHERE id = ?", (row_id,)
            ).fetchone()[0]
            return row_id, str(uid)

        draft_id, _draft_uid = _insert_biomarker(13.5, 0)
        kept_id, _kept_uid = _insert_biomarker(9.9, 1)
        conn_a.commit()
        for row_id in (draft_id, kept_id):
            emit_local_upsert(conn_a, "biomarkers", row_id, extraction_run_id="run-1")
        emit_local_extraction_completed(conn_a, doc_uid, "run-1")
        conn_a.commit()
        # The uids only exist once the capture has backfilled them.
        draft_uid = str(
            conn_a.execute(
                "SELECT sync_uid FROM biomarkers WHERE id = ?", (draft_id,)
            ).fetchone()[0]
        )
        kept_uid = str(
            conn_a.execute(
                "SELECT sync_uid FROM biomarkers WHERE id = ?", (kept_id,)
            ).fetchone()[0]
        )

        assert apply_sync_events(conn_b, _read_events(conn_a))["rejected"] == 0
        assert conn_b.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0] == 2

        # Device A re-extracts: the unverified draft goes, a new draft arrives.
        conn_a.execute("DELETE FROM biomarkers WHERE id = ?", (draft_id,))
        emit_local_delete(conn_a, "biomarkers", draft_uid)
        new_id, _new_uid = _insert_biomarker(14.0, 0)
        conn_a.commit()
        emit_local_upsert(conn_a, "biomarkers", new_id, extraction_run_id="run-2")
        emit_local_extraction_completed(conn_a, doc_uid, "run-2", is_reextract=True)
        conn_a.commit()
        new_uid = str(
            conn_a.execute(
                "SELECT sync_uid FROM biomarkers WHERE id = ?", (new_id,)
            ).fetchone()[0]
        )

        result = apply_sync_events(conn_b, _read_events(conn_a))
        assert result["rejected"] == 0, result

        for conn in (conn_a, conn_b):
            rows = conn.execute(
                "SELECT sync_uid, value_num, verified FROM biomarkers"
                " ORDER BY sync_uid"
            ).fetchall()
            assert [row[0] for row in rows] == sorted([kept_uid, new_uid])
            kept = [row for row in rows if row[0] == kept_uid][0]
            assert kept[1] == pytest.approx(9.9)
            assert kept[2] == 1
        assert canonical_synced_state(conn_a) == canonical_synced_state(conn_b)
    finally:
        conn_a.close()
        conn_b.close()


# B7 -----------------------------------------------------------------------


def test_hlc_merges_on_receive_and_rejects_far_future_clock(tmp_path: Path) -> None:
    conn = get_connection(_vault(tmp_path, "b7"))
    try:
        member_uid = _uid("b7-member")
        now_ms = int(time.time() * 1000)
        far_future = format_hlc(now_ms + 3_600_000, 0, DEVICE_B)
        rejected = apply_sync_events(
            conn,
            [
                _event(
                    "b7-future",
                    "entity.upsert",
                    _member_payload(member_uid, "Synthetic Future"),
                    far_future,
                )
            ],
        )
        assert rejected["rejected"] == 1
        assert conn.execute("SELECT COUNT(*) FROM sync_events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 0

        remote = format_hlc(now_ms + 1_000, 5, DEVICE_B)
        applied = apply_sync_events(
            conn,
            [
                _event(
                    "b7-remote",
                    "entity.upsert",
                    _member_payload(member_uid, "Synthetic Remote"),
                    remote,
                )
            ],
        )
        assert applied["applied"] == 1
        local = hlc_tick(conn)
        assert compare_clocks(local, "local", remote, "remote") > 0
    finally:
        conn.close()


# M8 -----------------------------------------------------------------------


def test_rejects_cross_member_fk_and_link_injection(tmp_path: Path) -> None:
    conn = get_connection(_vault(tmp_path, "m8"))
    try:
        clock = _Clock()
        a_uid = _uid("m8-member-a")
        b_uid = _uid("m8-member-b")
        doc_a_uid = _uid("m8-doc-a")
        doc_b_uid = _uid("m8-doc-b")
        scenario_uid = _uid("m8-scenario")
        apply_sync_events(
            conn,
            [
                _event(
                    "m8-a",
                    "entity.upsert",
                    _member_payload(a_uid, "Synthetic A"),
                    clock.tick(),
                ),
                _event(
                    "m8-b",
                    "entity.upsert",
                    _member_payload(b_uid, "Synthetic B"),
                    clock.tick(),
                ),
                _event(
                    "m8-doc-a",
                    "entity.upsert",
                    _document_payload(doc_a_uid, a_uid),
                    clock.tick(),
                ),
                _event(
                    "m8-doc-b",
                    "entity.upsert",
                    _document_payload(doc_b_uid, b_uid),
                    clock.tick(),
                ),
                _event(
                    "m8-scenario",
                    "entity.upsert",
                    _child_payload(
                        "scenarios",
                        scenario_uid,
                        {"member_sync_uid": a_uid},
                        title="Synthetic episode",
                    ),
                    clock.tick(),
                ),
            ],
        )

        injected = apply_sync_events(
            conn,
            [
                _event(
                    "m8-biomarker",
                    "entity.upsert",
                    _child_payload(
                        "biomarkers",
                        _uid("m8-biomarker"),
                        {
                            "member_sync_uid": a_uid,
                            "document_sync_uid": doc_b_uid,
                        },
                        canonical_key="hemoglobin",
                        verified=0,
                    ),
                    clock.tick(),
                )
            ],
        )
        assert injected["rejected"] == 1
        assert conn.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0] == 0

        link = apply_sync_events(
            conn,
            [
                _event(
                    "m8-link",
                    "link.upsert",
                    {
                        "table": "scenario_documents",
                        "scenario_sync_uid": scenario_uid,
                        "document_sync_uid": doc_b_uid,
                    },
                    clock.tick(),
                )
            ],
        )
        assert link["rejected"] == 1
        assert conn.execute("SELECT COUNT(*) FROM scenario_documents").fetchone()[0] == 0
    finally:
        conn.close()


# M9 -----------------------------------------------------------------------


def test_unverified_ai_update_cannot_overwrite_verified_clinical_values(
    tmp_path: Path,
) -> None:
    conn = get_connection(_vault(tmp_path, "m9"))
    try:
        clock = _Clock()
        member_uid = _uid("m9-member")
        doc_uid = _uid("m9-document")
        bio_uid = _uid("m9-biomarker")
        _seed_family(conn, clock, member_uid, doc_uid)
        apply_sync_events(
            conn,
            [
                _event(
                    "m9-seed",
                    "entity.upsert",
                    _child_payload(
                        "biomarkers",
                        bio_uid,
                        {
                            "member_sync_uid": member_uid,
                            "document_sync_uid": doc_uid,
                        },
                        canonical_key="hemoglobin",
                        value_num=13.5,
                        verified=1,
                    ),
                    clock.tick(),
                )
            ],
        )

        ai_payload = _child_payload(
            "biomarkers",
            bio_uid,
            {"member_sync_uid": member_uid, "document_sync_uid": doc_uid},
            canonical_key="hemoglobin",
            value_num=99.9,
            verified=0,
        )
        ai_payload["extraction_run_id"] = "run-ai"
        result = apply_sync_events(
            conn, [_event("m9-ai", "entity.upsert", ai_payload, clock.tick())]
        )
        assert result["skipped"] == 1
        row = conn.execute(
            "SELECT value_num, verified FROM biomarkers WHERE sync_uid = ?", (bio_uid,)
        ).fetchone()
        assert row[0] == pytest.approx(13.5)
        assert row[1] == 1

        patch = apply_sync_events(
            conn,
            [
                _event(
                    "m9-patch",
                    "entity.patch",
                    {
                        "table": "biomarkers",
                        "sync_uid": bio_uid,
                        "fields": {"value_num": 42.0, "verified": 0},
                    },
                    clock.tick(),
                )
            ],
        )
        assert patch["skipped"] == 1
        row = conn.execute(
            "SELECT value_num, verified FROM biomarkers WHERE sync_uid = ?", (bio_uid,)
        ).fetchone()
        assert row[0] == pytest.approx(13.5)
        assert row[1] == 1

        # Only an explicit human unverify opens the row up again.
        apply_sync_events(
            conn,
            [
                _event(
                    "m9-unverify",
                    "entity.unverify",
                    {"table": "biomarkers", "sync_uid": bio_uid},
                    clock.tick(),
                ),
                _event(
                    "m9-patch-after",
                    "entity.patch",
                    {
                        "table": "biomarkers",
                        "sync_uid": bio_uid,
                        "fields": {"value_num": 42.0},
                    },
                    clock.tick(),
                ),
            ],
        )
        row = conn.execute(
            "SELECT value_num, verified FROM biomarkers WHERE sync_uid = ?", (bio_uid,)
        ).fetchone()
        assert row[0] == pytest.approx(42.0)
        assert row[1] == 0
    finally:
        conn.close()


# M10 ----------------------------------------------------------------------


def test_soft_delete_and_patch_converge_across_all_arrival_orders(
    tmp_path: Path,
) -> None:
    member_uid = _uid("m10-member")
    t1 = format_hlc(1_700_000_000_001, 0, DEVICE_A)
    t2 = format_hlc(1_700_000_000_002, 0, DEVICE_A)
    t3 = format_hlc(1_700_000_000_003, 0, DEVICE_A)

    upsert = _event(
        "m10-upsert",
        "entity.upsert",
        _member_payload(member_uid, "Original"),
        t1,
    )
    delete = _event(
        "m10-delete", "entity.delete", {"table": "members", "sync_uid": member_uid}, t2
    )
    patch = _event(
        "m10-patch",
        "entity.patch",
        {"table": "members", "sync_uid": member_uid, "fields": {"name": "Patched"}},
        t3,
    )

    # Set A: upsert(T1) < delete(T2) < patch(T3) — the delete wins everywhere.
    # Set B: delete(T1) < upsert(T2) < patch(T3) — the newer incarnation wins.
    for label, events, expect_member in (
        ("delete-wins", [upsert, delete, patch], False),
        (
            "incarnation-wins",
            [
                _event(
                    "m10-delete",
                    "entity.delete",
                    {"table": "members", "sync_uid": member_uid},
                    t1,
                ),
                _event(
                    "m10-upsert",
                    "entity.upsert",
                    _member_payload(member_uid, "Original"),
                    t2,
                ),
                patch,
            ],
            True,
        ),
    ):
        states = []
        for perm in itertools.permutations(events):
            name = "m10-" + label + "-" + "".join(e["event_id"][-1] for e in perm)
            conn = get_connection(_vault(tmp_path, name))
            try:
                apply_sync_events(conn, list(perm))
                states.append(canonical_synced_state(conn)["tables"]["members"])
                rows = conn.execute("SELECT name FROM members").fetchall()
                assert bool(rows) is expect_member, perm
                if expect_member:
                    assert rows[0][0] == "Patched", perm
                # Nothing may stay stuck in the deferred queue.
                assert (
                    conn.execute(
                        "SELECT COUNT(*) FROM sync_deferred_events"
                    ).fetchone()[0]
                    == 0
                ), perm
            finally:
                conn.close()
        assert all(state == states[0] for state in states), label


# M11 ----------------------------------------------------------------------


def test_cascaded_children_of_deleted_parent_not_stuck_deferred(
    tmp_path: Path,
) -> None:
    conn = get_connection(_vault(tmp_path, "m11"))
    try:
        clock = _Clock()
        member_uid = _uid("m11-member")
        doc_uid = _uid("m11-document")
        page_uid = _uid("m11-page")
        _seed_family(conn, clock, member_uid, doc_uid)

        # A page whose parent document is deleted before it ever arrives.
        buffered = apply_sync_events(
            conn,
            [
                _event(
                    "m11-page",
                    "entity.upsert",
                    _child_payload(
                        "document_pages",
                        page_uid,
                        {"document_sync_uid": _uid("m11-ghost-document")},
                        page_num=1,
                    ),
                    clock.tick(),
                )
            ],
        )
        assert buffered["deferred"] == 1
        apply_sync_events(
            conn,
            [
                _event(
                    "m11-doc-delete",
                    "entity.delete",
                    {"table": "documents", "sync_uid": _uid("m11-ghost-document")},
                    clock.tick(),
                )
            ],
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM sync_deferred_events").fetchone()[0] == 0
        )

        # A page that DID land is tombstoned with its parent.
        apply_sync_events(
            conn,
            [
                _event(
                    "m11-real-page",
                    "entity.upsert",
                    _child_payload(
                        "document_pages",
                        page_uid,
                        {"document_sync_uid": doc_uid},
                        page_num=1,
                    ),
                    clock.tick(),
                )
            ],
        )
        assert conn.execute("SELECT COUNT(*) FROM document_pages").fetchone()[0] == 1
        apply_sync_events(
            conn,
            [
                _event(
                    "m11-real-delete",
                    "entity.delete",
                    {"table": "documents", "sync_uid": doc_uid},
                    clock.tick(),
                )
            ],
        )
        assert conn.execute("SELECT COUNT(*) FROM document_pages").fetchone()[0] == 0
        tombstoned = conn.execute(
            "SELECT hard_deleted FROM sync_tombstones"
            " WHERE entity_table = 'document_pages' AND entity_sync_uid = ?",
            (page_uid,),
        ).fetchone()
        assert tombstoned is not None and tombstoned[0] == 0
    finally:
        conn.close()


def test_deferred_queue_is_capped(tmp_path: Path, monkeypatch) -> None:
    import backend.sync_fold as sync_fold

    monkeypatch.setattr(sync_fold, "MAX_DEFERRED_EVENTS", 0)
    conn = get_connection(_vault(tmp_path, "m11-cap"))
    try:
        clock = _Clock()
        result = apply_sync_events(
            conn,
            [
                _event(
                    "m11-cap-page",
                    "entity.upsert",
                    _child_payload(
                        "document_pages",
                        _uid("m11-cap-page"),
                        {"document_sync_uid": _uid("m11-cap-doc")},
                        page_num=1,
                    ),
                    clock.tick(),
                )
            ],
        )
        assert result["rejected"] == 1
        assert (
            conn.execute("SELECT COUNT(*) FROM sync_deferred_events").fetchone()[0] == 0
        )
    finally:
        conn.close()


# M12 ----------------------------------------------------------------------


def test_member_and_document_hard_delete_cascade_parity(tmp_path: Path) -> None:
    data_dir, db_path = _vault_with_files(tmp_path, "m12")
    conn = get_connection(db_path)
    try:
        clock = _Clock()
        member_uid = _uid("m12-member")
        doc_uid = _uid("m12-document")
        page_uid = _uid("m12-page")
        bio_uid = _uid("m12-biomarker")
        med_uid = _uid("m12-medication")
        apply_sync_events(
            conn,
            [
                _event(
                    "m12-member",
                    "entity.upsert",
                    _member_payload(member_uid, "Synthetic One"),
                    clock.tick(),
                ),
                _event(
                    "m12-document",
                    "entity.upsert",
                    _document_payload(doc_uid, member_uid),
                    clock.tick(),
                ),
                _event(
                    "m12-page",
                    "entity.upsert",
                    _child_payload(
                        "document_pages",
                        page_uid,
                        {"document_sync_uid": doc_uid},
                        page_num=1,
                    ),
                    clock.tick(),
                ),
                _event(
                    "m12-biomarker",
                    "entity.upsert",
                    _child_payload(
                        "biomarkers",
                        bio_uid,
                        {
                            "member_sync_uid": member_uid,
                            "document_sync_uid": doc_uid,
                        },
                        canonical_key="hemoglobin",
                        verified=0,
                    ),
                    clock.tick(),
                ),
                _event(
                    "m12-medication",
                    "entity.upsert",
                    _child_payload(
                        "medications",
                        med_uid,
                        {
                            "member_sync_uid": member_uid,
                            "document_sync_uid": doc_uid,
                        },
                        name="Syntheticmed",
                        verified=0,
                    ),
                    clock.tick(),
                ),
            ],
        )

        apply_sync_events(
            conn,
            [
                _event(
                    "m12-doc-hard-delete",
                    "hard_delete",
                    {"table": "documents", "sync_uid": doc_uid},
                    clock.tick(),
                )
            ],
            data_dir=data_dir,
        )
        # ON DELETE CASCADE children go…
        assert conn.execute("SELECT COUNT(*) FROM document_pages").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0] == 0
        # …while the ON DELETE SET NULL table survives with a null document.
        med = conn.execute(
            "SELECT document_id FROM medications WHERE sync_uid = ?", (med_uid,)
        ).fetchone()
        assert med is not None and med[0] is None
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM sync_events"
                " WHERE kind != 'hard_delete' AND payload LIKE ?",
                (f"%{doc_uid}%",),
            ).fetchone()[0]
            == 0
        )

        apply_sync_events(
            conn,
            [
                _event(
                    "m12-member-hard-delete",
                    "hard_delete",
                    {"table": "members", "sync_uid": member_uid},
                    clock.tick(),
                )
            ],
            data_dir=data_dir,
        )
        for table in SYNCED_ENTITY_TABLES:
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    finally:
        conn.close()


# B4 completion — transitive hard delete -------------------------------


def test_member_hard_delete_blocks_and_purges_document_pages_in_both_orders(
    tmp_path: Path,
) -> None:
    canary = "CANARY_PAGE_TEXT_B4"
    member_uid = _uid("b4c-member")
    doc_uid = _uid("b4c-document")
    page_uid = _uid("b4c-page")

    def _page_payload(with_member_ref: bool) -> dict:
        refs = {"document_sync_uid": doc_uid}
        if with_member_ref:
            refs["member_sync_uid"] = member_uid
        return _child_payload(
            "document_pages",
            page_uid,
            refs,
            page_num=1,
            extracted_text=canary,
        )

    def _assert_no_canary(conn: sqlite3.Connection) -> None:
        for table in ("sync_events", "sync_deferred_events"):
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                assert canary not in json.dumps([tuple(row)]), table
        assert conn.execute("SELECT COUNT(*) FROM document_pages").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0

    # Order 1: the member hard delete lands first on a peer that never held the
    # document, then the document and its page arrive.
    clock = _Clock()
    conn = get_connection(_vault(tmp_path, "b4c-order1"))
    try:
        apply_sync_events(
            conn,
            [
                _event(
                    "o1-member-hard-delete",
                    "hard_delete",
                    {"table": "members", "sync_uid": member_uid},
                    clock.tick(),
                )
            ],
        )
        result = apply_sync_events(
            conn,
            [
                _event(
                    "o1-document",
                    "entity.upsert",
                    _document_payload(doc_uid, member_uid),
                    clock.tick(),
                ),
                _event("o1-page", "entity.upsert", _page_payload(False), clock.tick()),
            ],
        )
        assert result["applied"] == 0
        _assert_no_canary(conn)
    finally:
        conn.close()

    # Order 2: the page arrives first and buffers, then the member hard delete,
    # then the document the page was waiting for.
    conn = get_connection(_vault(tmp_path, "b4c-order2"))
    try:
        apply_sync_events(
            conn, [_event("o2-page", "entity.upsert", _page_payload(False), clock.tick())]
        )
        assert conn.execute("SELECT COUNT(*) FROM sync_deferred_events").fetchone()[0] == 1
        apply_sync_events(
            conn,
            [
                _event(
                    "o2-member-hard-delete",
                    "hard_delete",
                    {"table": "members", "sync_uid": member_uid},
                    clock.tick(),
                )
            ],
        )
        apply_sync_events(
            conn,
            [
                _event(
                    "o2-document",
                    "entity.upsert",
                    _document_payload(doc_uid, member_uid),
                    clock.tick(),
                )
            ],
        )
        _assert_no_canary(conn)
    finally:
        conn.close()

    # Order 3: a page that names its member explicitly is blocked directly.
    conn = get_connection(_vault(tmp_path, "b4c-order3"))
    try:
        apply_sync_events(
            conn,
            [
                _event(
                    "o3-member-hard-delete",
                    "hard_delete",
                    {"table": "members", "sync_uid": member_uid},
                    clock.tick(),
                )
            ],
        )
        result = apply_sync_events(
            conn,
            [_event("o3-page", "entity.upsert", _page_payload(True), clock.tick())],
        )
        assert result["applied"] == 0
        _assert_no_canary(conn)
    finally:
        conn.close()


# Major 2 — remote hard delete disk wipe parity -------------------------


def test_remote_hard_delete_checkpoints_wal_and_wipes_canary(tmp_path: Path) -> None:
    canary = "CANARY_WAL_WIPE_42"
    member_uid = _uid("wal-member")
    data_dir, db_path = _vault_with_files(tmp_path, "wal-wipe")
    conn = get_connection(db_path)
    reader = get_connection(db_path)
    try:
        clock = _Clock()
        apply_sync_events(
            conn,
            [
                _event(
                    "wal-member",
                    "entity.upsert",
                    _member_payload(member_uid, canary),
                    clock.tick(),
                )
            ],
        )
        # A second reader keeps the database open while the delete lands.
        assert reader.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 1

        result = apply_sync_events(
            conn,
            [
                _event(
                    "wal-hard-delete",
                    "hard_delete",
                    {"table": "members", "sync_uid": member_uid},
                    clock.tick(),
                )
            ],
            data_dir=data_dir,
        )
        assert result["applied"] == 1
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
        wal_path = Path(f"{db_path}-wal")
        assert not wal_path.exists() or wal_path.stat().st_size == 0
        assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 0
        for table in ("sync_events", "sync_deferred_events", "sync_field_clocks"):
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                assert canary not in json.dumps([tuple(row)]), table
    finally:
        reader.close()
        conn.close()


# Major 3 — HLC counter overflow ----------------------------------------


def test_hlc_rejects_overflow_counter_and_carries_without_regression(
    tmp_path: Path,
) -> None:
    conn = get_connection(_vault(tmp_path, "hlc-overflow"))
    try:
        now_ms = int(time.time() * 1000)
        overflow = format_hlc(now_ms, 999_999, DEVICE_B)
        result = apply_sync_events(
            conn,
            [
                _event(
                    "hlc-overflow",
                    "entity.upsert",
                    _member_payload(_uid("hlc-member"), "Synthetic Overflow"),
                    overflow,
                )
            ],
        )
        assert result["rejected"] == 1
        assert conn.execute("SELECT COUNT(*) FROM sync_events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM members").fetchone()[0] == 0

        # Seed the local clock at the six-digit ceiling and tick past it.
        hlc_tick(conn)
        seeded_wall = now_ms + 60_000
        seeded = format_hlc(seeded_wall, 999_999, DEVICE_A)
        conn.execute(
            "INSERT INTO sync_meta(key, value) VALUES ('last_hlc', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (seeded,),
        )
        conn.commit()

        carried = hlc_tick(conn)
        wall, counter, _device = parse_hlc(carried)
        assert (wall, counter) == (seeded_wall + 1, 0)
        assert "-000000-" in carried
        assert compare_clocks(carried, "carried", seeded, "seeded") > 0
    finally:
        conn.close()


# Minor 1 — blob.ref validation -----------------------------------------


def test_blob_ref_rejects_unsafe_relpath_and_bad_blob_id(tmp_path: Path) -> None:
    conn = get_connection(_vault(tmp_path, "blob-ref"))
    good_id = "a" * 64
    try:
        clock = _Clock()
        bad_payloads = [
            {"blob_id": "not-a-blob", "relpath": "files/m/doc_p1.png"},
            {"blob_id": good_id, "relpath": "/etc/passwd"},
            {"blob_id": good_id, "relpath": "../../x"},
            {"blob_id": good_id, "relpath": None, "storage_cid": "not-a-cid"},
            {"blob_id": good_id, "relpath": "files/m/doc_p1.png", "size": -1},
            {"blob_id": good_id, "relpath": "files/m/doc_p1.png", "chunk_count": -2},
        ]
        for index, payload in enumerate(bad_payloads):
            result = apply_sync_events(
                conn, [_event(f"blob-bad-{index}", "blob.ref", payload, clock.tick())]
            )
            assert result["rejected"] == 1, payload
        assert conn.execute("SELECT COUNT(*) FROM blob_refs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sync_events").fetchone()[0] == 0

        good_cid = f"kdc1_{'b' * 64}"
        result = apply_sync_events(
            conn,
            [
                _event(
                    "blob-good",
                    "blob.ref",
                    {
                        "blob_id": good_id,
                        "storage_cid": good_cid,
                        "relpath": "files/member/doc_p1.png",
                        "size": 12,
                        "chunk_count": 2,
                    },
                    clock.tick(),
                )
            ],
        )
        assert result["applied"] == 1
        row = conn.execute(
            "SELECT storage_cid, relpath, size, chunk_count FROM blob_refs"
            " WHERE blob_id = ?",
            (good_id,),
        ).fetchone()
        assert tuple(row) == (good_cid, "files/member/doc_p1.png", 12, 2)
    finally:
        conn.close()


# Rev4 — nullable-but-cascading biomarker ref ---------------------------


def test_document_hard_delete_blocks_and_purges_biomarkers_across_all_peer_orders(
    tmp_path: Path,
) -> None:
    """``biomarkers.document_id`` is nullable AND ``ON DELETE CASCADE``.

    A nullable ref is not a ``SET NULL`` ref: a biomarker whose document was
    hard deleted must never survive with ``document_id = NULL`` on a peer that
    never held the document, and its PHI must leave both event stores.
    """
    canary = "CANARY_BIOMARKER_RAW_NAME_R4"
    member_uid = _uid("r4-member")
    doc_uid = _uid("r4-document")
    bio_uid = _uid("r4-biomarker")
    manual_uid = _uid("r4-manual-biomarker")

    def _bio_payload(uid: str, document_uid: str | None) -> dict:
        refs: dict[str, object] = {"member_sync_uid": member_uid}
        if document_uid is not None:
            refs["document_sync_uid"] = document_uid
        return _child_payload(
            "biomarkers",
            uid,
            refs,
            canonical_key="hemoglobin",
            raw_name=canary,
            verified=0,
        )

    def _assert_clean(conn: sqlite3.Connection) -> None:
        assert conn.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0] == 0
        for table in ("sync_events", "sync_deferred_events"):
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                assert canary not in json.dumps([tuple(row)]), table

    # Peer A: everything landed, then the document is hard deleted.
    conn = get_connection(_vault(tmp_path, "r4-peer-a"))
    try:
        clock = _Clock()
        _seed_family(conn, clock, member_uid, doc_uid)
        apply_sync_events(
            conn,
            [
                _event(
                    "r4a-biomarker",
                    "entity.upsert",
                    _bio_payload(bio_uid, doc_uid),
                    clock.tick(),
                )
            ],
        )
        assert conn.execute("SELECT COUNT(*) FROM biomarkers").fetchone()[0] == 1
        apply_sync_events(
            conn,
            [
                _event(
                    "r4a-doc-hard-delete",
                    "hard_delete",
                    {"table": "documents", "sync_uid": doc_uid},
                    clock.tick(),
                )
            ],
        )
        _assert_clean(conn)
    finally:
        conn.close()

    # Peer C: the document hard delete lands first, then the biomarker.
    conn = get_connection(_vault(tmp_path, "r4-peer-c"))
    try:
        clock = _Clock()
        apply_sync_events(
            conn,
            [
                _event(
                    "r4c-member",
                    "entity.upsert",
                    _member_payload(member_uid, "Synthetic One"),
                    clock.tick(),
                ),
                _event(
                    "r4c-doc-hard-delete",
                    "hard_delete",
                    {"table": "documents", "sync_uid": doc_uid},
                    clock.tick(),
                ),
            ],
        )
        result = apply_sync_events(
            conn,
            [
                _event(
                    "r4c-biomarker",
                    "entity.upsert",
                    _bio_payload(bio_uid, doc_uid),
                    clock.tick(),
                )
            ],
        )
        assert result["applied"] == 0
        assert result["deferred"] == 0
        _assert_clean(conn)
    finally:
        conn.close()

    # Peer D: the biomarker buffers first, then the document and member die.
    conn = get_connection(_vault(tmp_path, "r4-peer-d"))
    try:
        clock = _Clock()
        apply_sync_events(
            conn,
            [
                _event(
                    "r4d-biomarker",
                    "entity.upsert",
                    _bio_payload(bio_uid, doc_uid),
                    clock.tick(),
                )
            ],
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM sync_deferred_events").fetchone()[0] == 1
        )
        apply_sync_events(
            conn,
            [
                _event(
                    "r4d-doc-hard-delete",
                    "hard_delete",
                    {"table": "documents", "sync_uid": doc_uid},
                    clock.tick(),
                ),
                _event(
                    "r4d-member-hard-delete",
                    "hard_delete",
                    {"table": "members", "sync_uid": member_uid},
                    clock.tick(),
                ),
            ],
        )
        _assert_clean(conn)
    finally:
        conn.close()

    # A manual biomarker (no document at all) still applies after an unrelated
    # document hard delete — the ref is nullable, only its cascade is not.
    conn = get_connection(_vault(tmp_path, "r4-manual"))
    try:
        clock = _Clock()
        _seed_family(conn, clock, member_uid, doc_uid)
        apply_sync_events(
            conn,
            [
                _event(
                    "r4m-doc-hard-delete",
                    "hard_delete",
                    {"table": "documents", "sync_uid": doc_uid},
                    clock.tick(),
                )
            ],
        )
        result = apply_sync_events(
            conn,
            [
                _event(
                    "r4m-biomarker",
                    "entity.upsert",
                    _bio_payload(manual_uid, None),
                    clock.tick(),
                )
            ],
        )
        assert result["applied"] == 1
        row = conn.execute(
            "SELECT document_id, raw_name FROM biomarkers WHERE sync_uid = ?",
            (manual_uid,),
        ).fetchone()
        assert row is not None and row[0] is None and row[1] == canary
    finally:
        conn.close()


def test_deferred_document_purged_by_member_hard_delete_blocks_legacy_page(
    tmp_path: Path,
) -> None:
    """A buffered event killed by a hard delete hard-tombstones its own uid.

    Otherwise a legacy ``document_pages`` event that names no member would defer
    forever behind a document that can never arrive — and its PHI would sit in
    both event stores.
    """
    canary = "CANARY_LEGACY_PAGE_TEXT_R4"
    member_uid = _uid("r4b-member")
    doc_uid = _uid("r4b-document")
    page_uid = _uid("r4b-page")

    conn = get_connection(_vault(tmp_path, "r4b"))
    try:
        clock = _Clock()
        # The document arrives before its member, so it buffers.
        result = apply_sync_events(
            conn,
            [
                _event(
                    "r4b-document",
                    "entity.upsert",
                    _document_payload(doc_uid, member_uid),
                    clock.tick(),
                )
            ],
        )
        assert result["deferred"] == 1

        apply_sync_events(
            conn,
            [
                _event(
                    "r4b-member-hard-delete",
                    "hard_delete",
                    {"table": "members", "sync_uid": member_uid},
                    clock.tick(),
                )
            ],
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM sync_deferred_events").fetchone()[0] == 0
        )
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0

        # A legacy page event without ``member_sync_uid`` must be blocked, not
        # buffered behind the purged document.
        result = apply_sync_events(
            conn,
            [
                _event(
                    "r4b-page",
                    "entity.upsert",
                    _child_payload(
                        "document_pages",
                        page_uid,
                        {"document_sync_uid": doc_uid},
                        page_num=1,
                        extracted_text=canary,
                    ),
                    clock.tick(),
                )
            ],
        )
        assert result["applied"] == 0
        assert result["deferred"] == 0
        assert conn.execute("SELECT COUNT(*) FROM document_pages").fetchone()[0] == 0
        for table in ("sync_events", "sync_deferred_events"):
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                assert canary not in json.dumps([tuple(row)]), table
    finally:
        conn.close()
