"""Agentic chat pipeline (Linux Edition): 5 server-bound tools, emergency
pre-check, SSE event stream, and the Overview / 1-Page Brief builders.

SECURITY INVARIANT: the LLM never sees or supplies a member id. ``TOOL_SCHEMAS``
contains no member identifier anywhere (tests enforce this), and every tool
execution is bound server-side to the authenticated request's member. Smuggled
id arguments are structurally ignored — queries always use ``bound_member_id``.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import AsyncIterator

from .calculators import (
    CALCULATOR_NAMES,
    calculate_clinical_score,
    compute_trend_stats,
)
from .db import get_connection, get_member, search_documents_fts
from .guidelines import search_local_guidelines
from .llm_router import strip_thinking_blocks
from .normalizer import compute_visual_bar, get_entry, resolve_canonical_key
from .safety import check_emergency_symptoms
from .vaccines import evaluate_immunization_schedule, parse_antigens

MAX_AGENT_ROUNDS = 4
_HISTORY_TURNS = 10

HAI_DEF_NOTICE = (
    "KinDesk is a 100% local, educational health organizer aligned with HAI-DEF "
    "principles. It helps a household understand its own records and prepare for "
    "clinic visits — it does not diagnose, treat, or provide emergency care. "
    "Always consult a qualified clinician for medical decisions. In an emergency, "
    "call your local emergency number (India 112/108, US/Canada 911, UK 999)."
)

# ---------------------------------------------------------------------------
# Tool schemas — CRITICAL: no member identifier appears anywhere below.
# ---------------------------------------------------------------------------

TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "query_member_records",
            "description": (
                "Read the active family member's own health records from the local vault: "
                "biomarker results, structured medications, allergies, conditions, vitals, "
                "immunizations (vaccination card doses plus their age-aware schedule status), "
                "and documents. Strictly scoped to the active member — no other member's "
                "data is reachable."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "biomarker": {
                        "type": "string",
                        "description": "Optional biomarker filter, e.g. 'HbA1c' or 'TSH'.",
                    },
                    "category": {
                        "type": "string",
                        "enum": [
                            "all",
                            "biomarkers",
                            "medications",
                            "allergies",
                            "conditions",
                            "vitals",
                            "immunizations",
                            "documents",
                        ],
                        "description": "Which record category to read. Defaults to 'all'.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum records per category (default 10, max 50).",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate_clinical_score",
            "description": (
                "Compute a deterministic clinical score with a full equation trace: CKD-EPI "
                "2021 eGFR, non-HDL cholesterol, BMI, anion gap, corrected calcium, mean "
                "arterial pressure, or HOMA-IR. Use this for ALL math; never compute by hand."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "formula_name": {
                        "type": "string",
                        "enum": list(CALCULATOR_NAMES),
                    },
                    "params": {
                        "type": "object",
                        "description": (
                            "Formula parameters, e.g. {'creatinine_mg_dl': 0.84, 'age': 34}. "
                            "For ckd_epi_2021_egfr, omit sex_at_birth/age to use the member's "
                            "own profile (both sex bounds are returned when sex is unknown)."
                        ),
                    },
                },
                "required": ["formula_name", "params"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compute_trend_stats",
            "description": (
                "Deterministic longitudinal math over a biomarker's history: deltas, percent "
                "change, min/max/mean, slope per month, and direction. Pass explicit values "
                "or ask for a stored biomarker by name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "biomarker": {
                        "type": "string",
                        "description": "Stored biomarker name to trend, e.g. 'HbA1c'.",
                    },
                    "values": {
                        "type": "array",
                        "description": "Optional explicit [{date, value}] points.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "date": {"type": "string"},
                                "value": {"type": "number"},
                            },
                            "required": ["date", "value"],
                        },
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_local_guidelines",
            "description": (
                "Search the local offline guideline library (KDIGO, ADA, ACC/AHA, ATA, "
                "Endocrine Society and hematology/hepatology educational summaries). Use for "
                "guideline context; never invent guideline text."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_member_documents",
            "description": (
                "Full-text search across this member's uploaded documents (titles, notes, "
                "summaries, provider names, and extracted PDF/report text) — ideal for "
                "finding discharge instructions, radiology impressions, doctor names, or "
                "medications mentioned in prose. Strictly scoped to the active member."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Words or phrase to look for, e.g. 'discharge instructions'.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum hits to return (1–15, default 5).",
                    },
                },
                "required": ["query"],
            },
        },
    },
]


# ---------------------------------------------------------------------------
# Tool dispatch (strictly bound to one member)
# ---------------------------------------------------------------------------


def _tool_result(
    tool_name: str, started: float, summary: str, data: dict
) -> dict:
    return {
        "tool": tool_name,
        "duration_ms": max(0, int((time.perf_counter() - started) * 1000)),
        "summary": summary,
        "data": data,
    }


def _biomarker_rows(
    conn: sqlite3.Connection, member_id: str, biomarker: str | None, limit: int
) -> list[dict]:
    select = (
        "SELECT b.canonical_key, b.display_name, b.value_num, b.value_text,"
        " b.comparator, b.unit, b.status, b.verified, b.document_id, b.method,"
        " b.ref_low, b.ref_high, b.ref_text,"
        " COALESCE(b.observed_on, d.report_date) AS observed_on"
        " FROM biomarkers b LEFT JOIN documents d ON d.id = b.document_id"
        " WHERE b.member_id = ?"
    )
    order = (
        " ORDER BY COALESCE(b.observed_on, d.report_date) DESC,"
        "          COALESCE(b.sync_uid, b.id) DESC LIMIT ?"
    )
    if biomarker:
        key = resolve_canonical_key(biomarker)
        if key:
            rows = conn.execute(
                select + " AND b.canonical_key = ?" + order,
                (member_id, key, limit),
            ).fetchall()
        else:
            like = f"%{str(biomarker).strip().lower()}%"
            rows = conn.execute(
                select
                + " AND (LOWER(b.canonical_key) LIKE ?"
                "      OR LOWER(b.display_name) LIKE ? OR LOWER(b.raw_name) LIKE ?)"
                + order,
                (member_id, like, like, like, limit),
            ).fetchall()
    else:
        rows = conn.execute(select + order, (member_id, limit)).fetchall()
    return [dict(row) for row in rows]


# Structured clinical profile tables (P4). Newest-first for vitals so "recent"
# reads naturally; medications list active courses first.
_CLINICAL_LIST_SQL = {
    "medications": (
        "SELECT * FROM medications WHERE member_id = ?"
        " ORDER BY active DESC, COALESCE(sync_uid, id) ASC LIMIT ?"
    ),
    "allergies": "SELECT * FROM allergies WHERE member_id = ?"
        " ORDER BY COALESCE(sync_uid, id) ASC LIMIT ?",
    "conditions": "SELECT * FROM conditions WHERE member_id = ?"
        " ORDER BY COALESCE(sync_uid, id) ASC LIMIT ?",
    "vitals": (
        "SELECT * FROM vitals WHERE member_id = ?"
        " ORDER BY observed_at DESC, COALESCE(sync_uid, id) DESC LIMIT ?"
    ),
    "immunizations": (
        "SELECT * FROM immunizations WHERE member_id = ?"
        " ORDER BY COALESCE(administered_on, due_on, created_at) DESC,"
        "          COALESCE(sync_uid, id) DESC LIMIT ?"
    ),
}


def _clinical_rows(conn: sqlite3.Connection, member_id: str, table: str, limit: int) -> list[dict]:
    """Rows of one clinical table for THIS member only (empty before P4 tables exist)."""
    rows = conn.execute(_CLINICAL_LIST_SQL[table], (member_id, limit)).fetchall()
    return [dict(row) for row in rows]


def _all_immunization_rows(conn: sqlite3.Connection, member_id: str) -> list[dict]:
    """Every immunization row of THIS member — the schedule needs the full history."""
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM immunizations WHERE member_id = ?"
            " ORDER BY COALESCE(administered_on, due_on, created_at) DESC,"
            "          COALESCE(sync_uid, id) DESC",
            (member_id,),
        ).fetchall()
    ]


def _immunization_view(row: dict) -> dict:
    """A stored row -> ``antigens`` list + boolean ``verified`` (no raw JSON)."""
    data = dict(row)
    data.pop("antigens_json", None)
    data["antigens"] = parse_antigens(row)
    data["verified"] = bool(data.get("verified"))
    return data


def _vaccination_summary(member: dict, rows: list[dict]) -> dict:
    """Compact age-aware schedule summary (never the full milestone matrix)."""
    status = evaluate_immunization_schedule(member, rows, schedule="iap")
    return {
        "schedule": status["schedule"],
        "schedule_label": status["schedule_label"],
        "age_group": status["age_group"],
        "counts": status["counts"],
        "next_due": status["next_due"],
    }


def _tool_query_records(
    conn: sqlite3.Connection, member: dict, args: dict
) -> dict:
    category = str(args.get("category") or "all").lower()
    try:
        limit = int(args.get("limit") or 10)
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(limit, 50))
    biomarker = args.get("biomarker")

    data: dict = {"member_name": member["name"]}
    former_names = list(member.get("former_names") or [])
    if former_names:
        data["former_names"] = former_names
    counts: dict[str, int] = {}

    if category in ("all", "biomarkers"):
        rows = _biomarker_rows(conn, member["id"], biomarker, limit)
        data["biomarkers"] = rows
        counts["biomarkers"] = len(rows)
    if category in ("all", "medications"):
        # Structured rows win; the legacy free-text list is the fallback.
        data["medications"] = _clinical_rows(
            conn, member["id"], "medications", limit
        ) or list(member.get("medications") or [])[:limit]
        counts["medications"] = len(data["medications"])
    if category in ("all", "allergies"):
        data["allergies"] = _clinical_rows(
            conn, member["id"], "allergies", limit
        ) or list(member.get("allergies") or [])[:limit]
        counts["allergies"] = len(data["allergies"])
    if category in ("all", "conditions"):
        data["conditions"] = _clinical_rows(
            conn, member["id"], "conditions", limit
        ) or list(member.get("conditions") or [])[:limit]
        counts["conditions"] = len(data["conditions"])
    if category in ("all", "vitals"):
        data["vitals"] = _clinical_rows(conn, member["id"], "vitals", limit)
        counts["vitals"] = len(data["vitals"])
    if category in ("all", "immunizations"):
        data["immunizations"] = [
            _immunization_view(row)
            for row in _clinical_rows(conn, member["id"], "immunizations", limit)
        ]
        counts["immunizations"] = len(data["immunizations"])
        # The schedule is scored over the member's whole history, not the page.
        data["vaccination_status"] = _vaccination_summary(
            member, _all_immunization_rows(conn, member["id"])
        )
    if category in ("all", "documents"):
        docs = conn.execute(
            "SELECT id, title, kind, modality, report_date, status, summary"
            " FROM documents WHERE member_id = ?"
            " ORDER BY COALESCE(report_date, date(created_at)) DESC,"
            "          COALESCE(sync_uid, id) DESC LIMIT ?",
            (member["id"], limit),
        ).fetchall()
        data["documents"] = [dict(row) for row in docs]
        counts["documents"] = len(data["documents"])

    summary = (
        f"Read {member['name']}'s records: "
        + ", ".join(f"{count} {key}" for key, count in counts.items() if count)
        if any(counts.values())
        else f"No {category} records found for {member['name']}."
    )
    data["counts"] = counts
    return {"summary": summary, "data": data}


def _tool_calculate(conn: sqlite3.Connection, member: dict, args: dict) -> dict:
    formula = str(args.get("formula_name") or "")
    params = dict(args.get("params") or {})

    if formula == "ckd_epi_2021_egfr":
        # Profile defaults, bound server-side: the LLM never supplies identity.
        # Omitted/empty sex -> member profile (or "unspecified" -> dual bounds).
        if params.get("sex_at_birth") in (None, ""):
            sex = str(member.get("sex_at_birth") or "").strip().lower()
            params["sex_at_birth"] = sex if sex in ("male", "female") else "unspecified"
        if params.get("age") is None:
            birth_year = member.get("birth_year")
            if birth_year:
                params["age"] = date.today().year - int(birth_year)

    try:
        result = calculate_clinical_score(formula, params)
    except ValueError as exc:
        return {"summary": f"Calculator error: {exc}", "data": {"error": str(exc)}}

    if result.get("sex_unspecified"):
        rng = result["result_range"]
        summary = (
            f"eGFR (CKD-EPI 2021, sex unspecified): {rng['low']}–{rng['high']}"
            f" mL/min/1.73m² (female {result['female']['egfr']}"
            f" {result['female']['kdigo_stage']}, male {result['male']['egfr']}"
            f" {result['male']['kdigo_stage']}); confirm sex for a single value."
        )
    else:
        value = result.get("result")
        stage = f" (KDIGO {result['kdigo_stage']})" if result.get("kdigo_stage") else ""
        summary = f"{formula} = {value} {result.get('units', '')}{stage}".strip()
    return {"summary": summary, "data": result}


def _tool_trends(conn: sqlite3.Connection, member: dict, args: dict) -> dict:
    values = args.get("values")
    biomarker = args.get("biomarker")
    try:
        if isinstance(values, list) and values:
            stats = compute_trend_stats(values)
        elif biomarker:
            stats = compute_trend_stats(conn=conn, member_id=member["id"], biomarker=biomarker)
        else:
            return {
                "summary": "compute_trend_stats needs either values or a biomarker name.",
                "data": {"error": "missing values or biomarker"},
            }
    except ValueError as exc:
        return {"summary": f"Trend error: {exc}", "data": {"error": str(exc)}}

    if stats["count"] == 0:
        summary = f"No stored values found for '{biomarker}'."
    else:
        direction = {"up": "rising", "down": "falling", "flat": "stable"}[stats["direction"]]
        summary = (
            f"{biomarker or 'values'}: {stats['count']} points, latest"
            f" {stats['latest_value']} on {stats['latest']}, {direction},"
            f" change {stats['absolute_delta']}"
            + (f" ({stats['relative_pct_change']}%)" if stats["relative_pct_change"] is not None else "")
            + "."
        )
    return {"summary": summary, "data": stats}


def _tool_guidelines(args: dict) -> dict:
    query = str(args.get("query") or "")
    try:
        limit = int(args.get("limit") or 5)
    except (TypeError, ValueError):
        limit = 5
    return {"query": query, "limit": limit}


def dispatch_server_bound_tool(
    tool_name: str, args: dict, *, bound_member_id: str, db_path: Path
) -> dict:
    """Execute one tool strictly scoped to ``bound_member_id``. Any identity
    argument smuggled into ``args`` (including a member id field) is ignored —
    every query uses the bound member only."""
    args = args if isinstance(args, dict) else {}
    started = time.perf_counter()
    conn = get_connection(db_path)
    try:
        member = get_member(conn, bound_member_id)
        if member is None:
            return _tool_result(
                tool_name, started, "Member record unavailable.", {"error": "member not found"}
            )
        if tool_name == "query_member_records":
            outcome = _tool_query_records(conn, member, args)
        elif tool_name == "calculate_clinical_score":
            outcome = _tool_calculate(conn, member, args)
        elif tool_name == "compute_trend_stats":
            outcome = _tool_trends(conn, member, args)
        elif tool_name == "search_local_guidelines":
            # Guideline search is member-independent but still bound/timed.
            query = str(args.get("query") or "")
            try:
                limit = int(args.get("limit") or 5)
            except (TypeError, ValueError):
                limit = 5
            hits = search_local_guidelines(conn, query, limit)
            outcome = {
                "summary": f"Found {len(hits)} guideline entries for '{query}'." if hits
                else f"No guideline entries matched '{query}'.",
                "data": {"query": query, "results": hits},
            }
        elif tool_name == "search_member_documents":
            # Full-text search over THIS member's documents only; the query string
            # is sanitized inside search_documents_fts.
            query = str(args.get("query") or "")
            try:
                limit = int(args.get("limit") or 5)
            except (TypeError, ValueError):
                limit = 5
            hits = search_documents_fts(
                conn, bound_member_id, query, max(1, min(limit, 15))
            )
            outcome = {
                "summary": f"Found {len(hits)} document hits for '{query}'." if hits
                else f"No documents matched '{query}'.",
                "data": {"query": query, "hits": hits},
            }
        else:
            return _tool_result(
                tool_name, started, f"Unknown tool: {tool_name}.", {"error": "unknown tool"}
            )
        return _tool_result(tool_name, started, outcome["summary"], outcome["data"])
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Agentic chat stream
# ---------------------------------------------------------------------------


def _system_prompt(member: dict) -> str:
    name = str(member.get("name") or "the family member").strip() or "the family member"
    first = name.split()[0]
    former = [str(n).strip() for n in (member.get("former_names") or ()) if str(n).strip()]
    former_clause = (
        f" (previously / also known as: {', '.join(repr(n) for n in former)} — "
        "older reports under those names belong to the same person)"
        if former
        else ""
    )
    return (
        "You are KinDesk, a warm and careful family health companion running entirely on "
        "this household's own computer.\n"
        f"You are currently discussing the health records of '{name}'{former_clause}. Every record tool you "
        f"call is strictly bound to {first}'s vault — you cannot see or discuss any other "
        "family member, and you must never pretend to.\n"
        "Tone and framing: warm, plain-language, and strictly non-diagnostic (HAI-DEF "
        "aligned). You help the family understand their own records and prepare for clinic "
        "visits; you never diagnose, prescribe, or give individualized treatment advice. "
        "Encourage clinician contact for anything urgent or uncertain.\n"
        "Accuracy rules: NEVER invent lab values, reference ranges, LOINC codes, or guideline "
        "text. Use query_member_records for anything about this member's records; use "
        "search_member_documents to find phrases inside uploaded reports (discharge "
        "instructions, radiology impressions, doctor names, medications); use "
        "calculate_clinical_score for ALL math (eGFR, BMI, HOMA-IR, ...); use "
        "compute_trend_stats for changes over time; use search_local_guidelines for "
        "guideline context. If a value is not in the records, say so plainly.\n"
        "Emergencies: if symptoms sound urgent or life-threatening, advise seeking immediate "
        "emergency care (local emergency numbers). KinDesk cannot assess emergencies.\n"
        "Format: concise, friendly prose; short lists where helpful; always mention units; "
        "note when a value is outside the lab's reference range without causing alarm."
    )


def _insert_message(
    conn: sqlite3.Connection,
    member_id: str,
    role: str,
    content: str | None,
    *,
    thinking: str | None = None,
    tool_traces_json: str | None = None,
    llm_tier: str | None = None,
) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "INSERT INTO chat_messages (member_id, role, content, thinking,"
        " tool_traces_json, llm_tier, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (member_id, role, content, thinking, tool_traces_json, llm_tier, now),
    )
    conn.commit()
    return {"id": cur.lastrowid}


def _load_history(
    conn: sqlite3.Connection, member_id: str, *, before_id: int | None = None
) -> list[dict]:
    """Last 10 turns for this member only, with prior thinking blocks strictly
    stripped so historical reasoning is never echoed back to the model."""
    sql = "SELECT role, content FROM chat_messages WHERE member_id = ?"
    params: list = [member_id]
    if before_id is not None:
        sql += " AND id < ?"
        params.append(before_id)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(_HISTORY_TURNS)
    rows = conn.execute(sql, tuple(params)).fetchall()
    history: list[dict] = []
    for row in reversed(rows):
        content = strip_thinking_blocks(row["content"] or "")
        if not content:
            continue
        history.append({"role": row["role"], "content": content})
    return history


async def stream_agent_chat(
    member_id: str,
    user_message: str,
    *,
    db_path: Path,
    llm_router,
) -> AsyncIterator[tuple[str, dict]]:
    """Full agentic chat pipeline. Yields (event_type, payload) tuples:
    ``emergency`` (pre-check fired, no LLM call), ``tier``, ``thinking``,
    ``token``, ``tool_call``, ``tool_result``, ``done``, ``error``."""
    conn = get_connection(db_path)
    try:
        member = get_member(conn, member_id)
        if member is None:
            yield ("error", {"message": "member not found"})
            return

        # Step 1: 0 ms deterministic emergency pre-check — BEFORE any LLM call.
        emergency = check_emergency_symptoms(user_message)
        if emergency is not None:
            _insert_message(conn, member_id, "user", user_message)
            assistant_row = _insert_message(
                conn, member_id, "assistant", emergency["message"]
            )
            yield ("emergency", emergency)
            yield ("done", {"emergency": True, "message_id": assistant_row["id"]})
            return

        # Step 2: persist the user message, then load profile + prior turns
        # (strictly this member, thinking blocks stripped, excluding this turn).
        user_row = _insert_message(conn, member_id, "user", user_message)
        history = _load_history(conn, member_id, before_id=user_row["id"])
        messages: list[dict] = [
            {"role": "system", "content": _system_prompt(member)},
            *history,
            {"role": "user", "content": user_message},
        ]

        # Steps 3-4: multi-round agentic tool loop (max MAX_AGENT_ROUNDS).
        all_content: list[str] = []
        all_thinking: list[str] = []
        tool_traces: list[dict] = []
        tier: str | None = None
        model: str | None = None
        try:
            for _round in range(MAX_AGENT_ROUNDS):
                round_content: list[str] = []
                round_tool_calls: list[dict] | None = None
                async for event in llm_router.stream_chat_completion(
                    messages, tools=TOOL_SCHEMAS, enable_thinking=True
                ):
                    etype = event.get("type")
                    if etype == "tier":
                        tier = event.get("tier")
                        model = event.get("model")
                        yield ("tier", {"tier": tier, "model": model})
                    elif etype == "thinking":
                        text = event.get("text", "")
                        all_thinking.append(text)
                        yield ("thinking", {"text": text})
                    elif etype == "token":
                        text = event.get("text", "")
                        round_content.append(text)
                        all_content.append(text)
                        yield ("token", {"text": text})
                    elif etype == "tool_calls":
                        round_tool_calls = event.get("tool_calls") or []
                    # The router's internal "done" is swallowed; we emit our own.
                if not round_tool_calls:
                    break

                # Tool round: append the assistant message with thinking stripped,
                # execute every tool bound to THIS member, feed results back.
                visible = strip_thinking_blocks("".join(round_content))
                # Normalize tool_call ids BEFORE the assistant message is
                # appended, so the persisted tool_calls and the fed-back tool
                # results always agree on call ids.
                base = len(tool_traces)
                for idx, tool_call in enumerate(round_tool_calls):
                    if not tool_call.get("id"):
                        tool_call["id"] = f"call_{base + idx}"
                messages.append(
                    {
                        "role": "assistant",
                        "content": visible or None,
                        "tool_calls": round_tool_calls,
                    }
                )
                for tool_call in round_tool_calls:
                    fn = tool_call.get("function") or {}
                    name = str(fn.get("name") or "")
                    try:
                        tool_args = json.loads(fn.get("arguments") or "{}")
                    except ValueError:
                        tool_args = {}
                    if not isinstance(tool_args, dict):
                        tool_args = {}
                    call_id = tool_call["id"]
                    yield (
                        "tool_call",
                        {"name": name, "arguments": tool_args, "call_id": call_id},
                    )
                    result = dispatch_server_bound_tool(
                        name, tool_args, bound_member_id=member_id, db_path=db_path
                    )
                    yield (
                        "tool_result",
                        {"name": name, "call_id": call_id, "result": result},
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": json.dumps(result, default=str),
                        }
                    )
                    tool_traces.append(
                        {
                            "tool": name,
                            "arguments": tool_args,
                            "call_id": call_id,
                            "summary": result.get("summary"),
                            "duration_ms": result.get("duration_ms"),
                            "equation_trace": (result.get("data") or {}).get(
                                "equation_trace"
                            ),
                        }
                    )
            else:
                # MAX_AGENT_ROUNDS exhausted with tool calls still pending:
                # one final tools=None synthesis call so the assistant reply
                # is never left empty.
                async for event in llm_router.stream_chat_completion(
                    messages, tools=None, enable_thinking=True
                ):
                    etype = event.get("type")
                    if etype == "tier":
                        tier = event.get("tier")
                        model = event.get("model")
                        yield ("tier", {"tier": tier, "model": model})
                    elif etype == "thinking":
                        text = event.get("text", "")
                        all_thinking.append(text)
                        yield ("thinking", {"text": text})
                    elif etype == "token":
                        text = event.get("text", "")
                        all_content.append(text)
                        yield ("token", {"text": text})
        except Exception as exc:  # router failure: surface, keep history usable
            yield ("error", {"message": f"LLM stream failed: {exc}"})
            return

        # Step 5: persist the assistant message and close the stream.
        final_content = strip_thinking_blocks("".join(all_content))
        thinking_text = "".join(all_thinking)
        assistant_row = _insert_message(
            conn,
            member_id,
            "assistant",
            final_content,
            thinking=thinking_text or None,
            tool_traces_json=json.dumps(tool_traces) if tool_traces else None,
            llm_tier=tier,
        )
        yield (
            "done",
            {
                "message_id": assistant_row["id"],
                "tier": tier,
                "model": model,
                "tool_traces": tool_traces,
                "thinking": thinking_text,
            },
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Overview / Brief builders
# ---------------------------------------------------------------------------

_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)

KEY_MARKER_PRIORITY = (
    "hba1c",
    "tsh",
    "vitamin_d",
    "ldl_cholesterol",
    "glucose_fasting",
    "creatinine",
    "hemoglobin",
)

_STATUS_LABELS = {
    "normal": "Within lab range",
    "high": "Above lab range",
    "low": "Below lab range",
}


def _fmt_num(value: float) -> str:
    return f"{value:g}"


def _month_name(date_str: str | None) -> str | None:
    parsed = _parse_iso_date(date_str)
    return _MONTH_NAMES[parsed.month - 1] if parsed else None


def _parse_iso_date(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).date()
    except ValueError:
        return None


def _delta_text(
    previous: float | None, latest: float | None, unit: str | None, previous_date
) -> str | None:
    if previous is None or latest is None:
        return None
    delta = latest - previous
    if not unit:
        unit_suffix = ""
    elif unit == "%":
        unit_suffix = "%"  # "6.4%" not "6.4 %"
    else:
        unit_suffix = f" {unit}"
    if abs(delta) < 1e-9:
        return f"Unchanged from {_fmt_num(previous)}{unit_suffix}"
    direction = "Up" if delta > 0 else "Down"
    month = _month_name(previous_date)
    if month:
        return f"{direction} from {_fmt_num(previous)}{unit_suffix} in {month}"
    return f"{direction} from {_fmt_num(previous)}{unit_suffix}"


def _group_biomarkers(conn: sqlite3.Connection, member_id: str) -> list[dict]:
    """All biomarker rows for the member, grouped per distinct marker in
    chronological order (dated rows last). Trend points are numeric-only and
    deduplicated per (document, effective date); text-only rows still update
    the group's latest row so value_text/comparator survive on it."""
    rows = conn.execute(
        "SELECT b.*, COALESCE(b.observed_on, d.report_date) AS effective_date"
        " FROM biomarkers b"
        " LEFT JOIN documents d ON d.id = b.document_id"
        " WHERE b.member_id = ?"
        " ORDER BY (COALESCE(b.observed_on, d.report_date) IS NOT NULL),"
        "          COALESCE(b.observed_on, d.report_date), COALESCE(b.sync_uid, b.id)",
        (member_id,),
    ).fetchall()
    groups: dict[str, dict] = {}
    for row in rows:
        row_dict = dict(row)
        eff_date = row_dict.pop("effective_date", None) or row_dict.get("observed_on")
        row_dict["observed_on"] = eff_date
        key = (
            row_dict["canonical_key"]
            or str(row_dict["display_name"] or "").lower()
            or f"row-{row_dict['id']}"
        )
        group = groups.setdefault(
            key,
            {
                "canonical_key": row_dict["canonical_key"],
                "display_name": row_dict["display_name"] or row_dict["canonical_key"] or "Unknown marker",
                "points": [],
                "point_idx": {},
                "latest": row_dict,
                "unit": row_dict["unit"],
            },
        )
        doc_id = row_dict.get("document_id")
        if row_dict["value_num"] is not None:
            # Dedupe per (document, date): one trend point per distinct date
            # within a document; rows without a document id are each their
            # own point. Non-numeric rows never become trend points.
            dedup = (doc_id, eff_date) if doc_id is not None else (row_dict["id"],)
            if dedup in group["point_idx"]:
                group["points"][group["point_idx"][dedup]] = {
                    "date": eff_date,
                    "value": row_dict["value_num"],
                }
            else:
                group["point_idx"][dedup] = len(group["points"])
                group["points"].append(
                    {"date": eff_date, "value": row_dict["value_num"]}
                )
        group["latest"] = row_dict
        group["unit"] = row_dict["unit"]
    for g in groups.values():
        g.pop("point_idx", None)
    return list(groups.values())


