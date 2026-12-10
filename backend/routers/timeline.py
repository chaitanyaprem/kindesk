"""Unified patient history timeline (Phase A).

One member-scoped endpoint that normalizes documents, clinical rows, episodes
and vitals into a single chronological envelope. Every route requires the
household session AND is strictly scoped by ``member_id`` — another member's
``scenario_id`` reads as absent (404, never 403, so existence is not leaked).
"""
from __future__ import annotations

import re
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..auth import require_auth
from ..db import condition_document_ids, enrich_conditions, get_connection, get_member
from ..normalizer import parse_indian_date
from ..vaccines import parse_antigens
from .documents import _condition_ids_map

router = APIRouter(tags=["timeline"], dependencies=[Depends(require_auth)])

# Tie-break order for events sharing an ``event_date`` (lower sorts first).
EVENT_TYPES = (
    "document",
    "scenario",
    "condition",
    "medication",
    "allergy",
    "vital",
    "immunization",
)
_DEFAULT_TYPES = (
    "document",
    "condition",
    "medication",
    "allergy",
    "scenario",
    "immunization",
)
_PRIORITY = {name: index for index, name in enumerate(EVENT_TYPES)}

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_YEAR_RE = re.compile(r"^\d{4}$")
_ABNORMAL_STATUSES = ("high", "low")
_MAX_ABNORMAL_MARKERS = 6

# Standalone labels for the daily vitals roll-up (BP pairs are merged first).
_VITAL_LABELS = {
    "bp_systolic": "Systolic",
    "bp_diastolic": "Diastolic",
    "pulse": "Pulse",
    "weight_kg": "Weight",
    "height_cm": "Height",
    "spo2": "SpO2",
    "temp_c": "Temp",
    "glucose_mg_dl": "Glucose",
}
_VITAL_UNITS = {
    "bp_systolic": "mmHg",
    "bp_diastolic": "mmHg",
    "pulse": "bpm",
    "weight_kg": "kg",
    "height_cm": "cm",
    "spo2": "%",
    "temp_c": "°C",
    "glucose_mg_dl": "mg/dL",
}
# Display order of the non-BP vitals inside one day's subtitle.
_VITAL_ORDER = ("pulse", "weight_kg", "height_cm", "spo2", "temp_c", "glucose_mg_dl")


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
    text = str(value).strip()
    return text or None


def _day(value) -> str | None:
    """Effective date as strict ISO ``YYYY-MM-DD``.

    ISO strings (and timestamps whose head is ISO) collapse to their date;
    everything else goes through :func:`parse_indian_date`, so unparseable
    garbage yields ``None`` and the event falls back to its created date
    instead of poisoning year filters with a non-ISO string.
    """
    text = _text(value)
    if not text:
        return None
    if _ISO_DATE_RE.match(text):
        return text
    head = text[:10]
    if _ISO_DATE_RE.match(head):
        return head
    return parse_indian_date(text)


def _join(parts) -> str | None:
    items = [item for item in (_text(part) for part in parts) if item]
    return " · ".join(items) if items else None


def _num_text(value) -> str:
    if value is None:
        return ""
    num = float(value)
    if num.is_integer():
        return str(int(num))
    return f"{num:.2f}".rstrip("0").rstrip(".")


def _parse_types(raw: str | None, include_vitals: bool) -> tuple[str, ...]:
    """Closed vocabulary — anything outside EVENT_TYPES is a 400."""
    default = _DEFAULT_TYPES + (("vital",) if include_vitals else ())
    if raw is None or not raw.strip():
        return default
    wanted: list[str] = []
    for chunk in raw.split(","):
        value = chunk.strip().lower()
        if not value:
            continue
        if value not in EVENT_TYPES:
            raise HTTPException(
                status_code=400,
                detail=f"types must be a subset of: {', '.join(EVENT_TYPES)}",
            )
        if value not in wanted:
            wanted.append(value)
    return tuple(wanted) or default


def _parse_year(raw: str | None) -> str | None:
    text = _text(raw)
    if text is None:
        return None
    if text != "undated" and not _YEAR_RE.fullmatch(text):
        raise HTTPException(
            status_code=400, detail="year must be a 4-digit year or 'undated'"
        )
    return text


