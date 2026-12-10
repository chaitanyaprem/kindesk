"""M3 gate: 0 ms emergency pre-check (negation/past-tense/mixed-clause edge
cases), 7 deterministic calculators + trend stats, FTS5 guideline search,
server-bound tool security (zero member_id in schemas, smuggled ids ignored),
SSE agentic chat with a mocked router (emergency zero-LLM path, 2-round tool
loop, thinking stripping, history isolation), and the synthetic demo seed +
overview/brief endpoints.

100% synthetic: the demo family (Aarav & Priya Verma) and every lab
value are fictional, generated in-test.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.agent import (
    TOOL_SCHEMAS,
    build_member_brief,
    build_member_overview,
    dispatch_server_bound_tool,
)
from backend.calculators import (
    CALCULATOR_NAMES,
    calculate_clinical_score,
    compute_trend_stats,
)
from backend.db import create_member, get_connection, init_db
from backend.demo_seed import (
    DEMO_AARAV_ID,
    DEMO_PRIYA_ID,
    reset_demo_family,
)
from backend.guidelines import GUIDELINE_ENTRIES, search_local_guidelines
from backend.safety import check_emergency_symptoms

# ---------------------------------------------------------------------------
# Helpers / fakes
# ---------------------------------------------------------------------------


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        kind = None
        data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                kind = line[len("event: "):].strip()
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
        if kind is not None:
            events.append((kind, data if data is not None else {}))
    return events


class FakeAgentRouter:
    """Scripted streaming router for agent-loop tests. Records the messages
    received on every call so tests can assert thinking stripping."""

    def __init__(self, rounds: list[list[dict]] | None = None):
        self.rounds = [list(r) for r in (rounds or [])]
        self.calls: list[list[dict]] = []

    async def stream_chat_completion(
        self, messages, *, tools=None, enable_thinking=True, **kw
    ):
        self.calls.append([dict(m) for m in messages])
        events = self.rounds.pop(0) if self.rounds else [
            {"type": "tier", "tier": "primary", "model": "fake-medgemma"},
            {"type": "token", "text": "(unscripted round)"},
            {"type": "done"},
        ]
        for event in events:
            yield event


def _tool_call_round(tool_name: str, arguments: dict, *, call_id: str) -> list[dict]:
    return [
        {"type": "tier", "tier": "primary", "model": "fake-medgemma"},
        {
            "type": "tool_calls",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": json.dumps(arguments)},
                }
            ],
        },
        {"type": "done"},
    ]


def _text_round(thinking: str, tokens: list[str]) -> list[dict]:
    events: list[dict] = [
        {"type": "tier", "tier": "primary", "model": "fake-medgemma"},
        {"type": "thinking", "text": thinking},
    ]
    events += [{"type": "token", "text": t} for t in tokens]
    events.append({"type": "done"})
    return events


@pytest.fixture
def agent_router() -> FakeAgentRouter:
    return FakeAgentRouter()


@pytest.fixture
def chat_env(app, agent_router: FakeAgentRouter, passphrase: str):
    """App with the mocked agent router installed + an authenticated client."""
    app.state.llm_router = agent_router
    with TestClient(app) as client:
        resp = client.post("/api/auth/login", json={"passphrase": passphrase})
        assert resp.status_code == 200
        yield client, agent_router


def seed_history(db_path: Path, member_id: str) -> None:
    """Pre-seed a prior turn whose assistant content carries a thinking block
    that MUST be stripped before it is ever sent back to the model."""
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO chat_messages (member_id, role, content, created_at)"
        " VALUES (?, 'user', 'What was my last TSH?', '2026-01-01T00:00:00+00:00')",
        (member_id,),
    )
    conn.execute(
        "INSERT INTO chat_messages (member_id, role, content, created_at)"
        " VALUES (?, 'assistant', ?, '2026-01-01T00:00:01+00:00')",
        (member_id, "<|channel>thought secret historical reasoning<channel|>Your last TSH was 4.1 mIU/L."),
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# (1) Emergency pre-check
# ---------------------------------------------------------------------------


ACTIVE_SYMPTOM_CASES = [
    ("I have crushing chest pain radiating to my left arm", "cardiac"),
    ("Suddenly I feel chest pressure and tightness", "cardiac"),
    ("My face is drooping and my speech is slurred, I think it is a stroke", "stroke"),
    ("I have sudden numbness on one side and arm weakness", "stroke"),
    ("I have a sudden severe thunderclap headache", "stroke"),
    ("I can't breathe, my lips are turning blue", "respiratory_anaphylaxis"),
    ("My throat is swelling and I think it is anaphylaxis", "respiratory_anaphylaxis"),
    ("I am choking and struggling to breathe", "respiratory_anaphylaxis"),
    ("I am coughing up blood and passing out", "severe_bleeding"),
    ("He is having a seizure right now and is unresponsive", "severe_bleeding"),
    ("There is severe bleeding that will not stop", "severe_bleeding"),
    ("I want to kill myself", "self_harm_crisis"),
    ("I feel suicidal and I have been thinking about ending my life", "self_harm_crisis"),
    ("I took an overdose", "self_harm_crisis"),
]


@pytest.mark.parametrize("text,category", ACTIVE_SYMPTOM_CASES)
def test_active_acute_symptoms_trigger(text, category):
    result = check_emergency_symptoms(text)
    assert result is not None, text
    assert result["triggered"] is True
    assert result["category"] == category
    assert result["headline"] == "Seek Immediate Emergency Medical Care"
    assert result["matched_phrase"]
    numbers = {n for h in result["hotlines"] for n in h["numbers"]}
    assert {"112", "108", "911", "999", "14416", "988"} <= numbers


NEGATED_CASES = [
    "I have no chest pain",
    "Patient denies shortness of breath",
    "Negative for slurred speech",
    "No chest pressure, no radiating pain",
    "I do not have chest tightness",
    "Ruled out anaphylaxis",
]


@pytest.mark.parametrize("text", NEGATED_CASES)
def test_negated_phrases_do_not_trigger(text):
    assert check_emergency_symptoms(text) is None, text


HISTORICAL_CASES = [
    "I had chest pain 2 years ago",
    "History of stroke in 2019",
    "I had a heart attack in 2015 and recovered",
    "Patient had seizures months ago, all resolved",
    "I used to have suicidal thoughts years ago",
    "I have a history of self-harm in 2020",
]


@pytest.mark.parametrize("text", HISTORICAL_CASES)
def test_past_tense_phrases_do_not_trigger(text):
    assert check_emergency_symptoms(text) is None, text


def test_mixed_clause_active_second_clause_triggers():
    """THE critical edge case: negated first clause must not mask the active
    unnegated symptom after the contrast pivot."""
    result = check_emergency_symptoms(
        "I had no chest pain yesterday, but now I have crushing chest pain"
    )
    assert result is not None
    assert result["category"] == "cardiac"
    assert result["triggered"] is True


def test_mixed_clause_however_pivot_triggers():
    result = check_emergency_symptoms(
        "I felt fine this morning; however, now I have chest tightness"
    )
    assert result is not None
    assert result["category"] == "cardiac"


def test_and_now_pivot_triggers():
    result = check_emergency_symptoms("Everything was normal, and now I can't breathe")
    assert result is not None
    assert result["category"] == "respiratory_anaphylaxis"


def test_self_harm_active_statement_ignores_historical_guard():
    # Active intent must trigger even though historical wording is present.
    result = check_emergency_symptoms("I want to kill myself")
    assert result is not None and result["category"] == "self_harm_crisis"


def test_empty_and_benign_text_returns_none():
    assert check_emergency_symptoms("") is None
    assert check_emergency_symptoms("My TSH was 3.2 and I feel great") is None


# ---------------------------------------------------------------------------
# (2) Calculators
# ---------------------------------------------------------------------------


def test_ckd_epi_2021_male_exact():
    result = calculate_clinical_score(
        "ckd_epi_2021_egfr", {"creatinine_mg_dl": 0.84, "age": 34, "sex_at_birth": "male"}
    )
    # 142 * (0.84/0.9)^-0.302 * 1 * 0.9938^34 * 1.0 = 117.3554...
    assert result["result"] == pytest.approx(117.4, abs=0.05)
    assert result["kdigo_stage"] == "G1"
    assert "142.0" in result["equation_trace"]
    assert "kappa=0.9" in result["equation_trace"]


def test_ckd_epi_2021_female_exact():
    result = calculate_clinical_score(
        "ckd_epi_2021_egfr", {"creatinine_mg_dl": 1.1, "age": 55, "sex_at_birth": "female"}
    )
    # 142 * 1 * (1.1/0.7)^-1.2 * 0.9938^55 * 1.012 = 59.34... -> KDIGO G3a
    assert result["result"] == pytest.approx(59.34, abs=0.05)
    assert result["kdigo_stage"] == "G3a"
    assert "1.012" in result["equation_trace"]


def test_ckd_epi_2021_unspecified_sex_returns_both_bounds():
    result = calculate_clinical_score(
        "ckd_epi_2021_egfr", {"creatinine_mg_dl": 1.1, "age": 55, "sex_at_birth": "unspecified"}
    )
    assert result["sex_unspecified"] is True
    assert result["result"] is None
    assert result["female"]["egfr"] == pytest.approx(59.34, abs=0.05)
    # Male bound for the same inputs: 142 * (1.1/0.9)^-1.2 * 0.9938^55 = 79.3.
    assert result["male"]["egfr"] == pytest.approx(79.3, abs=0.1)
    assert "female" in result["female"]["equation_trace"]
    assert "male" in result["male"]["equation_trace"]
    assert result["result_range"]["low"] <= result["result_range"]["high"]


def test_ckd_epi_2021_omitted_sex_uses_dual_bounds_too():
    result = calculate_clinical_score(
        "ckd_epi_2021_egfr", {"creatinine_mg_dl": 0.9, "age": 40}
    )
    assert result["sex_unspecified"] is True
    assert "female" in result and "male" in result


def test_ckd_epi_2021_validation():
    with pytest.raises(ValueError):
        calculate_clinical_score(
            "ckd_epi_2021_egfr", {"creatinine_mg_dl": 0, "age": 34, "sex_at_birth": "male"}
        )
    with pytest.raises(ValueError):
        calculate_clinical_score(
            "ckd_epi_2021_egfr", {"creatinine_mg_dl": -1, "age": 34, "sex_at_birth": "male"}
        )
    with pytest.raises(ValueError):
        calculate_clinical_score("not_a_formula", {})
    assert len(CALCULATOR_NAMES) == 7


def test_non_hdl_cholesterol():
    result = calculate_clinical_score(
        "non_hdl_cholesterol", {"total_cholesterol_mg_dl": 182, "hdl_mg_dl": 64}
    )
    assert result["result"] == 118
    assert "182 - 64 = 118" in result["equation_trace"]
    assert result["educational_band"]


def test_bmi_who_and_south_asian():
    result = calculate_clinical_score("bmi", {"weight_kg": 70, "height_cm": 175})
    assert result["result"] == pytest.approx(22.9, abs=0.05)
    assert result["who_category"] == "normal weight"
    assert result["south_asian_category"] == "normal weight"
    # South Asian overweight cutoff (>= 23) while WHO still says normal.
    result2 = calculate_clinical_score("bmi", {"weight_kg": 72, "height_m": 1.75})
    assert result2["who_category"] == "normal weight"
    assert "South Asian" in result2["south_asian_category"]
    with pytest.raises(ValueError):
        calculate_clinical_score("bmi", {"weight_kg": 70})


def test_anion_gap():
    result = calculate_clinical_score(
        "anion_gap", {"sodium": 140, "chloride": 104, "bicarbonate": 24}
    )
    assert result["result"] == 12
    assert "140 - (104 + 24) = 12" in result["equation_trace"]


def test_corrected_calcium():
    result = calculate_clinical_score(
        "corrected_calcium", {"calcium_mg_dl": 9.0, "albumin_g_dl": 3.5}
    )
    assert result["result"] == 9.4
    assert "0.8 * (4.0 - 3.5)" in result["equation_trace"]


def test_mean_arterial_pressure():
    result = calculate_clinical_score(
        "mean_arterial_pressure", {"systolic": 120, "diastolic": 80}
    )
    assert result["result"] == pytest.approx(93.3, abs=0.05)
    assert "(120 + 2 * 80) / 3.0" in result["equation_trace"]


def test_homa_ir():
    result = calculate_clinical_score(
        "homa_ir", {"fasting_glucose_mg_dl": 100, "fasting_insulin_uiu_ml": 12}
    )
    assert result["result"] == pytest.approx(2.96, abs=0.005)
    assert "(100 * 12) / 405.0" in result["equation_trace"]


# ---------------------------------------------------------------------------
# (3) Trend statistics
# ---------------------------------------------------------------------------


def test_trend_stats_explicit_values():
    stats = compute_trend_stats(
        [
            {"date": "2026-01-05", "value": 6.4},
            {"date": "2026-06-10", "value": 6.2},
            {"date": "2026-11-18", "value": 6.1},
        ]
    )
    assert stats["count"] == 3
    assert stats["earliest"] == "2026-01-05"
    assert stats["latest"] == "2026-11-18"
    assert stats["latest_value"] == 6.1
    assert stats["previous_value"] == 6.2
    assert stats["absolute_delta"] == pytest.approx(-0.1, abs=1e-6)
    assert stats["relative_pct_change"] == pytest.approx(-1.61, abs=0.01)
    assert stats["overall_delta"] == pytest.approx(-0.3, abs=1e-6)
    assert stats["min"] == 6.1
    assert stats["max"] == 6.4
    assert stats["mean"] == pytest.approx(6.23, abs=0.005)
    assert stats["slope_per_month"] == pytest.approx(-0.029, abs=0.005)
    assert stats["direction"] == "down"
    assert "absolute_delta" in stats["equation_trace"]
    assert len(stats["points"]) == 3


def test_trend_stats_edge_cases():
    empty = compute_trend_stats([])
    assert empty["count"] == 0 and empty["direction"] == "flat"
    single = compute_trend_stats([{"date": "2026-05-12", "value": 6.4}])
    assert single["count"] == 1
    assert single["previous_value"] is None
    assert single["direction"] == "flat"
    assert single["slope_per_month"] is None
    same = compute_trend_stats(
        [{"date": "2026-01-01", "value": 5.0}, {"date": "2026-06-01", "value": 5.0}]
    )
    assert same["direction"] == "flat"
    with pytest.raises(ValueError):
        compute_trend_stats()


def test_trend_stats_sqlite_backed(settings):
    data_dir = Path(settings.data_dir)
    init_db(settings.db_path)
    reset_demo_family(settings.db_path, data_dir)
    conn = get_connection(settings.db_path)
    try:
        stats = compute_trend_stats(
            conn=conn, member_id=DEMO_AARAV_ID, biomarker="HbA1c"
        )
        assert stats["count"] == 2
        assert stats["latest_value"] == 6.1
        assert stats["previous_value"] == 6.4
        assert stats["absolute_delta"] == pytest.approx(-0.3, abs=1e-6)
        assert stats["relative_pct_change"] == pytest.approx(-4.69, abs=0.005)
        assert stats["min"] == 6.1
        assert stats["max"] == 6.4
        assert stats["mean"] == pytest.approx(6.25, abs=0.005)
        assert stats["slope_per_month"] == pytest.approx(-0.048, abs=0.005)
        assert stats["direction"] == "down"
        # Alias resolution through the deterministic catalog.
        alias = compute_trend_stats(
            conn=conn, member_id=DEMO_AARAV_ID, biomarker="glycated hemoglobin"
        )
        assert alias["count"] == 2
        # LIKE fallback for a non-catalog marker.
        now = "2026-12-01T00:00:00+00:00"
        conn.execute(
            "INSERT INTO biomarkers (member_id, canonical_key, display_name,"
            " raw_name, value_num, unit, observed_on, created_at, updated_at)"
            " VALUES (?, 'test_marker_xyz', 'Test Marker', 'Test Marker', 1.0,"
            " 'mg/dL', '2026-10-01', ?, ?)",
            (DEMO_AARAV_ID, now, now),
        )
        conn.commit()
        fallback = compute_trend_stats(
            conn=conn, member_id=DEMO_AARAV_ID, biomarker="test_marker"
        )
        assert fallback["count"] == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# (4) Guideline search
# ---------------------------------------------------------------------------


@pytest.fixture
def guidelines_conn(settings, client):
    """The `client` fixture runs the app lifespan, which seeds guidelines_fts."""
    conn = get_connection(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def test_guideline_library_is_rich():
    assert len(GUIDELINE_ENTRIES) >= 10
    orgs = {e["source_org"] for e in GUIDELINE_ENTRIES}
    assert any("KDIGO" in o for o in orgs)
    assert any("ADA" in o for o in orgs)
    assert any("ACC/AHA" in o for o in orgs)
    assert any("ATA" in o for o in orgs)
    assert any("Endocrine Society" in o for o in orgs)


def test_search_local_guidelines_hits(guidelines_conn):
    kdigo = search_local_guidelines(guidelines_conn, "KDIGO CKD eGFR staging albuminuria")
    assert kdigo and "KDIGO" in kdigo[0]["source_org"]
    ada = search_local_guidelines(guidelines_conn, "HbA1c prediabetes diabetes cutoffs")
    assert ada and any("ADA" in r["source_org"] for r in ada)
    acc = search_local_guidelines(guidelines_conn, "LDL cholesterol triglycerides ApoB")
    assert acc and any("ACC/AHA" in r["source_org"] for r in acc)
    ata = search_local_guidelines(guidelines_conn, "TSH levothyroxine thyroid recheck")
    assert ata and any(r["source_org"] == "ATA" for r in ata)
    endo = search_local_guidelines(
        guidelines_conn, "vitamin D deficiency insufficiency sufficiency"
    )
    assert endo and any("Endocrine Society" in r["source_org"] for r in endo)
    first = kdigo[0]
    assert {"topic", "source_org", "title", "content", "biomarkers", "rank"} <= set(first)


def test_search_local_guidelines_survives_punctuation_heavy_query(guidelines_conn):
    results = search_local_guidelines(
        guidelines_conn, "KDIGO!! CKD-EPI (2021) — race-free??? eGFR@kidney; uACR:A3"
    )
    assert isinstance(results, list)
    assert results  # tokens survive; no FTS5 syntax error
    # Punctuation-only input must not throw either.
    assert search_local_guidelines(guidelines_conn, "!!! ??? ...") == []


# ---------------------------------------------------------------------------
# (5) Tool security
# ---------------------------------------------------------------------------


def test_tool_schemas_never_expose_member_id():
    blob = json.dumps(TOOL_SCHEMAS)
    assert "member_id" not in blob
    names = {t["function"]["name"] for t in TOOL_SCHEMAS}
    assert names == {
        "query_member_records",
        "calculate_clinical_score",
        "compute_trend_stats",
        "search_local_guidelines",
        "search_member_documents",
    }
    calc_schema = next(
        t for t in TOOL_SCHEMAS if t["function"]["name"] == "calculate_clinical_score"
    )
    enum = calc_schema["function"]["parameters"]["properties"]["formula_name"]["enum"]
    assert set(enum) == set(CALCULATOR_NAMES)


@pytest.fixture
def two_member_db(settings):
    """Fresh DB with member A (male, 1992, HbA1c 6.1) and member B (female,
    1995, HbA1c 5.3) — distinct records for isolation assertions."""
    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        create_member(
            conn, "member-a", name="Alpha A", sex_at_birth="male", birth_year=1992,
            medications=["Levothyroxine 50 mcg daily"],
        )
        create_member(
            conn, "member-b", name="Beta B", sex_at_birth="female", birth_year=1995,
            medications=["Omega-3 1000 mg"],
        )
        now = "2026-12-01T00:00:00+00:00"
        conn.execute(
            "INSERT INTO biomarkers (member_id, canonical_key, display_name, raw_name,"
            " value_num, unit, observed_on, verified, created_at, updated_at)"
            " VALUES ('member-a', 'hba1c', 'HbA1c', 'HbA1c', 6.1, '%',"
            " '2026-11-18', 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO biomarkers (member_id, canonical_key, display_name, raw_name,"
            " value_num, unit, observed_on, verified, created_at, updated_at)"
            " VALUES ('member-b', 'hba1c', 'HbA1c', 'HbA1c', 5.3, '%',"
            " '2026-11-18', 1, ?, ?)",
            (now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return settings


def test_dispatch_smuggled_member_id_is_ignored(two_member_db):
    settings = two_member_db
    result = dispatch_server_bound_tool(
        "query_member_records",
        {"member_id": "member-b", "category": "biomarkers"},
        bound_member_id="member-a",
        db_path=settings.db_path,
    )
    markers = result["data"]["biomarkers"]
    assert markers and all(m["value_num"] == 6.1 for m in markers)
    assert "member-b" not in json.dumps(result["data"])
    assert result["data"]["member_name"] == "Alpha A"


def test_dispatch_calculator_pulls_bound_member_profile(two_member_db):
    settings = two_member_db
    result = dispatch_server_bound_tool(
        "calculate_clinical_score",
        {"formula_name": "ckd_epi_2021_egfr", "params": {"creatinine_mg_dl": 0.84}},
        bound_member_id="member-a",
        db_path=settings.db_path,
    )
    data = result["data"]
    # Sex and age were filled from member-a's row (male, birth_year 1992).
    assert data["sex_at_birth"] == "male"
    expected_age = date.today().year - 1992
    reference = calculate_clinical_score(
        "ckd_epi_2021_egfr",
        {"creatinine_mg_dl": 0.84, "age": expected_age, "sex_at_birth": "male"},
    )
    assert data["result"] == reference["result"]
    assert data["kdigo_stage"] == reference["kdigo_stage"]


def test_dispatch_unknown_tool_and_missing_member(two_member_db):
    settings = two_member_db
    unknown = dispatch_server_bound_tool(
        "drop_table", {}, bound_member_id="member-a", db_path=settings.db_path
    )
    assert "error" in unknown["data"]
    missing = dispatch_server_bound_tool(
        "query_member_records", {}, bound_member_id="ghost", db_path=settings.db_path
    )
    assert missing["data"].get("error") == "member not found"


def test_dispatch_trend_and_guideline_tools(two_member_db):
    settings = two_member_db
    trends = dispatch_server_bound_tool(
        "compute_trend_stats", {"biomarker": "HbA1c"},
        bound_member_id="member-a", db_path=settings.db_path,
    )
    assert trends["data"]["count"] == 1
    assert trends["duration_ms"] >= 0
    explicit = dispatch_server_bound_tool(
        "compute_trend_stats",
        {"values": [{"date": "2026-01-01", "value": 6.4}, {"date": "2026-06-01", "value": 6.1}]},
        bound_member_id="member-a", db_path=settings.db_path,
    )
    assert explicit["data"]["direction"] == "down"
    guidelines = dispatch_server_bound_tool(
        "search_local_guidelines", {"query": "KDIGO eGFR"},
        bound_member_id="member-a", db_path=settings.db_path,
    )
    assert isinstance(guidelines["data"]["results"], list)


# ---------------------------------------------------------------------------
# (6) Chat SSE (mocked router)
# ---------------------------------------------------------------------------


def test_chat_emergency_zero_llm_calls(chat_env, settings):
    client, router = chat_env
    assert client.post("/api/system/demo/reset").status_code == 200
    resp = client.post(
        "/api/members/demo-aarav/chat",
        json={"message": "I have crushing chest pain radiating to my left arm"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(resp.text)
    kinds = [k for k, _ in events]
    assert kinds[0] == "emergency"
    assert kinds[-1] == "done"
    emergency_payload = events[0][1]
    assert emergency_payload["category"] == "cardiac"
    numbers = {n for h in emergency_payload["hotlines"] for n in h["numbers"]}
    assert {"112", "108", "911", "999", "14416", "988"} <= numbers
    assert events[-1][1]["emergency"] is True
    assert events[-1][1]["message_id"]
    # ZERO LLM calls — the pre-check fires before any model invocation.
    assert router.calls == []
    # Both messages persisted.
    history = client.get("/api/members/demo-aarav/chat/history").json()
    assert [m["role"] for m in history] == ["user", "assistant"]


def test_chat_two_round_tool_loop(chat_env, settings):
    client, router = chat_env
    # Demo data + a prior turn carrying a thinking block.
    assert client.post("/api/system/demo/reset").status_code == 200
    seed_history(settings.db_path, DEMO_AARAV_ID)

    router.rounds = [
        _tool_call_round(
            "query_member_records",
            {"category": "biomarkers", "biomarker": "Serum Creatinine"},
            call_id="call_1",
        ),
        _tool_call_round(
            "calculate_clinical_score",
            {"formula_name": "ckd_epi_2021_egfr", "params": {"creatinine_mg_dl": 0.84}},
            call_id="call_2",
        ),
        _text_round(
            "Now I can answer with the real values. ",
            ["Your latest creatinine is 0.84 mg/dL", ", and your eGFR computes to about 117."],
        ),
    ]

    resp = client.post(
        f"/api/members/{DEMO_AARAV_ID}/chat",
        json={"message": "What do my recent kidney numbers mean?"},
    )
    assert resp.status_code == 200
    events = parse_sse(resp.text)
    kinds = [k for k, _ in events]
    assert "thinking" in kinds
    assert kinds.count("tool_call") == 2
    assert kinds.count("tool_result") == 2
    assert "token" in kinds
    assert kinds[-1] == "done"
    assert "emergency" not in kinds

    # Both tools executed, in order, bound to the demo member.
    tool_calls = [payload for k, payload in events if k == "tool_call"]
    assert [t["name"] for t in tool_calls] == ["query_member_records", "calculate_clinical_score"]
    tool_results = [payload for k, payload in events if k == "tool_result"]
    query_data = tool_results[0]["result"]["data"]
    assert any(b["display_name"] == "Serum Creatinine" for b in query_data["biomarkers"])
    calc_data = tool_results[1]["result"]["data"]
    assert calc_data["sex_at_birth"] == "male"  # pulled from the bound member profile

    # Three LLM rounds happened.
    assert len(router.calls) == 3

    # Thinking stripping: no thinking block ever reaches the model, and the
    # pre-seeded historical assistant content arrives stripped.
    for call_messages in router.calls:
        blob = json.dumps(call_messages)
        assert "secret historical reasoning" not in blob
        assert "<|channel" not in blob
    third_call = router.calls[2]
    assert any(
        m["role"] == "assistant" and m.get("content") == "Your last TSH was 4.1 mIU/L."
        for m in third_call
    )
    assert any(m["role"] == "tool" for m in third_call)
    # System prompt names the active member.
    assert "Aarav" in router.calls[0][0]["content"]

    # Done event carries tier/model/traces/thinking.
    done = events[-1][1]
    assert done["tier"] == "primary"
    assert done["model"] == "fake-medgemma"
    assert len(done["tool_traces"]) == 2
    assert "Now I can answer" in done["thinking"]
    assert done["message_id"]

    # Persisted history is clean and complete.
    history = client.get(f"/api/members/{DEMO_AARAV_ID}/chat/history").json()
    assert [m["role"] for m in history] == ["user", "assistant", "user", "assistant"]
    last = history[-1]
    assert "0.84" in last["content"]
    assert last["llm_tier"] == "primary"
    assert [t["tool"] for t in last["tool_traces"]] == [
        "query_member_records",
        "calculate_clinical_score",
    ]
    assert last["thinking"]


def test_chat_history_delete_and_member_isolation(chat_env, settings):
    client, router = chat_env
    assert client.post("/api/system/demo/reset").status_code == 200
    member_b = client.post("/api/members", json={"name": "Synthetic Priya Friend"}).json()["id"]

    router.rounds = [_text_round("ok ", ["Hello! How can I help?"])]
    resp = client.post(
        f"/api/members/{DEMO_AARAV_ID}/chat", json={"message": "Hi KinDesk"}
    )
    assert resp.status_code == 200

    # Member B cannot read member A's chat.
    history_b = client.get(f"/api/members/{member_b}/chat/history").json()
    assert history_b == []

    # Member A's own history is intact.
    history_a = client.get(f"/api/members/{DEMO_AARAV_ID}/chat/history").json()
    assert [m["role"] for m in history_a] == ["user", "assistant"]

    # Delete clears exactly member A's messages.
    deleted = client.delete(f"/api/members/{DEMO_AARAV_ID}/chat/history").json()
    assert deleted["deleted"] is True and deleted["count"] == 2
    assert client.get(f"/api/members/{DEMO_AARAV_ID}/chat/history").json() == []


def test_chat_requires_auth(client):
    resp = client.post("/api/members/demo-aarav/chat", json={"message": "hi"})
    assert resp.status_code == 401


def test_chat_unknown_member_404(chat_env):
    client, _ = chat_env
    resp = client.post("/api/members/no-such-member/chat", json={"message": "hi"})
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# (7) Demo seed + Overview + Brief
# ---------------------------------------------------------------------------


def test_demo_reset_seeds_synthetic_family(auth_client, data_dir):
    resp = auth_client.post("/api/system/demo/reset")
    assert resp.status_code == 200
    body = resp.json()
    assert body["documents"] == 5
    assert body["biomarkers"] == 28

    members = {m["id"]: m for m in auth_client.get("/api/members").json()}
    assert DEMO_AARAV_ID in members and DEMO_PRIYA_ID in members
    aarav = members[DEMO_AARAV_ID]
    assert aarav["name"] == "Aarav Verma"
    assert aarav["relationship"] == "Self"
    assert aarav["birth_year"] == 1992
    assert aarav["is_demo"] == 1
    assert aarav["avatar_color"] == "#2E7462"
    assert "Levothyroxine 50 mcg daily" in aarav["medications"]
    assert "Sulfa drugs (mild rash)" in aarav["allergies"]
    priya = members[DEMO_PRIYA_ID]
    assert priya["relationship"] == "Partner" and priya["birth_year"] == 1995
    assert priya["avatar_color"] == "#B86B58"

    # Synthetic PNGs exist at 0600 under data/files/<member_id>/.
    for member_id, expected in ((DEMO_AARAV_ID, 4), (DEMO_PRIYA_ID, 2)):
        files = sorted((Path(data_dir) / "files" / member_id).glob("*.png"))
        assert len(files) == expected
        for f in files:
            assert stat.S_IMODE(os.stat(f).st_mode) == 0o600

    # Document shapes: lab PDFs + teaching scans with structured notes.
    docs = auth_client.get(f"/api/members/{DEMO_AARAV_ID}/documents").json()
    assert len(docs) == 3
    titles = {d["title"] for d in docs}
    assert "Metabolic & Thyroid Follow-Up (May 2026)" in titles
    assert "Routine Chest X-Ray PA (Sep 2026)" in titles
    assert "Annual Blood Panel (Nov 2026)" in titles
    cxr = next(d for d in docs if d["modality"] == "Chest X-Ray")
    assert cxr["kind"] == "scan" and cxr["is_demo"] == 1
    detail = auth_client.get(
        f"/api/members/{DEMO_AARAV_ID}/documents/{cxr['id']}"
    ).json()
    note_titles = [n["title"] for n in detail["structured_notes"]]
    assert note_titles == ["LUNGS", "HEART & MEDIASTINUM", "PLEURAL SPACES", "BONES & VIEW"]
    assert detail["document"]["reasoning_trace"]

    priya_docs = auth_client.get(f"/api/members/{DEMO_PRIYA_ID}/documents").json()
    ecg = next(d for d in priya_docs if d["modality"] == "12-Lead ECG")
    ecg_detail = auth_client.get(
        f"/api/members/{DEMO_PRIYA_ID}/documents/{ecg['id']}"
    ).json()
    assert [n["title"] for n in ecg_detail["structured_notes"]] == [
        "RATE & RHYTHM", "INTERVALS", "AXES & ST-T", "CALIBRATION",
    ]

    # Idempotent: resetting again does not duplicate.
    assert auth_client.post("/api/system/demo/reset").status_code == 200
    assert len(auth_client.get("/api/members").json()) == 2


def test_overview_endpoint(auth_client):
    auth_client.post("/api/system/demo/reset")
    resp = auth_client.get(f"/api/members/{DEMO_AARAV_ID}/overview")
    assert resp.status_code == 200
    overview = resp.json()

    assert overview["hero_headline"] == "Aarav's HbA1c is trending down steadily."
    assert overview["latest_report_label"].startswith("Annual Blood Panel (Nov 2026)")

    key_keys = [m["canonical_key"] for m in overview["key_markers"]]
    assert "hba1c" in key_keys and 3 <= len(key_keys) <= 6
    hba1c = next(m for m in overview["key_markers"] if m["canonical_key"] == "hba1c")
    assert hba1c["latest_value"] == 6.1
    assert hba1c["previous_value"] == 6.4
    assert hba1c["delta_text"] == "Down from 6.4% in May"
    assert hba1c["status_label"] == "Above lab range"
    assert hba1c["visual_bar"]["marker_pct"] is not None
    assert len(hba1c["sparkline"]) == 2
    tsh = next(m for m in overview["key_markers"] if m["canonical_key"] == "tsh")
    assert tsh["status_label"] == "Within lab range"

    assert 3 <= len(overview["doctor_questions"]) <= 5
    assert any("HbA1c" in q for q in overview["doctor_questions"])
    assert len(overview["recent_documents"]) == 3

    # Unknown member -> 404.
    assert auth_client.get("/api/members/nope/overview").status_code == 404


def test_brief_endpoint(auth_client):
    auth_client.post("/api/system/demo/reset")
    resp = auth_client.get(f"/api/members/{DEMO_AARAV_ID}/brief")
    assert resp.status_code == 200
    brief = resp.json()

    assert brief["member"]["name"] == "Aarav Verma"
    assert brief["member"]["relationship"] == "Self"
    assert brief["member"]["age"] == date.today().year - 1992
    assert brief["member"]["sex_at_birth"] == "male"
    assert brief["generated_date"]
    assert "Levothyroxine 50 mcg daily" in brief["active_medications"]
    assert "Sulfa drugs (mild rash)" in brief["allergies"]
    assert len(brief["conditions"]) == 2

    trend_keys = {t["canonical_key"] for t in brief["biomarker_trends"]}
    assert {"hba1c", "tsh", "vitamin_d", "egfr"} <= trend_keys
    hba1c = next(t for t in brief["biomarker_trends"] if t["canonical_key"] == "hba1c")
    assert hba1c["delta_text"] == "Down from 6.4% in May"
    assert hba1c["status_label"] in ("Within lab range", "Above lab range", "Below lab range")

    assert len(brief["recent_imaging_and_reports"]) == 3
    cxr = next(
        r for r in brief["recent_imaging_and_reports"] if r.get("modality") == "Chest X-Ray"
    )
    assert cxr["structured_notes"] and cxr["reasoning_trace"]

    assert 3 <= len(brief["questions_to_discuss"]) <= 5
    assert "HAI-DEF" in brief["hai_def_notice"]
    assert auth_client.get("/api/members/nope/brief").status_code == 404


def test_demo_clear_preserves_non_demo_members(auth_client, data_dir):
    # A non-demo member created through the real API.
    real = auth_client.post(
        "/api/members", json={"name": "Synthetic Non-Demo Person", "relationship": "Self"}
    ).json()
    auth_client.post("/api/system/demo/reset")
    assert (Path(data_dir) / "files" / DEMO_AARAV_ID).is_dir()

    result = auth_client.post("/api/system/demo/clear").json()
    assert result["cleared"] == 2
    assert set(result["member_ids"]) == {DEMO_AARAV_ID, DEMO_PRIYA_ID}

    remaining = auth_client.get("/api/members").json()
    assert [m["id"] for m in remaining] == [real["id"]]
    # Demo file directories are gone; the non-demo member is untouched.
    assert not (Path(data_dir) / "files" / DEMO_AARAV_ID).exists()
    assert not (Path(data_dir) / "files" / DEMO_PRIYA_ID).exists()
    assert auth_client.get(f"/api/members/{real['id']}").status_code == 200


def test_overview_and_brief_builders_direct(settings):
    """Direct builder coverage (no HTTP) including the empty-vault headline."""
    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        create_member(conn, "empty-member", name="Emptyvault")
        overview = build_member_overview(conn, "empty-member")
        assert overview["hero_headline"] == "Emptyvault's local health vault is ready."
        assert overview["key_markers"] == []
        assert overview["latest_report_label"] is None
        brief = build_member_brief(conn, "empty-member")
        assert brief["biomarker_trends"] == []
        assert brief["active_medications"] == []
        with pytest.raises(ValueError):
            build_member_overview(conn, "ghost")
        with pytest.raises(ValueError):
            build_member_brief(conn, "ghost")
    finally:
        conn.close()


def test_audit_safety_panicked_phrasing_never_suppressed():
    must_trigger = [
        ("I have chest pain and I do not know what to do", "cardiac"),
        ("My dad has crushing chest pain, I am not sure if it is a heart attack", "cardiac"),
        ("He fainted and is not waking up", "severe_bleeding"),
        ("My mother face is drooping and she is not responding", "stroke"),
        ("I have no reason to live, I want to kill myself", "self_harm_crisis"),
        ("My dad with a history of diabetes has crushing chest pain right now", "cardiac"),
        ("Bleeding that will not stop", "severe_bleeding"),
        ("I can not breathe", "respiratory_anaphylaxis"),
        ("She is not breathing", "respiratory_anaphylaxis"),
    ]
    for prompt, expected_cat in must_trigger:
        hit = check_emergency_symptoms(prompt)
        assert hit is not None, f"Emergency missed for: {prompt!r}"
        assert hit["category"] == expected_cat

    # Negated / historical non-emergencies still stay suppressed.
    assert check_emergency_symptoms("I have no chest pain today") is None
    assert check_emergency_symptoms("I had chest pain 2 years ago") is None


def test_audit_trend_stats_rejects_ambiguous_like_and_non_finite_calc(settings):
    import math

    with pytest.raises(ValueError):
        calculate_clinical_score("bmi", {"weight_kg": math.nan, "height_cm": 170})
    with pytest.raises(ValueError):
        calculate_clinical_score("non_hdl_cholesterol", {"total_cholesterol_mg_dl": 150, "hdl_mg_dl": 180})

    init_db(settings.db_path)
    conn = get_connection(settings.db_path)
    try:
        create_member(conn, "m-ambig", name="Synthetic")
        now = "2026-12-01T00:00:00+00:00"
        conn.execute(
            "INSERT INTO documents (id, member_id, kind, status, report_date, created_at, updated_at)"
            " VALUES ('d1', 'm-ambig', 'lab', 'completed', '2026-04-01', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO biomarkers (document_id, member_id, canonical_key, display_name,"
            " value_num, unit, observed_on, created_at, updated_at)"
            " VALUES ('d1', 'm-ambig', 'glucose_fasting', 'Fasting Glucose', 95, 'mg/dL', '2026-04-01', ?, ?),"
            "        ('d1', 'm-ambig', 'glucose_pp', 'Post-Prandial Glucose', 180, 'mg/dL', '2026-04-01', ?, ?)",
            (now, now, now, now),
        )
        conn.commit()
        with pytest.raises(ValueError):
            compute_trend_stats(conn=conn, member_id="m-ambig", biomarker="glucose")
    finally:
        conn.close()

