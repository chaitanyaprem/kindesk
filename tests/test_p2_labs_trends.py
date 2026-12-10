"""P2 gate: lab parameter directory & per-parameter trend series.

Covers ``GET /api/members/{member_id}/biomarkers/parameters`` (aggregation,
latest-reading fields, name fallbacks, ordering) and
``GET /api/members/{member_id}/biomarkers/series?key=…`` (chronology, document
join, qualitative readings, 404s), plus strict member isolation, auth, and the
``/labs`` SPA fallback.

100% synthetic & offline: rows are inserted straight into the test vault DB and
no ingestion job is ever queued, so no LLM is contacted and no background write
can race the assertions.
"""
from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.db import get_connection

DIST_DIR = Path(__file__).resolve().parents[1] / "frontend" / "dist"
NOW = "2026-06-05T09:00:00+00:00"


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def conn(settings):
    connection = get_connection(settings.db_path)
    try:
        yield connection
    finally:
        connection.close()


def create_member(client: TestClient, name: str) -> str:
    resp = client.post("/api/members", json={"name": name})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def add_document(
    conn: sqlite3.Connection,
    member_id: str,
    *,
    title: str,
    report_date: str | None = None,
    created_at: str = NOW,
) -> str:
    doc_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO documents (id, member_id, kind, modality, title, report_date,"
        " status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (doc_id, member_id, "lab_pdf", "pdf", title, report_date, "completed",
         created_at, created_at),
    )
    conn.commit()
    return doc_id


def add_reading(conn: sqlite3.Connection, member_id: str, **fields) -> int:
    """Insert one biomarker row; unspecified columns stay NULL."""
    payload = {
        "member_id": member_id,
        "created_at": NOW,
        "updated_at": NOW,
        **fields,
    }
    columns = ", ".join(payload)
    marks = ", ".join("?" * len(payload))
    cur = conn.execute(
        f"INSERT INTO biomarkers ({columns}) VALUES ({marks})",
        tuple(payload.values()),
    )
    conn.commit()
    return int(cur.lastrowid)


@pytest.fixture
def members(auth_client: TestClient) -> dict[str, str]:
    return {
        "a": create_member(auth_client, "Synthetic Alpha"),
        "b": create_member(auth_client, "Synthetic Beta"),
        "c": create_member(auth_client, "Synthetic Gamma"),
    }


@pytest.fixture
def alpha_data(conn: sqlite3.Connection, members: dict[str, str]) -> dict[str, str]:
    """Member A: two dated panels + one undated panel, inserted out of order."""
    member_id = members["a"]
    doc_jan = add_document(
        conn, member_id, title="Synthetic Panel Jan", report_date="2026-01-15",
        created_at="2026-01-16T09:00:00+00:00",
    )
    doc_apr = add_document(
        conn, member_id, title="Synthetic Panel Apr", report_date="2026-04-10",
        created_at="2026-04-11T09:00:00+00:00",
    )
    # No observed_on AND no report_date: the effective date must fall back to
    # the document's created_at date.
    doc_undated = add_document(
        conn, member_id, title="Synthetic Panel Undated", report_date=None,
        created_at="2026-06-05T09:00:00+00:00",
    )

    # Hemoglobin: 4 readings across 3 documents (2 share one date), deliberately
    # inserted newest-first to prove the endpoint orders by effective date.
    add_reading(
        conn, member_id, document_id=doc_undated, canonical_key="hemoglobin",
        display_name="Hb", raw_name="HAEMOGLOBIN", value_num=12.6, unit="g/dL",
        ref_low=12.0, ref_high=16.0, status="normal", method="SLS",
    )
    add_reading(
        conn, member_id, document_id=doc_apr, canonical_key="hemoglobin",
        display_name="Hb", raw_name="HAEMOGLOBIN", value_num=11.4, unit="g/dL",
        ref_low=12.0, ref_high=16.0, status="low", observed_on="2026-04-10",
    )
    add_reading(
        conn, member_id, document_id=doc_jan, canonical_key="hemoglobin",
        display_name="Hb", raw_name="HAEMOGLOBIN", value_num=13.2, unit="g/dL",
        ref_low=12.0, ref_high=16.0, status="normal", observed_on="2026-01-15",
        method="SLS", verified=1,
    )
    add_reading(
        conn, member_id, document_id=doc_apr, canonical_key="hemoglobin",
        display_name="Hb", raw_name="HAEMOGLOBIN", value_num=11.9, unit="g/dL",
        ref_low=12.0, ref_high=16.0, status="low", observed_on="2026-04-10",
    )

    # Glucose: 2 readings, latest out of range.
    add_reading(
        conn, member_id, document_id=doc_jan, canonical_key="glucose_fasting",
        display_name="Fasting Glucose", value_num=92.0, unit="mg/dL",
        ref_low=70.0, ref_high=99.0, status="normal", observed_on="2026-01-15",
    )
    add_reading(
        conn, member_id, document_id=doc_apr, canonical_key="glucose_fasting",
        display_name="Fasting Glucose", value_num=118.0, unit="mg/dL",
        ref_low=70.0, ref_high=99.0, status="high", observed_on="2026-04-10",
    )

    # No canonical_key: identity falls back to display_name, then raw_name.
    add_reading(
        conn, member_id, document_id=doc_jan, canonical_key=None,
        display_name="Vitamin B12", raw_name="VIT B12", value_num=301.0,
        unit="pg/mL", status="unknown", observed_on="2026-02-01",
    )
    add_reading(
        conn, member_id, document_id=doc_apr, canonical_key=None,
        display_name=None, raw_name="  Serum Iron  ", value_num=80.0,
        unit="ug/dL", status="normal", observed_on="2026-03-01",
    )
    # Out-of-range latest with the fewest readings — must still sort first.
    add_reading(
        conn, member_id, document_id=doc_apr, canonical_key=None,
        display_name="Zeta Marker", value_num=0.4, unit="x", status="low",
        observed_on="2026-04-10",
    )
    # No usable name at all: must never surface as a parameter.
    add_reading(
        conn, member_id, document_id=doc_jan, canonical_key=None,
        display_name="   ", raw_name="", value_num=1.0, status="normal",
        observed_on="2026-01-15",
    )
    return {"jan": doc_jan, "apr": doc_apr, "undated": doc_undated}


