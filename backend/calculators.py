"""Deterministic clinical calculators + longitudinal trend math (Linux Edition).

Every formula is explicit, race-free, and fully traced — the LLM never does
this math; it calls these server-bound tools and quotes the equation trace.
No arbitrary code execution anywhere in the pipeline.
"""
from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime

from .normalizer import parse_indian_date, resolve_canonical_key

# ---------------------------------------------------------------------------
# Parameter helpers
# ---------------------------------------------------------------------------


def _req(params: dict, key: str) -> float:
    """Required numeric parameter with strict type/range validation."""
    v = params.get(key)
    if v is None or isinstance(v, bool):
        raise ValueError(f"missing required parameter: {key}")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"parameter {key} must be numeric, got {v!r}")
    if not math.isfinite(f):
        raise ValueError(f"parameter {key} must be finite, got {v!r}")
    return f


def _opt(params: dict, key: str) -> float | None:
    v = params.get(key)
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return f


def _fmt(v: float) -> str:
    return f"{v:g}"


# ---------------------------------------------------------------------------
# 1. CKD-EPI 2021 eGFR (race-free) + KDIGO G-staging
# ---------------------------------------------------------------------------

_KDIGO_BANDS = (
    (90.0, "G1"),
    (60.0, "G2"),
    (45.0, "G3a"),
    (30.0, "G3b"),
    (15.0, "G4"),
)


def kdigo_stage(egfr: float) -> str:
    for threshold, stage in _KDIGO_BANDS:
        if egfr >= threshold:
            return stage
    return "G5"


def _ckd_epi_single(scr: float, age: float, sex: str) -> dict:
    """Exact 2021 race-free CKD-EPI creatinine equation for one sex assumption."""
    if sex == "female":
        kappa, alpha, sex_mult = 0.7, -0.241, 1.012
    else:
        kappa, alpha, sex_mult = 0.9, -0.302, 1.0
    min_term = min(scr / kappa, 1.0) ** alpha
    max_term = max(scr / kappa, 1.0) ** -1.200
    age_term = 0.9938 ** age
    egfr = 142.0 * min_term * max_term * age_term * sex_mult
    trace = (
        f"egfr = 142.0 * min({_fmt(scr)}/{kappa}, 1.0) ** {alpha}"
        f" * max({_fmt(scr)}/{kappa}, 1.0) ** -1.200 * 0.9938 ** {_fmt(age)}"
        f" * {sex_mult} = {_fmt(round(egfr, 1))}"
        f" ({sex}: kappa={kappa}, alpha={alpha}, sex_mult={sex_mult})"
    )
    return {
        "egfr": round(egfr, 1),
        "kdigo_stage": kdigo_stage(round(egfr, 1)),
        "sex_at_birth": sex,
        "equation_trace": trace,
    }


def _ckd_epi_2021(params: dict) -> dict:
    scr = _req(params, "creatinine_mg_dl")
    age = _req(params, "age")
    if scr <= 0:
        raise ValueError("creatinine_mg_dl must be > 0")
    if age <= 0:
        raise ValueError("age must be > 0")

    raw_sex = params.get("sex_at_birth")
    sex_norm = str(raw_sex).strip().lower() if raw_sex is not None else None

    if sex_norm in ("male", "female"):
        single = _ckd_epi_single(scr, age, sex_norm)
        return {
            "formula_name": "ckd_epi_2021_egfr",
            "units": "mL/min/1.73m²",
            "sex_at_birth": sex_norm,
            "result": single["egfr"],
            "egfr": single["egfr"],
            "kdigo_stage": single["kdigo_stage"],
            "equation_trace": single["equation_trace"],
        }

    # CRITICAL: sex unknown/unspecified -> report BOTH bounds, never guess.
    female = _ckd_epi_single(scr, age, "female")
    male = _ckd_epi_single(scr, age, "male")
    lo = min(female["egfr"], male["egfr"])
    hi = max(female["egfr"], male["egfr"])
    return {
        "formula_name": "ckd_epi_2021_egfr",
        "units": "mL/min/1.73m²",
        "sex_unspecified": True,
        "result": None,
        "result_range": {
            "low": lo,
            "high": hi,
            "note": (
                "Sex was not specified; eGFR bounds across both sex assumptions "
                "are reported instead of guessing. Confirm sex_at_birth for a single value."
            ),
        },
        "female": female,
        "male": male,
        "equation_trace": (
            "sex unspecified -> dual bounds reported. "
            f"female: {female['equation_trace']} | male: {male['equation_trace']}"
        ),
    }