def _parse_bound(raw: str | None, field: str) -> str | None:
    text = _text(raw)
    if text is None:
        return None
    if not _ISO_DATE_RE.fullmatch(text):
        raise HTTPException(status_code=400, detail=f"{field} must be YYYY-MM-DD")
    try:
        date.fromisoformat(text)
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"{field} must be a valid YYYY-MM-DD date"
        )
    return text


def _link(
    route: str,
    *,
    doc_id: str | None = None,
    scenario_id: int | None = None,
    tab: str | None = None,
    item_id: int | None = None,
) -> dict:
    return {
        "route": route,
        "doc_id": doc_id,
        "scenario_id": scenario_id,
        "tab": tab,
        "item_id": item_id,
    }


def _envelope(
    *,
    event_id: str,
    event_type: str,
    event_date: str | None,
    end_date: str | None = None,
    fallback_date: str | None = None,
    title: str,
    subtitle: str | None = None,
    summary: str | None = None,
    status: str | None = None,
    verified: bool = True,
    link: dict,
    source_doc_id: str | None = None,
    meta: dict,
) -> dict:
    return {
        "id": event_id,
        "event_type": event_type,
        "event_date": event_date,
        "end_date": end_date,
        "undated": event_date is None,
        "fallback_date": fallback_date,
        "title": title,
        "subtitle": subtitle,
        "summary": summary,
        "status": status,
        "verified": bool(verified),
        "link": link,
        "source_doc_id": source_doc_id,
        "meta": meta,
    }


# ---------------------------------------------------------------------------
# Event sources
# ---------------------------------------------------------------------------


def _document_events(conn, member_id: str, attached: set[str] | None) -> list[dict]:
    sql = (
        "SELECT d.*, ds.study_uid, ds.study_date, ds.series_count, ds.instance_count"
        " FROM documents d"
        " LEFT JOIN dicom_studies ds"
        " ON ds.document_id = d.id AND ds.member_id = d.member_id"
        " WHERE d.member_id = ?"
    )
    rows = [dict(row) for row in conn.execute(sql, (member_id,)).fetchall()]
    if attached is not None:
        rows = [row for row in rows if row["id"] in attached]

    scenario_ids: dict[str, list[int]] = {}
    for doc_id, scenario_id in conn.execute(
        "SELECT sd.document_id, sd.scenario_id FROM scenario_documents sd"
        " JOIN scenarios s ON s.id = sd.scenario_id"
        " WHERE s.member_id = ? ORDER BY sd.scenario_id",
        (member_id,),
    ).fetchall():
        scenario_ids.setdefault(doc_id, []).append(scenario_id)

    condition_ids = _condition_ids_map(conn, member_id, [row["id"] for row in rows])

    counts = {
        row["document_id"]: (
            int(row["biomarker_count"] or 0),
            int(row["abnormal_count"] or 0),
        )
        for row in conn.execute(
            "SELECT document_id, COUNT(*) AS biomarker_count,"
            " SUM(CASE WHEN status IN ('high','low') THEN 1 ELSE 0 END)"
            " AS abnormal_count"
            " FROM biomarkers WHERE member_id = ? AND document_id IS NOT NULL"
            " GROUP BY document_id",
            (member_id,),
        ).fetchall()
    }

    max_observed: dict[str, str] = {
        row["document_id"]: row["max_observed"]
        for row in conn.execute(
            "SELECT document_id, MAX(observed_on) AS max_observed FROM biomarkers"
            " WHERE member_id = ? AND document_id IS NOT NULL"
            " AND observed_on IS NOT NULL AND TRIM(observed_on) != ''"
            " GROUP BY document_id",
            (member_id,),
        ).fetchall()
        if row["max_observed"]
    }

    markers: dict[str, list[dict]] = {}
    for row in conn.execute(
        "SELECT document_id, canonical_key, display_name, raw_name, value_num,"
        " value_text, unit, status FROM biomarkers"
        " WHERE member_id = ? AND document_id IS NOT NULL"
        " AND status IN ('high','low')"
        " ORDER BY document_id, COALESCE(NULLIF(display_name, ''),"
        " NULLIF(raw_name, ''), NULLIF(canonical_key, '')), id",
        (member_id,),
    ).fetchall():
        bucket = markers.setdefault(row["document_id"], [])
        if len(bucket) >= _MAX_ABNORMAL_MARKERS:
            continue
        display_name = _text(row["display_name"]) or _text(row["raw_name"])
        bucket.append(
            {
                "key": _text(row["canonical_key"]) or display_name,
                "display_name": display_name,
                "value_num": row["value_num"],
                "value_text": _text(row["value_text"]),
                "unit": _text(row["unit"]),
                "status": _text(row["status"]),
            }
        )

    events: list[dict] = []
    for row in rows:
        doc_id = row["id"]
        event_date = (
            _day(row["report_date"])
            or _day(row["study_date"])
            or _day(max_observed.get(doc_id))
        )
        is_dicom = row["study_uid"] is not None
        biomarker_count, abnormal_count = counts.get(doc_id, (0, 0))
        events.append(
            _envelope(
                event_id=f"document:{doc_id}",
                event_type="document",
                event_date=event_date,
                fallback_date=_day(row["created_at"]),
                title=_text(row["title"])
                or _text(row["original_filename"])
                or "Untitled document",
                subtitle=_join([row["provider_org"], row["modality"] or row["kind"]]),
                summary=_text(row["summary"]) or _text(row["notes"]),
                status=_text(row["status"]),
                link=_link("reports", doc_id=doc_id),
                meta={
                    "doc_id": doc_id,
                    "kind": _text(row["kind"]),
                    "modality": _text(row["modality"]),
                    "mime_type": _text(row["mime_type"]),
                    "provider_org": _text(row["provider_org"]),
                    "page_count": row["page_count"],
                    "patient_mismatch": bool(row["patient_mismatch"]),
                    "scenario_ids": scenario_ids.get(doc_id, []),
                    "condition_ids": condition_ids.get(doc_id, []),
                    "is_dicom": is_dicom,
                    "dicom_series_count": int(row["series_count"] or 0) if is_dicom else 0,
                    "dicom_instance_count": int(row["instance_count"] or 0) if is_dicom else 0,
                    "biomarker_count": biomarker_count,
                    "abnormal_count": abnormal_count,
                    "abnormal_markers": markers.get(doc_id, []),
                },
            )
        )
    return events