def _marker_view(group: dict) -> dict:
    points = group["points"]
    latest_row = group["latest"]
    latest_value = points[-1]["value"] if points else latest_row.get("value_num")
    latest_date = points[-1]["date"] if points else latest_row.get("observed_on")
    previous_value = None
    previous_date = None
    if len(points) >= 2 and latest_date is not None and points[-2]["date"] is not None:
        # Never compare across a date gap in either direction: an undated
        # point cannot anchor a delta against a dated one.
        previous_value = points[-2]["value"]
        previous_date = points[-2]["date"]
    entry = get_entry(group["canonical_key"]) if group["canonical_key"] else None
    status = latest_row["status"]
    return {
        "canonical_key": group["canonical_key"],
        "display_name": group["display_name"],
        "unit": group["unit"],
        "latest_value": latest_value,
        "latest_value_text": latest_row.get("value_text"),
        "comparator": latest_row.get("comparator"),
        "latest_date": latest_date,
        "previous_value": previous_value,
        "previous_date": previous_date,
        "delta_text": _delta_text(previous_value, latest_value, group["unit"], previous_date),
        "sparkline": [
            {"date": p["date"], "value": p["value"]} for p in points
        ][-8:],
        "visual_bar": compute_visual_bar(
            entry, latest_value, latest_row["ref_low"], latest_row["ref_high"]
        ),
        "status": status,
        "status_label": _STATUS_LABELS.get(status, "Not standardized"),
    }