# ---------------------------------------------------------------------------
# 2-7. Remaining deterministic formulas
# ---------------------------------------------------------------------------

_NON_HDL_BANDS = (
    (130.0, "near-optimal (educational band)"),
    (160.0, "borderline high (educational band)"),
    (190.0, "high (educational band)"),
)


def _band_label(value: float, bands: tuple[tuple[float, str], ...], very_high: str) -> str:
    for threshold, label in bands:
        if value < threshold:
            return label
    return very_high


def _non_hdl_cholesterol(params: dict) -> dict:
    total = _req(params, "total_cholesterol_mg_dl")
    hdl = _req(params, "hdl_mg_dl")
    if total <= 0 or hdl <= 0:
        raise ValueError("total_cholesterol_mg_dl and hdl_mg_dl must be > 0")
    if hdl > total:
        raise ValueError("hdl_mg_dl cannot exceed total_cholesterol_mg_dl")
    result = total - hdl
    return {
        "formula_name": "non_hdl_cholesterol",
        "units": "mg/dL",
        "result": round(result, 1),
        "educational_band": _band_label(
            result, _NON_HDL_BANDS, "very high (educational band)"
        ),
        "equation_trace": (
            f"non_hdl_cholesterol = total_cholesterol_mg_dl - hdl_mg_dl"
            f" = {_fmt(total)} - {_fmt(hdl)} = {_fmt(round(result, 1))} mg/dL"
        ),
    }


_WHO_BANDS = (
    (18.5, "underweight"),
    (25.0, "normal weight"),
    (30.0, "overweight"),
)
_SOUTH_ASIAN_BANDS = (
    (18.5, "underweight"),
    (23.0, "normal weight"),
    (25.0, "overweight (South Asian increased-risk cutoff)"),
)


def _bmi(params: dict) -> dict:
    weight = _req(params, "weight_kg")
    height_m = _opt(params, "height_m")
    height_cm = _opt(params, "height_cm")
    if height_m is not None:
        hm = height_m
    elif height_cm is not None:
        hm = height_cm / 100.0
    else:
        raise ValueError("bmi requires either height_m or height_cm")
    if weight <= 0 or hm <= 0:
        raise ValueError("weight_kg and height must be > 0")
    bmi = weight / (hm ** 2)

    def categorize(value: float, bands) -> str:
        for threshold, label in bands:
            if value < threshold:
                return label
        return "obese"

    return {
        "formula_name": "bmi",
        "units": "kg/m²",
        "result": round(bmi, 1),
        "who_category": categorize(bmi, _WHO_BANDS),
        "south_asian_category": categorize(bmi, _SOUTH_ASIAN_BANDS),
        "note": (
            "South Asian cutoffs (overweight >= 23, obesity >= 25) reflect higher "
            "cardiometabolic risk at lower BMI; educational only, not diagnostic."
        ),
        "equation_trace": (
            f"bmi = weight_kg / (height_m ** 2) = {_fmt(weight)} / ({_fmt(hm)} ** 2)"
            f" = {_fmt(round(bmi, 1))} kg/m²"
        ),
    }