def _scenario_events(
    conn, member_id: str, scenario_id: int | None, condition_id: int | None = None
) -> list[dict]:
    sql = (
        "SELECT s.*, c.name AS condition_name,"
        " (SELECT COUNT(*) FROM scenario_documents sd WHERE sd.scenario_id = s.id)"
        " AS document_count FROM scenarios s"
        " LEFT JOIN conditions c ON c.id = s.condition_id AND c.member_id = s.member_id"
        " WHERE s.member_id = ?"
    )
    params: list = [member_id]
    if scenario_id is not None:
        sql += " AND s.id = ?"
        params.append(scenario_id)
    if condition_id is not None:
        sql += " AND s.condition_id = ?"
        params.append(condition_id)
    events: list[dict] = []
    for row in conn.execute(sql, params).fetchall():
        document_count = int(row["document_count"] or 0)
        events.append(
            _envelope(
                event_id=f"scenario:{row['id']}",
                event_type="scenario",
                event_date=_day(row["started_on"]),
                end_date=_day(row["ended_on"]),
                title=row["title"],
                subtitle=(
                    f"{document_count} linked report"
                    f"{'' if document_count == 1 else 's'}"
                ),
                summary=_text(row["description"]),
                status=_text(row["status"]),
                link=_link("reports", scenario_id=row["id"]),
                meta={
                    "scenario_id": row["id"],
                    "color": _text(row["color"]),
                    "document_count": document_count,
                    "condition_id": row["condition_id"],
                    "condition_name": _text(row["condition_name"]),
                },
            )
        )
    return events


def _condition_events(
    conditions: list[dict], attached: set[str] | None, condition_id: int | None
) -> list[dict]:
    """Condition rows are already enriched (course, tracked markers, counts).

    Under the Condition Lens only the lensed condition itself is emitted; the
    episode lens still narrows by attached document.
    """
    events: list[dict] = []
    for row in conditions:
        if condition_id is not None:
            if row["id"] != condition_id:
                continue
        elif attached is not None and row["document_id"] not in attached:
            continue
        icd10 = _text(row["icd10"])
        events.append(
            _envelope(
                event_id=f"condition:{row['id']}",
                event_type="condition",
                event_date=_day(row["diagnosed_on"]),
                end_date=_day(row["resolved_on"]),
                title=row["name"],
                subtitle=f"ICD-10 {icd10}" if icd10 else None,
                summary=_text(row["notes"]),
                status=_text(row["status"]),
                verified=bool(row["verified"]),
                link=_link("profile", tab="conditions", item_id=row["id"]),
                source_doc_id=row["document_id"],
                meta={
                    "condition_id": row["id"],
                    "icd10": icd10,
                    "course": row["course"],
                    "tracked_biomarkers": row["tracked_biomarkers"],
                    "document_count": row["document_count"],
                    "medication_count": row["medication_count"],
                    "scenario_count": row["scenario_count"],
                },
            )
        )
    return events