def _select_key_markers(groups: list[dict]) -> list[dict]:
    by_key = {g["canonical_key"]: g for g in groups if g["canonical_key"]}
    ordered = [by_key[key] for key in KEY_MARKER_PRIORITY if key in by_key]
    rest = [
        g
        for g in groups
        if not g["canonical_key"] or g["canonical_key"] not in KEY_MARKER_PRIORITY
    ]
    rest.sort(key=lambda g: str(g["latest"]["observed_on"] or ""), reverse=True)
    selected = (ordered + rest)[:6]
    return [_marker_view(g) for g in selected]


def _hero_headline(first_name: str, groups: list[dict]) -> str:
    if not groups:
        return f"{first_name}'s local health vault is ready."
    by_key = {g["canonical_key"]: g for g in groups if g["canonical_key"]}

    def shift_pct(group: dict) -> float | None:
        points = group["points"]
        if len(points) < 2:
            return None
        prev, latest = points[-2]["value"], points[-1]["value"]
        if prev is None or latest is None or prev == 0:
            return None
        return (latest - prev) / abs(prev) * 100

    for key in KEY_MARKER_PRIORITY:
        group = by_key.get(key)
        if group is None:
            continue
        pct = shift_pct(group)
        if pct is not None and abs(pct) >= 2:
            direction = "down" if pct < 0 else "up"
            return f"{first_name}'s {group['display_name']} is trending {direction} steadily."

    best_group, best_pct = None, None
    for group in groups:
        pct = shift_pct(group)
        if pct is not None and (best_pct is None or abs(pct) > abs(best_pct)):
            best_group, best_pct = group, pct
    if best_group is not None and best_pct is not None and abs(best_pct) >= 2:
        direction = "down" if best_pct < 0 else "up"
        return f"{first_name}'s {best_group['display_name']} is trending {direction} steadily."

    for key in KEY_MARKER_PRIORITY:
        group = by_key.get(key)
        if group is not None and group["latest"]["status"] in ("high", "low"):
            side = "above" if group["latest"]["status"] == "high" else "below"
            return (
                f"{first_name}'s {group['display_name']} is {side} the lab range —"
                " a good topic for the next visit."
            )
    return f"{first_name}'s results are in hand — everything looks steady."