def _anion_gap(params: dict) -> dict:
    sodium = _req(params, "sodium")
    chloride = _req(params, "chloride")
    bicarbonate = _req(params, "bicarbonate")
    if sodium <= 0 or chloride <= 0 or bicarbonate <= 0:
        raise ValueError("sodium, chloride and bicarbonate must be > 0")
    result = sodium - (chloride + bicarbonate)
    return {
        "formula_name": "anion_gap",
        "units": "mEq/L",
        "result": round(result, 1),
        "educational_reference": "8–12 mEq/L (lab-dependent)",
        "equation_trace": (
            f"anion_gap = sodium - (chloride + bicarbonate)"
            f" = {_fmt(sodium)} - ({_fmt(chloride)} + {_fmt(bicarbonate)})"
            f" = {_fmt(round(result, 1))} mEq/L"
        ),
    }


def _corrected_calcium(params: dict) -> dict:
    calcium = _req(params, "calcium_mg_dl")
    albumin = _req(params, "albumin_g_dl")
    if calcium <= 0 or albumin <= 0:
        raise ValueError("calcium_mg_dl and albumin_g_dl must be > 0")
    result = calcium + 0.8 * (4.0 - albumin)
    return {
        "formula_name": "corrected_calcium",
        "units": "mg/dL",
        "result": round(result, 1),
        "educational_reference": "8.5–10.5 mg/dL (lab-dependent)",
        "equation_trace": (
            f"corrected_calcium = calcium_mg_dl + 0.8 * (4.0 - albumin_g_dl)"
            f" = {_fmt(calcium)} + 0.8 * (4.0 - {_fmt(albumin)})"
            f" = {_fmt(round(result, 1))} mg/dL"
        ),
    }


def _mean_arterial_pressure(params: dict) -> dict:
    systolic = _req(params, "systolic")
    diastolic = _req(params, "diastolic")
    if systolic <= 0 or diastolic <= 0:
        raise ValueError("systolic and diastolic must be > 0")
    result = (systolic + 2 * diastolic) / 3.0
    return {
        "formula_name": "mean_arterial_pressure",
        "units": "mmHg",
        "result": round(result, 1),
        "educational_reference": "~70–100 mmHg supports organ perfusion",
        "equation_trace": (
            f"mean_arterial_pressure = (systolic + 2 * diastolic) / 3.0"
            f" = ({_fmt(systolic)} + 2 * {_fmt(diastolic)}) / 3.0"
            f" = {_fmt(round(result, 1))} mmHg"
        ),
    }


def _homa_ir(params: dict) -> dict:
    glucose = _req(params, "fasting_glucose_mg_dl")
    insulin = _req(params, "fasting_insulin_uiu_ml")
    if glucose <= 0 or insulin <= 0:
        raise ValueError(
            "fasting_glucose_mg_dl and fasting_insulin_uiu_ml must be > 0"
        )
    result = (glucose * insulin) / 405.0
    return {
        "formula_name": "homa_ir",
        "units": "index",
        "result": round(result, 2),
        "educational_reference": (
            "Commonly used educational cutoff: > 2.0–2.5 may suggest insulin "
            "resistance; not diagnostic on its own."
        ),
        "equation_trace": (
            f"homa_ir = (fasting_glucose_mg_dl * fasting_insulin_uiu_ml) / 405.0"
            f" = ({_fmt(glucose)} * {_fmt(insulin)}) / 405.0"
            f" = {_fmt(round(result, 2))}"
        ),
    }


CALCULATORS = {
    "ckd_epi_2021_egfr": _ckd_epi_2021,
    "non_hdl_cholesterol": _non_hdl_cholesterol,
    "bmi": _bmi,
    "anion_gap": _anion_gap,
    "corrected_calcium": _corrected_calcium,
    "mean_arterial_pressure": _mean_arterial_pressure,
    "homa_ir": _homa_ir,
}

CALCULATOR_NAMES = tuple(CALCULATORS.keys())


