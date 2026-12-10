"""Lab parameter directory + per-parameter trend series (P2).

Every route requires the household session and is strictly scoped by
``member_id`` — an unknown or cross-member id is a 404 (never a 403), so the
existence of another member's data is never leaked.

Parameter identity is the same expression everywhere::

    COALESCE(NULLIF(TRIM(b.canonical_key), ''),
             NULLIF(TRIM(b.display_name), ''),
             TRIM(b.raw_name))

Rows whose three names are all null/empty have no identity and are skipped.
Chronology follows ``COALESCE(b.observed_on, d.report_date,
substr(d.created_at, 1, 10), substr(b.created_at, 1, 10))``; the
frontend-facing ``observed_on`` of a series point carries that effective date
(same convention as ``agent._group_biomarkers``).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..auth import require_auth
from ..db import get_connection, get_member
from ..normalizer import get_entry

router = APIRouter(tags=["labs"], dependencies=[Depends(require_auth)])

_KEY_SQL = (
    "COALESCE(NULLIF(TRIM(b.canonical_key), ''), NULLIF(TRIM(b.display_name), ''),"
    " TRIM(b.raw_name))"
)
_EFFECTIVE_DATE_SQL = (
    "COALESCE(b.observed_on, d.report_date, substr(d.created_at, 1, 10),"
    " substr(b.created_at, 1, 10))"
)
_KNOWN_STATUSES = ("normal", "high", "low", "unknown")
_OUT_OF_RANGE = ("high", "low")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _db(request: Request):
    return get_connection(request.app.state.settings.db_path)


def _require_member(conn, member_id: str) -> None:
    if get_member(conn, member_id) is None:
        raise HTTPException(status_code=404, detail="member not found")


def _text(value) -> str | None:
    """Blank strings collapse to None so payloads never carry ''."""
    if value is None:
        return None
    text = str(value)
    return text if text.strip() else None


def _num(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _status(value) -> str | None:
    text = _text(value)
    return text.strip() if text and text.strip() in _KNOWN_STATUSES else None


def _date(value) -> str | None:
    """Effective date as ``YYYY-MM-DD`` (timestamps collapse to their date)."""
    text = _text(value)
    if text is None:
        return None
    text = text.strip()
    if len(text) > 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return text


def _latest_text(rows: list[dict], *fields: str) -> str | None:
    """Newest row (rows arrive oldest → newest) carrying a non-empty value.

    Trimmed: these strings become the parameter's identity and labels (the
    grouping key is ``TRIM``-ed in SQL too).
    """
    for row in reversed(rows):
        for field in fields:
            text = _text(row.get(field))
            if text is not None:
                return text.strip()
    return None


def _latest_num(rows: list[dict], field: str) -> float | None:
    for row in reversed(rows):
        value = _num(row.get(field))
        if value is not None:
            return value
    return None


def _catalog_entry(rows: list[dict]):
    """Catalog entry for this parameter, when its canonical_key is known."""
    for row in rows:
        key = _text(row.get("canonical_key"))
        if key is None:
            continue
        entry = get_entry(key.strip())
        if entry is not None:
            return entry
    return None


def _display_name(rows: list[dict], key: str, entry) -> str:
    if entry is not None:
        return entry.display_name
    return _latest_text(rows, "display_name", "raw_name") or key


def _loinc_code(rows: list[dict], entry) -> str | None:
    return _latest_text(rows, "loinc_code") or (entry.loinc_code if entry else None)


def _summary(key: str, rows: list[dict]) -> dict:
    entry = _catalog_entry(rows)
    latest = rows[-1]
    dates = [d for d in (_date(r.get("effective_date")) for r in rows) if d is not None]
    return {
        "key": key,
        "display_name": _display_name(rows, key, entry),
        "loinc_code": _loinc_code(rows, entry),
        "count": len(rows),
        "out_of_range_count": sum(
            1 for r in rows if (_status(r.get("status")) or "") in _OUT_OF_RANGE
        ),
        "first_seen": dates[0] if dates else None,
        "last_seen": dates[-1] if dates else None,
        "latest_value_num": _num(latest.get("value_num")),
        "latest_value_text": _text(latest.get("value_text")),
        "latest_comparator": _text(latest.get("comparator")),
        "latest_unit": _text(latest.get("unit")),
        "latest_status": _status(latest.get("status")),
        "latest_ref_low": _num(latest.get("ref_low")),
        "latest_ref_high": _num(latest.get("ref_high")),
    }


# ---------------------------------------------------------------------------
# Parameter directory
# ---------------------------------------------------------------------------


@router.get("/api/members/{member_id}/biomarkers/parameters")
def list_biomarker_parameters(member_id: str, request: Request):
    """Distinct lab parameters for this member with counts, effective-date
    span, and the latest reading's value/status/reference range.

    Ordered: out-of-range latest first, then reading count DESC, then display
    name ASC.
    """
    conn = _db(request)
    try:
        _require_member(conn, member_id)
        rows = conn.execute(
            f"SELECT {_KEY_SQL} AS param_key, {_EFFECTIVE_DATE_SQL} AS effective_date,"
            " b.canonical_key, b.display_name, b.raw_name, b.loinc_code,"
            " b.value_num, b.value_text, b.comparator, b.unit,"
            " b.ref_low, b.ref_high, b.status"
            " FROM biomarkers b"
            " LEFT JOIN documents d ON d.id = b.document_id"
            " WHERE b.member_id = ?"
            " ORDER BY param_key, effective_date, b.id",
            (member_id,),
        ).fetchall()

        groups: dict[str, list[dict]] = {}
        for row in rows:
            key = _text(row["param_key"])
            if key is None:
                # No canonical key, display name, or raw name — nothing to show.
                continue
            groups.setdefault(key, []).append(dict(row))

        summaries = [_summary(key, group) for key, group in groups.items()]
        summaries.sort(
            key=lambda s: (
                0 if (s["latest_status"] or "") in _OUT_OF_RANGE else 1,
                -s["count"],
                s["display_name"],
            )
        )
        return summaries
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Per-parameter trend series
# ---------------------------------------------------------------------------


@router.get("/api/members/{member_id}/biomarkers/series")
def get_biomarker_series(member_id: str, request: Request, key: str = Query(...)):
    """Chronological readings for one parameter key of this member.

    404 when the member has no readings for ``key`` (and for unknown members).
    """
    if not key.strip():
        raise HTTPException(status_code=404, detail="no readings for key")

    conn = _db(request)
    try:
        _require_member(conn, member_id)
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT b.id, {_EFFECTIVE_DATE_SQL} AS effective_date,"
                " b.canonical_key, b.display_name, b.raw_name, b.loinc_code,"
                " b.value_num, b.value_text, b.comparator, b.unit,"
                " b.ref_low, b.ref_high, b.ref_text, b.status, b.method,"
                " b.verified, b.document_id, d.title AS document_title"
                " FROM biomarkers b"
                " LEFT JOIN documents d ON d.id = b.document_id"
                f" WHERE b.member_id = ? AND {_KEY_SQL} = ?"
                " ORDER BY effective_date, b.id",
                (member_id, key),
            ).fetchall()
        ]
        if not rows:
            raise HTTPException(status_code=404, detail="no readings for key")

        entry = _catalog_entry(rows)
        # Top-level unit / reference bounds come from the most recent reading
        # that actually carries them, falling back to the catalog default.
        default_range = (entry.ref_ranges.get("default") if entry else None) or (None, None)
        ref_low = _latest_num(rows, "ref_low")
        ref_high = _latest_num(rows, "ref_high")
        if ref_low is None:
            ref_low = _num(default_range[0])
        if ref_high is None:
            ref_high = _num(default_range[1])
        unit = _latest_text(rows, "unit") or (entry.canonical_unit if entry else None)

        points = [
            {
                "id": r["id"],
                "observed_on": _date(r.get("effective_date")),
                "value_num": _num(r.get("value_num")),
                "value_text": _text(r.get("value_text")),
                "comparator": _text(r.get("comparator")),
                "unit": _text(r.get("unit")),
                "ref_low": _num(r.get("ref_low")),
                "ref_high": _num(r.get("ref_high")),
                "ref_text": _text(r.get("ref_text")),
                "status": _status(r.get("status")),
                "method": _text(r.get("method")),
                "verified": int(r.get("verified") or 0),
                "document_id": r.get("document_id"),
                "document_title": _text(r.get("document_title")),
            }
            for r in rows
        ]
        return {
            "key": key,
            "display_name": _display_name(rows, key, entry),
            "loinc_code": _loinc_code(rows, entry),
            "unit": unit,
            "ref_low": ref_low,
            "ref_high": ref_high,
            "points": points,
        }
    finally:
        conn.close()