def _doctor_questions(member: dict, key_markers: list[dict]) -> list[str]:
    questions: list[str] = []
    for marker in key_markers:
        if marker["status"] in ("high", "low") and marker["latest_value"] is not None:
            side = "above" if marker["status"] == "high" else "below"
            questions.append(
                f"What does my {marker['display_name']} being {side} the lab range mean —"
                " does it need treatment or just retesting?"
            )
    for marker in key_markers:
        prev, latest = marker["previous_value"], marker["latest_value"]
        if prev is not None and latest is not None and prev != 0:
            pct = (latest - prev) / abs(prev) * 100
            if abs(pct) >= 10:
                unit = marker["unit"]
                unit = f" {unit}" if unit and unit != "%" else (unit or "")
                questions.append(
                    f"My {marker['display_name']} changed from"
                    f" {_fmt_num(prev)}{unit} to {_fmt_num(latest)}{unit} —"
                    " is that change expected?"
                )
    for medication in list(member.get("medications") or [])[:2]:
        questions.append(
            f"Is my {medication} still the right dose? Any interactions or"
            " side effects to watch for?"
        )
    for extra in (
        "Are there any screenings, vaccinations, or follow-ups I'm due for?",
        "Is there anything in my recent results that needs a closer look?",
    ):
        if len(questions) >= 3:
            break
        questions.append(extra)
    return questions[:5]