def calculate_clinical_score(formula_name: str, params: dict) -> dict:
    """Dispatch one of the 7 deterministic formulas. Raises ValueError on
    unknown formulas or invalid parameters (callers surface as tool errors)."""
    fn = CALCULATORS.get(str(formula_name or ""))
    if fn is None:
        raise ValueError(
            f"unknown formula_name: {formula_name!r}; "
            f"expected one of {', '.join(CALCULATOR_NAMES)}"
        )
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    return fn(params)


# ---------------------------------------------------------------------------
# Longitudinal trend statistics
# ---------------------------------------------------------------------------

_MONTH_DAYS = 30.4375


def _parse_date(value) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)).date()
    except ValueError:
        return None


def _normalize_points(values: list) -> list[dict]:
    points: list[dict] = []
    for item in values or []:
        if not isinstance(item, dict):
            continue
        value = item.get("value")
        if value is None or isinstance(value, bool):
            continue
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        raw = item.get("date")
        raw_str = str(raw).strip() if raw is not None else ""
        iso = None
        if raw_str:
            parsed = _parse_date(raw_str)
            iso = parsed.isoformat() if parsed else parse_indian_date(raw_str)
        points.append({"date": raw, "value": value, "_iso": iso})
    # Undated points cannot anchor a trend: drop them when dated ones exist.
    dated = [p for p in points if p["_iso"]]
    if dated:
        points = dated
    points.sort(key=lambda p: p["_iso"] or str(p["date"] or ""))
    for p in points:
        p.pop("_iso", None)
    return points


def _fetch_member_values(
    conn: sqlite3.Connection, member_id: str, biomarker: str
) -> list[dict]:
    """Chronologically ordered (observed_on, value) points for one biomarker,
    resolved via the deterministic catalog first, LIKE fallback second.
    Chronology is COALESCE(biomarkers.observed_on, documents.report_date) —
    never created_at, so late uploads of older reports stay in order."""
    key = resolve_canonical_key(biomarker)
    if key:
        rows = conn.execute(
            "SELECT COALESCE(b.observed_on, d.report_date) AS observed_on,"
            " b.value_num FROM biomarkers b"
            " LEFT JOIN documents d ON d.id = b.document_id"
            " WHERE b.member_id = ? AND b.canonical_key = ?"
            " AND b.value_num IS NOT NULL"
            " ORDER BY COALESCE(b.observed_on, d.report_date), b.id",
            (member_id, key),
        ).fetchall()
    else:
        like = f"%{str(biomarker).strip().lower()}%"
        rows = conn.execute(
            "SELECT COALESCE(b.observed_on, d.report_date) AS observed_on,"
            " b.canonical_key, b.value_num FROM biomarkers b"
            " LEFT JOIN documents d ON d.id = b.document_id"
            " WHERE b.member_id = ? AND b.value_num IS NOT NULL"
            " AND (LOWER(b.canonical_key) LIKE ? OR LOWER(b.display_name) LIKE ?"
            "      OR LOWER(b.raw_name) LIKE ?)"
            " ORDER BY COALESCE(b.observed_on, d.report_date), b.id",
            (member_id, like, like, like),
        ).fetchall()
        # A LIKE match can span unrelated tests (e.g. 'glucose' hitting both
        # FBS and PPBS): refuse to merge distinct canonical markers into one
        # trend instead of silently mixing them.
        keys = sorted({r["canonical_key"] for r in rows if r["canonical_key"]})
        if len(keys) > 1:
            raise ValueError(
                f"biomarker {biomarker!r} matches multiple distinct tests:"
                f" {', '.join(keys)}; query one of them explicitly"
            )
    return [
        {"date": r["observed_on"], "value": r["value_num"]} for r in rows
    ]