def _medication_summary(indication: str | None, notes: str | None) -> str | None:
    """Indication wins; a short note is appended rather than dropped."""
    if indication and notes and len(indication) + len(notes) <= 160:
        return f"{indication} · {notes}"
    return indication or notes


def _medication_events(
    conn,
    member_id: str,
    attached: set[str] | None,
    condition_id: int | None = None,
    condition_doc_ids: set[str] | None = None,
) -> list[dict]:
    """Under the Condition Lens a medication belongs when it is linked to the
    condition itself OR was prescribed from one of the condition's reports."""
    events: list[dict] = []
    for row in conn.execute(
        "SELECT * FROM medications WHERE member_id = ?", (member_id,)
    ).fetchall():
        if condition_id is not None:
            if (
                row["condition_id"] != condition_id
                and row["document_id"] not in (condition_doc_ids or set())
            ):
                continue
        elif attached is not None and row["document_id"] not in attached:
            continue
        indication = _text(row["indication"])
        events.append(
            _envelope(
                event_id=f"medication:{row['id']}",
                event_type="medication",
                event_date=_day(row["started_on"]),
                end_date=_day(row["ended_on"]),
                title=row["name"],
                subtitle=_join([row["dose"], row["frequency"], row["route"]]),
                summary=_medication_summary(indication, _text(row["notes"])),
                status="active" if row["active"] else "stopped",
                verified=bool(row["verified"]),
                link=_link("profile", tab="medications", item_id=row["id"]),
                source_doc_id=row["document_id"],
                meta={
                    "medication_id": row["id"],
                    "dose": _text(row["dose"]),
                    "frequency": _text(row["frequency"]),
                    "indication": indication,
                    "prescriber": _text(row["prescriber"]),
                    "active": bool(row["active"]),
                    "condition_id": row["condition_id"],
                },
            )
        )
    return events


def _allergy_events(conn, member_id: str, attached: set[str] | None) -> list[dict]:
    events: list[dict] = []
    for row in conn.execute(
        "SELECT * FROM allergies WHERE member_id = ?", (member_id,)
    ).fetchall():
        if attached is not None and row["document_id"] not in attached:
            continue
        reaction = _text(row["reaction"])
        severity = _text(row["severity"])
        events.append(
            _envelope(
                event_id=f"allergy:{row['id']}",
                event_type="allergy",
                event_date=_day(row["noted_on"]),
                title=row["substance"],
                subtitle=reaction,
                summary=_text(row["notes"]),
                status=severity,
                verified=bool(row["verified"]),
                link=_link("profile", tab="allergies", item_id=row["id"]),
                source_doc_id=row["document_id"],
                meta={
                    "allergy_id": row["id"],
                    "severity": severity,
                    "reaction": reaction,
                },
            )
        )
    return events


def _vital_subtitle(group: list[dict]) -> str:
    """Compact one-line roll-up: BP first, then the remaining kinds in order."""
    by_kind: dict[str, dict] = {}
    for entry in group:
        by_kind[entry["kind"]] = entry

    parts: list[str] = []
    systolic = by_kind.get("bp_systolic")
    diastolic = by_kind.get("bp_diastolic")
    if systolic and diastolic:
        unit = _text(systolic["unit"]) or _VITAL_UNITS["bp_systolic"]
        parts.append(
            f"BP {_num_text(systolic['value_num'])}/{_num_text(diastolic['value_num'])}"
            f" {unit}"
        )
        by_kind = {
            kind: entry
            for kind, entry in by_kind.items()
            if kind not in ("bp_systolic", "bp_diastolic")
        }

    def _order(kind: str) -> tuple[int, str]:
        return (_VITAL_ORDER.index(kind) if kind in _VITAL_ORDER else len(_VITAL_ORDER), kind)

    for kind in sorted(by_kind, key=_order):
        entry = by_kind[kind]
        label = _VITAL_LABELS.get(kind, kind.replace("_", " ").title())
        unit = _text(entry["unit"]) or _VITAL_UNITS.get(kind, "")
        parts.append(f"{label} {_num_text(entry['value_num'])} {unit}".rstrip())
    return " · ".join(parts)