def _recent_documents(conn: sqlite3.Connection, member_id: str, limit: int = 6) -> list[dict]:
    rows = conn.execute(
        "SELECT d.id, d.title, d.kind, d.modality, d.report_date,"
        " d.status, d.summary, d.created_at,"
        " (SELECT COUNT(*) FROM biomarkers b WHERE b.document_id = d.id)"
        " AS biomarker_count"
        " FROM documents d WHERE d.member_id = ?"
        " ORDER BY COALESCE(d.report_date, date(d.created_at)) DESC,"
        "          COALESCE(d.sync_uid, d.id) DESC LIMIT ?",
        (member_id, limit),
    ).fetchall()
    return [dict(row) for row in rows]


def _member_age(member: dict) -> int | None:
    """Age in whole years: exact date_of_birth when recorded, else birth_year."""
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", str(member.get("date_of_birth") or "").strip())
    if match:
        try:
            born = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            born = None
        if born is not None:
            today = date.today()
            return today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    if member.get("birth_year"):
        return date.today().year - int(member["birth_year"])
    return None


def build_member_overview(conn: sqlite3.Connection, member_id: str) -> dict:
    """Hero headline + key range-bar marker cards + recent documents +
    auto-prepped doctor questions + latest report label."""
    member = get_member(conn, member_id)
    if member is None:
        raise ValueError("member not found")
    groups = _group_biomarkers(conn, member_id)
    key_markers = _select_key_markers(groups)
    documents = _recent_documents(conn, member_id, limit=6)
    name = str(member.get("name") or "").strip()
    first_name = name.split()[0] if name else "This member"
    age = _member_age(member)
    latest_label = None
    if documents:
        latest = documents[0]
        latest_label = latest["title"] or "Untitled report"
        if latest.get("report_date"):
            latest_label = f"{latest_label} — {latest['report_date']}"
    return {
        "member": {
            "id": member["id"],
            "name": member["name"],
            "relationship": member.get("relationship"),
            "age": age,
            "sex_at_birth": member.get("sex_at_birth"),
            "avatar_color": member.get("avatar_color"),
        },
        "hero_headline": _hero_headline(first_name, groups),
        "key_markers": key_markers,
        "recent_documents": documents,
        "doctor_questions": _doctor_questions(member, key_markers),
        "latest_report_label": latest_label,
    }