def parameters(client: TestClient, member_id: str) -> list[dict]:
    resp = client.get(f"/api/members/{member_id}/biomarkers/parameters")
    assert resp.status_code == 200, resp.text
    return resp.json()


def by_key(rows: list[dict]) -> dict[str, dict]:
    return {row["key"]: row for row in rows}


# ---------------------------------------------------------------------------
# (a) Parameter directory aggregation
# ---------------------------------------------------------------------------


def test_parameters_aggregate_counts_dates_and_latest_reading(
    auth_client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    rows = parameters(auth_client, members["a"])
    hb = by_key(rows)["hemoglobin"]

    assert hb["count"] == 4
    assert hb["out_of_range_count"] == 2
    assert hb["first_seen"] == "2026-01-15"
    # Undated row resolves through documents.created_at.
    assert hb["last_seen"] == "2026-06-05"
    assert hb["latest_value_num"] == pytest.approx(12.6)
    assert hb["latest_value_text"] is None
    assert hb["latest_comparator"] is None
    assert hb["latest_unit"] == "g/dL"
    assert hb["latest_status"] == "normal"
    assert hb["latest_ref_low"] == pytest.approx(12.0)
    assert hb["latest_ref_high"] == pytest.approx(16.0)


def test_parameters_use_catalog_display_name_and_loinc(
    auth_client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    rows = by_key(parameters(auth_client, members["a"]))
    # Stored display_name is the abbreviated "Hb"; the catalog wins.
    assert rows["hemoglobin"]["display_name"] == "Hemoglobin"
    assert rows["hemoglobin"]["loinc_code"] == "718-7"
    assert rows["glucose_fasting"]["display_name"] == "Fasting Glucose (FBS)"
    assert rows["glucose_fasting"]["loinc_code"] == "1558-6"


def test_parameters_fall_back_to_display_name_then_raw_name(
    auth_client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    rows = by_key(parameters(auth_client, members["a"]))
    assert "Vitamin B12" in rows
    assert rows["Vitamin B12"]["display_name"] == "Vitamin B12"
    assert rows["Vitamin B12"]["loinc_code"] is None
    assert rows["Vitamin B12"]["count"] == 1
    # raw_name is trimmed for the key and used as the display name.
    assert "Serum Iron" in rows
    assert rows["Serum Iron"]["display_name"] == "Serum Iron"


def test_parameters_skip_rows_without_any_name(
    auth_client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    rows = parameters(auth_client, members["a"])
    keys = {row["key"] for row in rows}
    assert keys == {
        "hemoglobin",
        "glucose_fasting",
        "Vitamin B12",
        "Serum Iron",
        "Zeta Marker",
    }
    assert all(row["key"].strip() for row in rows)


def test_parameters_sorted_out_of_range_then_count_then_name(
    auth_client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    rows = parameters(auth_client, members["a"])
    assert [row["key"] for row in rows] == [
        "glucose_fasting",  # latest high, 2 readings
        "Zeta Marker",  # latest low, 1 reading — out-of-range still wins
        "hemoglobin",   # latest normal, 4 readings
        "Serum Iron",   # 1 reading
        "Vitamin B12",  # 1 reading, name tie-break
    ]


def test_parameters_empty_member_returns_empty_list(
    auth_client: TestClient, members: dict[str, str]
) -> None:
    assert parameters(auth_client, members["b"]) == []


def test_parameters_effective_date_falls_back_to_biomarker_created_at(
    auth_client: TestClient, conn: sqlite3.Connection, members: dict[str, str]
) -> None:
    # Orphan reading: no document at all, so the row's own created_at dates it.
    add_reading(
        conn, members["a"], document_id=None, canonical_key=None,
        display_name="Orphan Marker", value_num=1.0, status=None,
        created_at="2026-07-09T10:00:00+00:00",
    )
    row = by_key(parameters(auth_client, members["a"]))["Orphan Marker"]
    assert row["first_seen"] == "2026-07-09"
    assert row["last_seen"] == "2026-07-09"
    assert row["latest_status"] is None


# ---------------------------------------------------------------------------
# (b) Per-parameter series
# ---------------------------------------------------------------------------


def test_series_is_chronological_and_joins_document_title(
    auth_client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    resp = auth_client.get(
        f"/api/members/{members['a']}/biomarkers/series", params={"key": "hemoglobin"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["key"] == "hemoglobin"
    assert body["display_name"] == "Hemoglobin"
    assert body["loinc_code"] == "718-7"
    assert body["unit"] == "g/dL"
    assert body["ref_low"] == pytest.approx(12.0)
    assert body["ref_high"] == pytest.approx(16.0)

    points = body["points"]
    assert [p["observed_on"] for p in points] == [
        "2026-01-15",
        "2026-04-10",
        "2026-04-10",
        "2026-06-05",
    ]
    # Same effective date → row id breaks the tie, ascending.
    same_day = [p["id"] for p in points if p["observed_on"] == "2026-04-10"]
    assert same_day == sorted(same_day)
    assert [p["value_num"] for p in points] == pytest.approx([13.2, 11.4, 11.9, 12.6])

    titles = [p["document_title"] for p in points]
    assert titles == [
        "Synthetic Panel Jan",
        "Synthetic Panel Apr",
        "Synthetic Panel Apr",
        "Synthetic Panel Undated",
    ]
    assert [p["document_id"] for p in points] == [
        alpha_data["jan"],
        alpha_data["apr"],
        alpha_data["apr"],
        alpha_data["undated"],
    ]
    assert points[0]["verified"] == 1
    assert points[1]["verified"] == 0
    assert points[0]["method"] == "SLS"
    assert points[1]["method"] is None
    assert points[1]["status"] == "low"
    assert points[0]["ref_low"] == pytest.approx(12.0)
    assert points[0]["ref_high"] == pytest.approx(16.0)


def test_series_point_shape_matches_contract(
    auth_client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    resp = auth_client.get(
        f"/api/members/{members['a']}/biomarkers/series", params={"key": "glucose_fasting"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {
        "key", "display_name", "loinc_code", "unit", "ref_low", "ref_high", "points",
    }
    for point in body["points"]:
        assert set(point) == {
            "id", "observed_on", "value_num", "value_text", "comparator", "unit",
            "ref_low", "ref_high", "ref_text", "status", "method", "verified",
            "document_id", "document_title",
        }
        assert isinstance(point["id"], int)
        assert isinstance(point["verified"], int)


def test_series_qualitative_only_readings(
    auth_client: TestClient, conn: sqlite3.Connection, members: dict[str, str]
) -> None:
    member_id = members["c"]
    doc = add_document(conn, member_id, title="Synthetic Urine Panel", report_date="2026-05-02")
    add_reading(
        conn, member_id, document_id=doc, canonical_key=None,
        display_name="Urine Protein", value_num=None, value_text="Negative",
        status="unknown", observed_on="2026-05-02",
    )
    add_reading(
        conn, member_id, document_id=doc, canonical_key=None,
        display_name="Urine Protein", value_num=None, value_text="Trace",
        comparator="<", status=None, observed_on="2026-05-20",
    )

    resp = auth_client.get(
        f"/api/members/{member_id}/biomarkers/series", params={"key": "Urine Protein"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["display_name"] == "Urine Protein"
    assert body["unit"] is None
    assert body["ref_low"] is None
    assert body["ref_high"] is None
    assert [p["value_text"] for p in body["points"]] == ["Negative", "Trace"]
    assert all(p["value_num"] is None for p in body["points"])
    assert body["points"][1]["comparator"] == "<"
    assert body["points"][1]["status"] is None


def test_series_top_level_fields_use_most_recent_reading_that_has_them(
    auth_client: TestClient, conn: sqlite3.Connection, members: dict[str, str]
) -> None:
    member_id = members["c"]
    doc = add_document(conn, member_id, title="Synthetic Iron Panel", report_date="2026-02-01")
    add_reading(
        conn, member_id, document_id=doc, canonical_key=None,
        display_name="Serum Iron", value_num=95.0, unit="ug/dL",
        ref_low=60.0, ref_high=170.0, status="normal", observed_on="2026-02-01",
    )
    # Newest reading carries no unit / range at all.
    add_reading(
        conn, member_id, document_id=doc, canonical_key=None,
        display_name="Serum Iron", value_num=88.0, unit=None, ref_low=None,
        ref_high=None, status="normal", observed_on="2026-08-01",
    )

    resp = auth_client.get(
        f"/api/members/{member_id}/biomarkers/series", params={"key": "Serum Iron"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["unit"] == "ug/dL"
    assert body["ref_low"] == pytest.approx(60.0)
    assert body["ref_high"] == pytest.approx(170.0)
    assert body["points"][-1]["unit"] is None


def test_series_falls_back_to_catalog_reference_range(
    auth_client: TestClient, conn: sqlite3.Connection, members: dict[str, str]
) -> None:
    member_id = members["c"]
    doc = add_document(conn, member_id, title="Synthetic CBC", report_date="2026-03-03")
    add_reading(
        conn, member_id, document_id=doc, canonical_key="hemoglobin",
        display_name="Hemoglobin", value_num=13.0, unit=None, ref_low=None,
        ref_high=None, status="normal", observed_on="2026-03-03",
    )

    resp = auth_client.get(
        f"/api/members/{member_id}/biomarkers/series", params={"key": "hemoglobin"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["unit"] == "g/dL"
    assert body["ref_low"] == pytest.approx(12.0)
    assert body["ref_high"] == pytest.approx(16.0)


def test_series_unknown_key_returns_404(
    auth_client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    resp = auth_client.get(
        f"/api/members/{members['a']}/biomarkers/series", params={"key": "not-a-marker"}
    )
    assert resp.status_code == 404
    assert "application/json" in resp.headers["content-type"]


def test_series_blank_key_returns_404(
    auth_client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    resp = auth_client.get(
        f"/api/members/{members['a']}/biomarkers/series", params={"key": "   "}
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# (c) Isolation & auth
# ---------------------------------------------------------------------------


def test_member_b_cannot_read_member_a_parameters_or_series(
    auth_client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    a, b = members["a"], members["b"]
    assert parameters(auth_client, a)  # sanity: A does have data

    # B's own (empty) directory must not leak A's parameters.
    assert parameters(auth_client, b) == []

    # A's key queried through B's member id is a 404, never a 403.
    resp = auth_client.get(f"/api/members/{b}/biomarkers/series", params={"key": "hemoglobin"})
    assert resp.status_code == 404
    assert b"hemoglobin" not in resp.content.lower()


def test_unknown_member_returns_404_not_403(auth_client: TestClient) -> None:
    assert auth_client.get("/api/members/no-such-member/biomarkers/parameters").status_code == 404
    resp = auth_client.get(
        "/api/members/no-such-member/biomarkers/series", params={"key": "hemoglobin"}
    )
    assert resp.status_code == 404


def test_lab_endpoints_require_authentication(
    client: TestClient, members: dict[str, str], alpha_data: dict[str, str]
) -> None:
    member_id = members["a"]
    # `auth_client` is this same TestClient — drop the session cookie to act
    # as an unauthenticated caller.
    client.cookies.clear()
    assert client.get(f"/api/members/{member_id}/biomarkers/parameters").status_code == 401
    assert (
        client.get(
            f"/api/members/{member_id}/biomarkers/series", params={"key": "hemoglobin"}
        ).status_code
        == 401
    )


# ---------------------------------------------------------------------------
# (d) SPA fallback for the /labs client route
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not (DIST_DIR / "index.html").is_file(),
    reason="frontend/dist not built (run pnpm build in frontend/)",
)
def test_labs_route_falls_back_to_index_html(client: TestClient) -> None:
    resp = client.get("/labs")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert resp.content == (DIST_DIR / "index.html").read_bytes()
    assert "default-src 'self'" in resp.headers["content-security-policy"]