def _immunization_events(conn, member_id: str, attached: set[str] | None) -> list[dict]:
    """Vaccination-card doses: given date wins, else the printed next-due date."""
    events: list[dict] = []
    for row in conn.execute(
        "SELECT * FROM immunizations WHERE member_id = ?", (member_id,)
    ).fetchall():
        if attached is not None and row["document_id"] not in attached:
            continue
        events.append(
            _envelope(
                event_id=f"immunization:{row['id']}",
                event_type="immunization",
                event_date=_day(row["administered_on"]) or _day(row["due_on"]),
                title=row["vaccine_name"],
                subtitle=_join([row["brand_name"], row["dose_label"], row["provider_org"]]),
                summary=_text(row["notes"]),
                status=_text(row["status"]),
                verified=bool(row["verified"]),
                link=_link("profile", tab="vaccinations", item_id=row["id"]),
                source_doc_id=row["document_id"],
                meta={
                    "immunization_id": row["id"],
                    "vaccine_key": row["vaccine_key"],
                    "antigens": parse_antigens(row),
                    "brand_name": _text(row["brand_name"]),
                    "dose_label": _text(row["dose_label"]),
                    "due_on": _day(row["due_on"]),
                    "lot_number": _text(row["lot_number"]),
                },
            )
        )
    return events


def _vital_events(conn, member_id: str, attached: set[str] | None) -> list[dict]:
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM vitals WHERE member_id = ? ORDER BY observed_at, id",
            (member_id,),
        ).fetchall()
    ]
    if attached is not None:
        rows = [row for row in rows if row["document_id"] in attached]

    days: dict[str, list[dict]] = {}
    for row in rows:
        day = _day(row["observed_at"])
        if day is None:
            continue
        days.setdefault(day, []).append(row)

    events: list[dict] = []
    for day, group in days.items():
        events.append(
            _envelope(
                event_id=f"vital:{day}",
                event_type="vital",
                event_date=day,
                title="Vitals recorded",
                subtitle=_vital_subtitle(group),
                verified=all(bool(entry["verified"]) for entry in group),
                link=_link("profile", tab="vitals"),
                meta={
                    "count": len(group),
                    "entries": [
                        {
                            "id": entry["id"],
                            "kind": entry["kind"],
                            "value_num": entry["value_num"],
                            "unit": _text(entry["unit"]),
                            "observed_at": entry["observed_at"],
                            "verified": bool(entry["verified"]),
                        }
                        for entry in group
                    ],
                },
            )
        )
    return events


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------

# Pinned strip order: unresolved conditions first, long-term courses before
# acute ones, then the newest diagnosis first.
_ONGOING_STATUS_RANK = {"active": 0, "remission": 0, "suspected": 0, "resolved": 1}
_ONGOING_FIELDS = (
    "id",
    "name",
    "icd10",
    "course",
    "status",
    "diagnosed_on",
    "resolved_on",
    "notes",
    "verified",
    "tracked_biomarkers",
    "document_count",
    "medication_count",
    "scenario_count",
)


def _ongoing_conditions(conditions: list[dict]) -> list[dict]:
    """The Long-Term Conditions strip — always the member's full condition list,
    independent of every active filter, so toggling the lens keeps it interactive."""
    rows = sorted(conditions, key=lambda row: row["id"], reverse=True)
    rows.sort(key=lambda row: row["diagnosed_on"] or "", reverse=True)
    rows.sort(
        key=lambda row: (
            _ONGOING_STATUS_RANK.get(row["status"], 1),
            0 if row["course"] in ("chronic", "recurrent") else 1,
        )
    )
    return [{field: row[field] for field in _ONGOING_FIELDS} for row in rows]