def compute_trend_stats(
    values: list[dict] | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    member_id: str | None = None,
    biomarker: str | None = None,
) -> dict:
    """Deterministic longitudinal math over a biomarker series.

    Accepts explicit ``values`` ([{"date": ..., "value": ...}, ...]) OR fetches
    chronological values for (member_id, biomarker) from SQLite. Returns count,
    earliest/latest/previous, absolute & relative deltas, overall delta,
    min/max/mean, slope per month (least squares, >= 2 distinct dated points),
    direction, points, and an explicit equation_trace.
    """
    if values is None:
        if conn is None or not member_id or not biomarker:
            raise ValueError(
                "compute_trend_stats requires either explicit values or"
                " conn + member_id + biomarker"
            )
        values = _fetch_member_values(conn, member_id, biomarker)

    points = _normalize_points(values)
    count = len(points)
    if count == 0:
        return {
            "count": 0,
            "earliest": None,
            "latest": None,
            "latest_value": None,
            "previous_value": None,
            "absolute_delta": None,
            "relative_pct_change": None,
            "overall_delta": None,
            "min": None,
            "max": None,
            "mean": None,
            "slope_per_month": None,
            "direction": "flat",
            "points": [],
            "equation_trace": "no dated values supplied; no trend computable",
        }

    vals = [p["value"] for p in points]
    latest_value = vals[-1]
    previous_value = vals[-2] if count >= 2 else None
    earliest_value = vals[0]

    absolute_delta = (
        round(latest_value - previous_value, 4) if previous_value is not None else None
    )
    relative_pct_change = (
        round((latest_value - previous_value) / previous_value * 100, 2)
        if previous_value is not None and previous_value != 0
        else None
    )
    overall_delta = round(latest_value - earliest_value, 4)
    mean = round(sum(vals) / count, 2)

    # Least-squares slope per month over distinct dated points.
    dated = [(p, _parse_date(p["date"])) for p in points]
    dated = [(p, d) for p, d in dated if d is not None]
    distinct_dates = {d for _, d in dated}
    slope_per_month = None
    if len(dated) >= 2 and len(distinct_dates) >= 2:
        origin = dated[0][1]
        xs = [(d - origin).days / _MONTH_DAYS for _, d in dated]
        ys = [p["value"] for p, _ in dated]
        n = len(xs)
        mean_x = sum(xs) / n
        mean_y = sum(ys) / n
        var_x = sum((x - mean_x) ** 2 for x in xs)
        if var_x > 0:
            cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
            slope_per_month = round(cov / var_x, 3)

    if previous_value is None or count < 2:
        direction = "flat"
    elif latest_value > previous_value:
        direction = "up"
    elif latest_value < previous_value:
        direction = "down"
    else:
        direction = "flat"

    trace_parts = [f"count={count}"]
    if count >= 2:
        trace_parts.append(
            f"absolute_delta = latest - previous = {_fmt(latest_value)}"
            f" - {_fmt(previous_value)} = {_fmt(absolute_delta)}"
        )
        if relative_pct_change is not None:
            trace_parts.append(
                f"relative_pct_change = round(({_fmt(latest_value)} - {_fmt(previous_value)})"
                f" / {_fmt(previous_value)} * 100, 2) = {relative_pct_change}"
            )
    if count >= 2:
        trace_parts.append(
            f"overall_delta = {_fmt(latest_value)} - {_fmt(earliest_value)}"
            f" = {_fmt(overall_delta)}"
        )
    trace_parts.append(
        f"min={_fmt(min(vals))} max={_fmt(max(vals))} mean={mean}"
    )
    if slope_per_month is not None:
        trace_parts.append(
            f"slope_per_month = {slope_per_month} (least squares over"
            f" {len(dated)} dated points)"
        )
    trace_parts.append(f"direction={direction}")

    return {
        "count": count,
        "earliest": points[0]["date"],
        "latest": points[-1]["date"],
        "latest_value": latest_value,
        "previous_value": previous_value,
        "absolute_delta": absolute_delta,
        "relative_pct_change": relative_pct_change,
        "overall_delta": overall_delta,
        "min": min(vals),
        "max": max(vals),
        "mean": mean,
        "slope_per_month": slope_per_month,
        "direction": direction,
        "points": points,
        "equation_trace": "; ".join(trace_parts),
    }