def build_member_brief(conn: sqlite3.Connection, member_id: str) -> dict:
    """Complete payload for the printable 1-Page Doctor Visit Brief."""
    member = get_member(conn, member_id)
    if member is None:
        raise ValueError("member not found")
    groups = _group_biomarkers(conn, member_id)
    marker_trends = [_marker_view(g) for g in groups]
    key_markers = _select_key_markers(groups)
    age = _member_age(member)

    medications_structured = [
        {
            "id": row["id"],
            "name": row["name"],
            "dose": row["dose"],
            "frequency": row["frequency"],
            "indication": row["indication"],
            "active": row["active"],
            "verified": row["verified"],
        }
        for row in _clinical_rows(conn, member_id, "medications", 50)
    ]
    allergies_structured = [
        {
            "id": row["id"],
            "substance": row["substance"],
            "reaction": row["reaction"],
            "severity": row["severity"],
        }
        for row in _clinical_rows(conn, member_id, "allergies", 50)
    ]
    conditions_structured = [
        {
            "id": row["id"],
            "name": row["name"],
            "icd10": row["icd10"],
            "status": row["status"],
            "verified": row["verified"],
        }
        for row in _clinical_rows(conn, member_id, "conditions", 50)
    ]
    vitals = [
        {
            "id": row["id"],
            "kind": row["kind"],
            "value_num": row["value_num"],
            "unit": row["unit"],
            "observed_at": row["observed_at"],
        }
        for row in _clinical_rows(conn, member_id, "vitals", 12)
    ]
    all_immunizations = _all_immunization_rows(conn, member_id)
    immunizations = [
        _immunization_view(row) for row in all_immunizations if row["verified"]
    ][:50]
    vaccination_status = _vaccination_summary(member, all_immunizations)

    reports: list[dict] = []
    for doc in _recent_documents(conn, member_id, limit=6):
        structured_notes = None
        raw_notes = conn.execute(
            "SELECT structured_notes_json, reasoning_trace FROM documents WHERE id = ?",
            (doc["id"],),
        ).fetchone()
        if raw_notes and raw_notes["structured_notes_json"]:
            try:
                structured_notes = json.loads(raw_notes["structured_notes_json"])
            except ValueError:
                structured_notes = None
        entry = dict(doc)
        entry["structured_notes"] = structured_notes
        entry["reasoning_trace"] = raw_notes["reasoning_trace"] if raw_notes else None
        reports.append(entry)

    return {
        "member": {
            "name": member["name"],
            "former_names": list(member.get("former_names") or []),
            "relationship": member.get("relationship"),
            "age": age,
            "sex_at_birth": member.get("sex_at_birth"),
            "blood_group": member.get("blood_group"),
            "date_of_birth": member.get("date_of_birth"),
        },
        "generated_date": date.today().isoformat(),
        # Legacy free-text lists stay populated for existing consumers; they fall
        # back to the structured rows when the household never typed any.
        "active_medications": list(member.get("medications") or [])
        or [row["name"] for row in medications_structured if row["active"]],
        "allergies": list(member.get("allergies") or [])
        or [row["substance"] for row in allergies_structured],
        "conditions": list(member.get("conditions") or [])
        or [row["name"] for row in conditions_structured],
        "medications_structured": medications_structured,
        "allergies_structured": allergies_structured,
        "conditions_structured": conditions_structured,
        "vitals": vitals,
        "immunizations": immunizations,
        "vaccination_status": vaccination_status,
        "biomarker_trends": marker_trends,
        "recent_imaging_and_reports": reports,
        "questions_to_discuss": _doctor_questions(member, key_markers),
        "hai_def_notice": HAI_DEF_NOTICE,
    }