@router.get("/api/members/{member_id}/timeline")
def get_timeline(
    member_id: str,
    request: Request,
    types: str | None = Query(default=None),
    include_vitals: bool = Query(default=False),
    scenario_id: int | None = Query(default=None),
    condition_id: int | None = Query(default=None),
    year: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
) -> dict:
    """Chronological history for one member.

    ``available_years`` / ``undated_count`` / ``counts_by_type`` describe the
    member's type + episode scope, so the year jump bar stays populated while a
    single ``year`` is selected.

    ``condition_id`` is the Condition Lens: the rail narrows to that condition's
    longitudinal history (the condition itself, its reports, the reports of its
    child episodes, its medications and those episodes). ``ongoing_conditions``
    always lists every condition of the member, filter or not.
    """
    wanted = _parse_types(types, include_vitals)
    year_filter = _parse_year(year)
    lower = _parse_bound(date_from, "date_from")
    upper = _parse_bound(date_to, "date_to")

    conn = _db(request)
    try:
        _require_member(conn, member_id)

        conditions = enrich_conditions(
            conn,
            member_id,
            [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM conditions WHERE member_id = ?", (member_id,)
                ).fetchall()
            ],
        )
        ongoing_conditions = _ongoing_conditions(conditions)

        attached: set[str] | None = None
        if scenario_id is not None:
            owned = conn.execute(
                "SELECT 1 FROM scenarios WHERE id = ? AND member_id = ?",
                (scenario_id, member_id),
            ).fetchone()
            if owned is None:
                # Cross-member episode ids read as absent, never as forbidden.
                raise HTTPException(status_code=404, detail="scenario not found")
            attached = {
                row[0]
                for row in conn.execute(
                    "SELECT document_id FROM scenario_documents WHERE scenario_id = ?",
                    (scenario_id,),
                ).fetchall()
            }

        condition_doc_ids: set[str] | None = None
        if condition_id is not None:
            owned = conn.execute(
                "SELECT 1 FROM conditions WHERE id = ? AND member_id = ?",
                (condition_id, member_id),
            ).fetchone()
            if owned is None:
                raise HTTPException(status_code=404, detail="condition not found")
            condition_doc_ids = condition_document_ids(conn, member_id, condition_id)

        # Document scope: episode lens ∩ condition lens when both are on.
        doc_filter = attached
        if condition_doc_ids is not None:
            doc_filter = (
                condition_doc_ids
                if attached is None
                else attached & condition_doc_ids
            )

        events: list[dict] = []
        if "document" in wanted:
            events += _document_events(conn, member_id, doc_filter)
        if "scenario" in wanted:
            events += _scenario_events(conn, member_id, scenario_id, condition_id)
        if "condition" in wanted:
            events += _condition_events(conditions, attached, condition_id)
        if "medication" in wanted:
            events += _medication_events(
                conn, member_id, attached, condition_id, doc_filter
            )
        if "allergy" in wanted:
            events += _allergy_events(conn, member_id, doc_filter)
        if "vital" in wanted:
            events += _vital_events(conn, member_id, doc_filter)
        if "immunization" in wanted:
            events += _immunization_events(conn, member_id, doc_filter)
    finally:
        conn.close()

    available_years = sorted(
        {
            int(event["event_date"][:4])
            for event in events
            if event["event_date"] and event["event_date"][:4].isdigit()
        },
        reverse=True,
    )
    undated_count = sum(1 for event in events if event["undated"])
    counts_by_type = {name: 0 for name in EVENT_TYPES}
    for event in events:
        counts_by_type[event["event_type"]] += 1

    filtered: list[dict] = []
    for event in events:
        event_date = event["event_date"]
        if year_filter == "undated":
            if not event["undated"]:
                continue
        elif year_filter is not None and (
            event_date is None or event_date[:4] != year_filter
        ):
            continue
        if lower is not None or upper is not None:
            # A bounded range can never contain an undated event.
            if event_date is None:
                continue
            if lower is not None and event_date < lower:
                continue
            if upper is not None and event_date > upper:
                continue
        filtered.append(event)

    dated = [event for event in filtered if not event["undated"]]
    undated = [event for event in filtered if event["undated"]]
    # Stable sorts composed: id DESC → priority → event_date DESC.
    dated.sort(key=lambda event: event["id"], reverse=True)
    dated.sort(key=lambda event: _PRIORITY[event["event_type"]])
    dated.sort(key=lambda event: event["event_date"], reverse=True)
    undated.sort(key=lambda event: (event["title"] or "").lower())
    undated.sort(key=lambda event: event["fallback_date"] or "", reverse=True)

    ordered = dated + undated
    return {
        "member_id": member_id,
        "total": len(ordered),
        "available_years": available_years,
        "undated_count": undated_count,
        "counts_by_type": counts_by_type,
        "ongoing_conditions": ongoing_conditions,
        "events": ordered,
    }
