"""Deterministic vaccine normalizer + India immunization schedule engine (Phase C).

100% offline and deterministic: no LLM, no network, no hidden state. Two entry
points:

``normalize_vaccine(vaccine_name, brand_name)``
    Map an Indian brand / combo name (Hexaxim, Easyfive, Pentaxim, Priorix-Tetra,
    Rotavac, Typbar-TCV, ...) onto a canonical ``vaccine_key`` plus the list of
    ``antigens`` it protects against, so ONE combo row credits every antigen it
    covers (a single Hexaxim dose satisfies DTaP, IPV, Hib and HepB at once).

``evaluate_immunization_schedule(member, immunizations, schedule, today)``
    Age-aware status for the IAP (Indian Academy of Pediatrics) and UIP (national
    Universal Immunization Programme) pediatric schedules and the India adult
    schedule, driven by ``date_of_birth`` / ``birth_year``.

Only rows that are BOTH ``verified`` and ``status == "completed"`` count as
completed doses — AI-extracted drafts stay visible as "Needs review" until the
household confirms them.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

from .db import VACCINE_SCHEDULES

__all__ = [
    "ANTIGEN_LABELS",
    "evaluate_immunization_schedule",
    "normalize_vaccine",
    "parse_antigens",
]

_DAYS_PER_MONTH = 30.4375
_PEDIATRIC_MAX_MONTHS = 216  # 18 years
_FIFTY_YEARS_MONTHS = 600
_ANNUAL_DAYS = 365
_TEN_YEAR_DAYS = 3650
_TDAP_SOON_DAYS = 90
_FLU_SOON_DAYS = 30


# ---------------------------------------------------------------------------
# Row / member accessors (accept dicts AND sqlite3.Row)
# ---------------------------------------------------------------------------


def _field(row, key: str, default=None):
    """Read ``key`` from a dict or a ``sqlite3.Row`` without raising."""
    if row is None:
        return default
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def _text(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_iso_day(value) -> date | None:
    text = _text(value)
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# (A) Combo + Indian brand normalizer
# ---------------------------------------------------------------------------


def _norm(value) -> str:
    """Lowercase, punctuation -> single spaces: ``"DTaP-IPV-Hib"`` -> ``"dtap ipv hib"``."""
    text = str(value or "").lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _alias_pattern(alias: str) -> re.Pattern[str]:
    normalized = _norm(alias)
    # Word-boundary matching keeps "td" out of "tdap" and "mr" out of "mmr".
    return re.compile(rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])")


def _entry(vaccine_key, label, antigens, aliases) -> dict:
    return {
        "vaccine_key": vaccine_key,
        "canonical_label": label,
        "antigens": list(antigens),
        "aliases": tuple(aliases),
        "patterns": tuple(_alias_pattern(alias) for alias in aliases),
    }


# Combination vaccines FIRST — a combo row must never be reduced to its first
# single antigen ("DTaP-IPV-Hib-HepB" contains "dtap ipv hib" AND "dtap ipv").
_COMBO_ENTRIES = (
    _entry(
        "hexavalent",
        "DTaP-IPV-Hib-HepB (Hexavalent)",
        ("dtap", "ipv", "hib", "hepb"),
        (
            "hexaxim",
            "infanrix hexa",
            "hexacima",
            "easysix",
            "6-in-1",
            "dtap-ipv-hib-hepb",
            "dtwp-ipv-hib-hepb",
        ),
    ),
    _entry(
        "pentavalent_hepb",
        "DTaP-Hib-HepB (Pentavalent)",
        ("dtap", "hib", "hepb"),
        (
            "easyfive",
            "pentavac",
            "combe five",
            "combefive",
            "shan5",
            "pentavalent",
            "dtwp-hib-hepb",
            "dtap-hib-hepb",
            "5-in-1",
        ),
    ),
    _entry(
        "pentavalent_ipv",
        "DTaP-IPV-Hib (Pentavalent)",
        ("dtap", "ipv", "hib"),
        ("pentaxim", "infanrix-ipv-hib", "infanrix ipv hib", "dtap-ipv-hib"),
    ),
    _entry(
        "tetravalent_ipv",
        "DTaP-IPV (Tetravalent)",
        ("dtap", "ipv"),
        ("tetraxim", "dtap-ipv", "infanrix-ipv"),
    ),
    _entry(
        "tetravalent_hib",
        "DTaP-Hib (Tetravalent)",
        ("dtap", "hib"),
        ("easyfour", "dtwp-hib", "dtap-hib"),
    ),
    _entry(
        "mmrv",
        "MMRV (Measles, Mumps, Rubella & Varicella)",
        ("mmr", "varicella"),
        ("priorix-tetra", "priorix tetra", "proquad", "mmrv"),
    ),
)

# Single-antigen + Indian brand catalog. ``tdap`` precedes ``dtap`` on purpose and
# credits BOTH antigens, so a Tdap/Td booster also fills a diphtheria/tetanus slot.
_SINGLE_ENTRIES = (
    _entry("bcg", "BCG", ("bcg",), ("bcg", "tubervac")),
    _entry(
        "hepb",
        "Hepatitis B",
        ("hepb",),
        (
            "hepb",
            "hep b",
            "hep-b",
            "hepatitis b",
            "hbv",
            "engerix",
            "genevac",
            "shanvac",
            "revac-b",
        ),
    ),
    _entry(
        "opv",
        "Oral Polio (OPV)",
        ("opv",),
        ("opv", "bopv", "oral polio", "polio drops"),
    ),
    _entry(
        "ipv",
        "IPV (Inactivated Polio)",
        ("ipv",),
        ("ipv", "fipv", "imovax polio", "poliovac", "inactivated polio"),
    ),
    _entry(
        "tdap",
        "Tdap / Td",
        ("tdap", "dtap"),
        ("tdap", "boostrix", "adacel", "td", "tt", "tetanus"),
    ),
    _entry(
        "dtap",
        "DTaP / DTwP",
        ("dtap",),
        ("dtap", "dtwp", "dpt", "dtp", "infanrix", "tripacel", "triple antigen"),
    ),
    _entry(
        "hib",
        "Hib",
        ("hib",),
        ("hib", "act-hib", "acthib", "hiberix", "haemophilus"),
    ),
    _entry(
        "pcv",
        "Pneumococcal (PCV)",
        ("pcv",),
        (
            "pcv",
            "pcv13",
            "pcv10",
            "pcv15",
            "prevenar",
            "prevnar",
            "pneumosil",
            "synflorix",
        ),
    ),
    _entry(
        "rotavirus",
        "Rotavirus",
        ("rotavirus",),
        ("rotavirus", "rotavac", "rotasiil", "rotarix", "rotateq", "rota"),
    ),
    _entry(
        "mmr",
        "MMR",
        ("mmr",),
        ("mmr", "tresivac", "priorix", "mr", "measles", "measles-rubella", "m-m-r"),
    ),
    _entry(
        "varicella",
        "Varicella",
        ("varicella",),
        (
            "varicella",
            "varilrix",
            "variped",
            "nexipox",
            "chickenpox",
            "chicken pox",
        ),
    ),
    _entry(
        "hepa",
        "Hepatitis A",
        ("hepa",),
        (
            "hepa",
            "hep a",
            "hep-a",
            "hepatitis a",
            "havrix",
            "avaxim",
            "biovac-a",
            "biovac a",
        ),
    ),
    _entry(
        "typhoid_tcv",
        "Typhoid (TCV)",
        ("typhoid_tcv",),
        ("typhoid", "tcv", "typbar", "zyvac", "enteroshield", "pedatyph"),
    ),
    _entry(
        "influenza",
        "Influenza",
        ("influenza",),
        (
            "influenza",
            "flu",
            "vaxigrip",
            "influvac",
            "fluquadri",
            "fluzone",
            "iiv",
        ),
    ),
    _entry("hpv", "HPV", ("hpv",), ("hpv", "gardasil", "cervavac", "cervarix")),
    _entry(
        "covid19",
        "COVID-19",
        ("covid19",),
        (
            "covid",
            "covid19",
            "covishield",
            "covaxin",
            "corbevax",
            "comirnaty",
            "spikevax",
        ),
    ),
    _entry(
        "rabies",
        "Rabies",
        ("rabies",),
        ("rabies", "rabipur", "verorab", "abhayrab", "anti-rabies"),
    ),
    _entry(
        "meningococcal",
        "Meningococcal",
        ("meningococcal",),
        ("meningococcal", "menactra", "menveo", "menquadfi"),
    ),
    _entry(
        "je",
        "Japanese Encephalitis",
        ("je",),
        ("japanese encephalitis", "jenvac", "je vaccine"),
    ),
    _entry(
        "pneumococcal_adult",
        "Pneumococcal (PPSV23 / PCV20)",
        ("pneumococcal_adult",),
        ("ppsv23", "pneumovax", "pcv20", "pneumococcal 23"),
    ),
    _entry(
        "shingles",
        "Shingles (Herpes Zoster)",
        ("shingles",),
        ("shingles", "shingrix", "zoster", "herpes zoster"),
    ),
)

_ALL_ENTRIES = _COMBO_ENTRIES + _SINGLE_ENTRIES

# antigen -> display label (shared by the normalizer and the schedule engine).
ANTIGEN_LABELS: dict[str, str] = {}
for _entry_ in _ALL_ENTRIES:
    for _antigen in _entry_["antigens"]:
        ANTIGEN_LABELS.setdefault(_antigen, _entry_["canonical_label"])
ANTIGEN_LABELS.update(
    {
        "bcg": "BCG",
        "hepb": "Hepatitis B",
        "opv": "Oral Polio (OPV)",
        "ipv": "IPV (Inactivated Polio)",
        "dtap": "DTaP / DTwP",
        "tdap": "Tdap / Td",
        "hib": "Hib",
        "pcv": "Pneumococcal (PCV)",
        "rotavirus": "Rotavirus",
        "mmr": "MMR",
        "varicella": "Varicella",
        "hepa": "Hepatitis A",
        "typhoid_tcv": "Typhoid (TCV)",
        "influenza": "Influenza",
        "hpv": "HPV",
        "covid19": "COVID-19",
        "rabies": "Rabies",
        "meningococcal": "Meningococcal",
        "je": "Japanese Encephalitis",
        "pneumococcal_adult": "Pneumococcal (PPSV23 / PCV20)",
        "shingles": "Shingles (Herpes Zoster)",
    }
)

ANTIGEN_DESCRIPTIONS: dict[str, str] = {
    "bcg": "Tuberculosis (BCG)",
    "hepb": "Hepatitis B",
    "opv": "Poliomyelitis — oral drops",
    "ipv": "Poliomyelitis — injected",
    "dtap": "Diphtheria, Tetanus & Pertussis",
    "tdap": "Tetanus, Diphtheria & Pertussis booster",
    "hib": "Haemophilus influenzae type b",
    "pcv": "Pneumococcal disease",
    "rotavirus": "Rotavirus diarrhoea",
    "mmr": "Measles, Mumps & Rubella",
    "varicella": "Chickenpox",
    "hepa": "Hepatitis A",
    "typhoid_tcv": "Typhoid fever",
    "influenza": "Seasonal influenza",
    "hpv": "Human papillomavirus",
    "covid19": "COVID-19",
    "rabies": "Rabies",
    "meningococcal": "Meningococcal disease",
    "je": "Japanese encephalitis",
    "pneumococcal_adult": "Pneumococcal disease — 50+",
    "shingles": "Herpes zoster — 50+",
}


def _matches(entry: dict, haystack: str) -> bool:
    if not haystack:
        return False
    return any(pattern.search(haystack) for pattern in entry["patterns"])


def _result(vaccine_key, antigens, label) -> dict:
    return {
        "vaccine_key": vaccine_key,
        "antigens": list(antigens),
        "canonical_label": label,
    }


def _entry_by_antigen_set(antigens: list[str]) -> dict | None:
    """A known catalog entry whose antigen set is exactly ``antigens``."""
    wanted = set(antigens)
    for entry in _ALL_ENTRIES:
        if set(entry["antigens"]) == wanted:
            return entry
    return None


def normalize_vaccine(vaccine_name: str, brand_name: str | None = None) -> dict:
    """Resolve a vaccine / Indian brand name to its antigens.

    Returns ``{"vaccine_key": str | None, "antigens": list[str],
    "canonical_label": str | None}``. Combination vaccines are matched BEFORE
    single antigens, and the brand sticker wins over the generic printed name.
    A compound name that matches no catalog entry ("Hep A + Typhoid") still
    credits every antigen it names.
    """
    name_hay = _norm(vaccine_name)
    brand_hay = _norm(brand_name)
    if not name_hay and not brand_hay:
        return _result(None, [], None)

    # 1. Combos: brand first, then the printed name.
    for haystack in (brand_hay, name_hay):
        for entry in _COMBO_ENTRIES:
            if _matches(entry, haystack):
                return _result(
                    entry["vaccine_key"], entry["antigens"], entry["canonical_label"]
                )

    # 2. Singles: every entry matching either field, in catalog order.
    matched = [
        entry
        for entry in _SINGLE_ENTRIES
        if _matches(entry, brand_hay) or _matches(entry, name_hay)
    ]
    if len(matched) == 1:
        entry = matched[0]
        return _result(entry["vaccine_key"], entry["antigens"], entry["canonical_label"])
    if len(matched) > 1:
        antigens: list[str] = []
        for entry in matched:
            for antigen in entry["antigens"]:
                if antigen not in antigens:
                    antigens.append(antigen)
        combo = _entry_by_antigen_set(antigens)
        if combo is not None:
            return _result(
                combo["vaccine_key"], combo["antigens"], combo["canonical_label"]
            )
        label = " + ".join(ANTIGEN_LABELS.get(antigen, antigen) for antigen in antigens)
        return _result(None, antigens, label)

    return _result(None, [], None)


def parse_antigens(row) -> list[str]:
    """Antigens credited by one immunization row.

    ``antigens_json`` wins; a row stored before normalization (or hand-written
    without antigens) falls back to the deterministic brand/name normalizer.
    """
    raw = _field(row, "antigens_json")
    values: list = []
    if isinstance(raw, list):
        values = raw
    elif raw:
        try:
            values = json.loads(raw)
        except (TypeError, ValueError):
            values = []
    if not isinstance(values, list):
        values = []

    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip().lower()
        if text and text not in seen:
            seen.add(text)
            cleaned.append(text)
    if cleaned:
        return cleaned

    preset = _field(row, "antigens")
    if isinstance(preset, list):
        cleaned = []
        for value in preset:
            text = str(value or "").strip().lower()
            if text and text not in seen:
                seen.add(text)
                cleaned.append(text)
        if cleaned:
            return cleaned

    return normalize_vaccine(
        _field(row, "vaccine_name") or "", _field(row, "brand_name")
    )["antigens"]


# ---------------------------------------------------------------------------
# (B) India schedule tables
# ---------------------------------------------------------------------------


def _dose(dose_label, age_label, recommended, window_end=None, max_age=None) -> dict:
    return {
        "dose_label": dose_label,
        "age_label": age_label,
        "recommended_age_months": float(recommended),
        "window_end_months": None if window_end is None else float(window_end),
        "max_age_months": None if max_age is None else float(max_age),
    }


# IAP (Indian Academy of Pediatrics) — pediatric, < 18 years.
_IAP_SCHEDULE: dict[str, list[dict]] = {
    "bcg": [_dose("Birth", "Birth", 0, 12, 60)],
    "hepb": [
        # Three core primary doses (Birth / 6w / 14w): a 4-dose Hexa+Birth child
        # is still "complete", and a 3-dose child is never flagged overdue.
        _dose("Dose 1 (Birth)", "Birth", 0, 1),
        _dose("Dose 2 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 12),
    ],
    "opv": [_dose("Birth (OPV 0)", "Birth", 0, 1, 1)],
    "dtap": [
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 2 (10w)", "10 weeks", 2.5, 5),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 12),
        _dose("Booster 1 (16–18m)", "16–18 months", 16, 18),
        _dose("Booster 2 (4–6y)", "4–6 years", 48, 72),
    ],
    "hib": [
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 2 (10w)", "10 weeks", 2.5, 5),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 12),
        _dose("Booster (16–18m)", "16–18 months", 16, 18, 60),
    ],
    "ipv": [
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 2 (10w)", "10 weeks", 2.5, 5),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 12),
        _dose("Booster 1 (16–18m)", "16–18 months", 16, 18),
        _dose("Booster 2 (4–6y)", "4–6 years", 48, 72),
    ],
    "pcv": [
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 2 (10w)", "10 weeks", 2.5, 5),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 12),
        _dose("Booster (12–15m)", "12–15 months", 12, 15, 60),
    ],
    "rotavirus": [
        # Past 8 months a missed rotavirus dose is no longer given: past_window,
        # never overdue (the series cannot be started that late).
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3, 8),
        _dose("Dose 2 (10w)", "10 weeks", 2.5, 5, 8),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 8, 8),
    ],
    "typhoid_tcv": [_dose("Dose 1 (6–9m)", "6–9 months", 6, 9)],
    "mmr": [
        _dose("Dose 1 (9m)", "9 months", 9, 12),
        _dose("Dose 2 (15m)", "15 months", 15, 18),
        _dose("Dose 3 (4–6y)", "4–6 years", 48, 72),
    ],
    "hepa": [
        _dose("Dose 1 (12m)", "12 months", 12, 15),
        _dose("Dose 2 (18m)", "18 months", 18, 24),
    ],
    "varicella": [
        _dose("Dose 1 (15m)", "15 months", 15, 18),
        _dose("Dose 2 (4–6y)", "4–6 years", 48, 72),
    ],
    "tdap": [_dose("Adolescent Booster (10–12y)", "10–12 years", 120, 144)],
    "hpv": [
        _dose("Dose 1 (9–14y)", "9–14 years", 108, 168),
        _dose("Dose 2 (+6m)", "6 months after Dose 1", 114, 174),
    ],
}

# UIP (national Universal Immunization Programme) — pediatric, < 18 years.
_UIP_SCHEDULE: dict[str, list[dict]] = {
    "bcg": [_dose("Birth", "Birth", 0, 12, 60)],
    "hepb": [
        _dose("Dose 1 (Birth)", "Birth", 0, 1),
        _dose("Dose 2 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 12),
    ],
    "opv": [
        _dose("Birth (OPV 0)", "Birth", 0, 1, 1),
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 2 (10w)", "10 weeks", 2.5, 5),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 12),
        _dose("Booster (16–24m)", "16–24 months", 16, 24),
    ],
    "ipv": [
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 2 (14w)", "14 weeks", 3.5, 12),
        _dose("Dose 3 (9m)", "9 months", 9, 12),
    ],
    "dtap": [
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 2 (10w)", "10 weeks", 2.5, 5),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 12),
        _dose("Booster 1 (16–24m)", "16–24 months", 16, 24),
        _dose("Booster 2 (5–6y)", "5–6 years", 60, 72),
    ],
    "hib": [
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 2 (10w)", "10 weeks", 2.5, 5),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 12),
    ],
    "rotavirus": [
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3, 8),
        _dose("Dose 2 (10w)", "10 weeks", 2.5, 5, 8),
        _dose("Dose 3 (14w)", "14 weeks", 3.5, 8, 8),
    ],
    "pcv": [
        _dose("Dose 1 (6w)", "6 weeks", 1.5, 3),
        _dose("Dose 2 (14w)", "14 weeks", 3.5, 12),
        _dose("Booster (9m)", "9 months", 9, 12),
    ],
    "mmr": [
        _dose("MR Dose 1 (9–12m)", "9–12 months", 9, 12),
        _dose("MR Dose 2 (16–24m)", "16–24 months", 16, 24),
    ],
    "tdap": [
        _dose("Td (10y)", "10 years", 120, 144),
        _dose("Td (16y)", "16 years", 192, 204),
    ],
}

_PEDIATRIC_SCHEDULES = {"iap": _IAP_SCHEDULE, "uip": _UIP_SCHEDULE}
_PEDIATRIC_LABELS = {
    "iap": "IAP India (Pediatric)",
    "uip": "UIP India (National)",
}
_ADULT_LABEL = "India Adult Immunization"

# Recurring (seasonal / booster) rules: antigen -> (interval days, soon window,
# overdue beyond the interval?).
_RECURRING = {
    "influenza": (_ANNUAL_DAYS, _FLU_SOON_DAYS, False),
    "tdap": (_TEN_YEAR_DAYS, _TDAP_SOON_DAYS, True),
}
_RECURRING_LABELS = {
    "influenza": ("Annual dose", "Every year"),
    "tdap": ("Booster (every 10 years)", "Every 10 years"),
}

# Adult series: antigen -> (milestones, minimum age in months or None).
_ADULT_SERIES: dict[str, list[dict]] = {
    "hepb": [
        _dose("Dose 1", "Any time", 0),
        _dose("Dose 2", "1 month after Dose 1", 0),
        _dose("Dose 3", "6 months after Dose 1", 0),
    ],
    "pneumococcal_adult": [_dose("Dose 1 (50+)", "50 years and older", 600)],
    "shingles": [
        _dose("Dose 1 (50+)", "50 years and older", 600),
        _dose("Dose 2", "2–6 months after Dose 1", 600),
    ],
}
_ADULT_MIN_AGE = {"pneumococcal_adult": _FIFTY_YEARS_MONTHS, "shingles": _FIFTY_YEARS_MONTHS}
_ADULT_ANTIGEN_ORDER = ("influenza", "tdap", "hepb", "pneumococcal_adult", "shingles")

# Worst-active ranking for the antigen roll-up.
_STATUS_PRECEDENCE = ("overdue", "due", "due_soon", "upcoming", "past_window", "unknown")
_NEXT_DUE_RANK = {"overdue": 0, "due": 1, "due_soon": 2, "upcoming": 3}


# ---------------------------------------------------------------------------
# (B) Evaluator
# ---------------------------------------------------------------------------


def _verified(row) -> bool:
    return bool(_field(row, "verified"))


def _is_completed(row) -> bool:
    return _verified(row) and str(_field(row, "status") or "").lower() == "completed"


def _dose_sort_key(row) -> tuple:
    day = _text(_field(row, "administered_on")) or ""
    return (0 if day else 1, day, int(_field(row, "id", 0) or 0))


def _record_view(row) -> dict:
    data = dict(row) if not isinstance(row, dict) else dict(row)
    data.pop("antigens_json", None)
    data["antigens"] = parse_antigens(row)
    data["verified"] = _verified(row)
    return data


def _compact_record(row) -> dict:
    return {
        "id": _field(row, "id"),
        "vaccine_name": _text(_field(row, "vaccine_name")) or "",
        "brand_name": _text(_field(row, "brand_name")),
        "dose_label": _text(_field(row, "dose_label")),
        "administered_on": _text(_field(row, "administered_on")),
        "status": str(_field(row, "status") or "").lower(),
        "verified": _verified(row),
        "document_id": _text(_field(row, "document_id")),
    }


def _worst_status(statuses) -> str:
    for candidate in _STATUS_PRECEDENCE:
        if candidate in statuses:
            return candidate
    return "up_to_date"


def _milestone_status(
    *, satisfied: bool, age_months: float | None, milestone: dict
) -> str:
    if satisfied:
        return "completed"
    if age_months is None:
        return "unknown"
    max_age = milestone["max_age_months"]
    if max_age is not None and age_months > max_age:
        return "past_window"
    window_end = milestone["window_end_months"]
    if window_end is not None and age_months > window_end:
        return "overdue"
    recommended = milestone["recommended_age_months"]
    if age_months >= recommended:
        return "due"
    if age_months >= recommended - 1.0:
        return "due_soon"
    return "upcoming"


def _expected_date(exact_dob: date | None, months: float) -> str | None:
    if exact_dob is None:
        return None
    return (exact_dob + timedelta(days=round(months * _DAYS_PER_MONTH))).isoformat()


def _recurring_state(
    last_on: date | None, today: date, interval_days: int, soon_days: int, overdue: bool
) -> str:
    """``up_to_date`` / ``due_soon`` / ``due`` / ``overdue`` for a repeating dose."""
    if last_on is None:
        return "due"
    days = (today - last_on).days
    if days > interval_days:
        return "overdue" if overdue else "due"
    if days >= interval_days - soon_days:
        return "due_soon"
    return "up_to_date"


def _series_status(antigen: str, milestones: list[dict], age_months, exact_dob, doses) -> dict:
    """Assign completed doses to milestones in order and score what is left."""
    out: list[dict] = []
    unsatisfied: list[str] = []
    for index, milestone in enumerate(milestones):
        row = doses[index] if index < len(doses) else None
        status = _milestone_status(
            satisfied=row is not None, age_months=age_months, milestone=milestone
        )
        if status != "completed":
            unsatisfied.append(status)
        out.append(
            {
                "dose_label": milestone["dose_label"],
                "age_label": milestone["age_label"],
                "status": status,
                "expected_date": _expected_date(
                    exact_dob, milestone["recommended_age_months"]
                ),
                "administered_on": _text(_field(row, "administered_on")) if row else None,
                "record_id": _field(row, "id") if row else None,
                "_recommended_age_months": milestone["recommended_age_months"],
            }
        )
    return {"milestones": out, "status": _worst_status(unsatisfied)}


def _recurring_view(
    antigen: str,
    today: date,
    age_months,
    doses,
    *,
    min_age_months: float | None = None,
) -> dict:
    interval_days, soon_days, overdue = _RECURRING[antigen]
    dose_label, age_label = _RECURRING_LABELS[antigen]

    dated = [
        row
        for row in doses
        if _parse_iso_day(_field(row, "administered_on")) is not None
    ]
    last_row = dated[-1] if dated else None
    last_on = _parse_iso_day(_field(last_row, "administered_on")) if last_row else None

    if age_months is None:
        status = "unknown"
    elif min_age_months is not None and age_months < min_age_months:
        status = "upcoming"
    else:
        status = _recurring_state(last_on, today, interval_days, soon_days, overdue)

    expected = (
        (last_on + timedelta(days=interval_days)).isoformat() if last_on else None
    )
    milestone_status = "completed" if status == "up_to_date" else status
    return {
        "milestones": [
            {
                "dose_label": dose_label,
                "age_label": age_label,
                "status": milestone_status,
                "expected_date": expected,
                "administered_on": _text(_field(last_row, "administered_on"))
                if last_row
                else None,
                "record_id": _field(last_row, "id") if last_row else None,
                "_recommended_age_months": float(min_age_months or 0),
            }
        ],
        "status": status,
    }


def evaluate_immunization_schedule(
    member: dict,
    immunizations: list[dict],
    schedule: str = "iap",
    today: date | None = None,
) -> dict:
    """Age-aware vaccination status for one member.

    ``schedule`` must be ``"iap"`` or ``"uip"`` (ValueError otherwise); it only
    selects the pediatric preset — an adult (>= 18 years) is always evaluated
    against the India adult schedule.
    """
    key = str(schedule or "").strip().lower()
    if key not in VACCINE_SCHEDULES:
        raise ValueError(
            f"schedule must be one of: {', '.join(VACCINE_SCHEDULES)}"
        )
    today = today or date.today()
    rows = list(immunizations or [])

    # --- age -----------------------------------------------------------------
    exact_dob = _parse_iso_day(_field(member, "date_of_birth"))
    approximate_dob = None
    dob_missing = exact_dob is None
    if exact_dob is None:
        birth_year = _field(member, "birth_year")
        if birth_year:
            try:
                approximate_dob = date(int(birth_year), 7, 1)
            except (TypeError, ValueError):
                approximate_dob = None
    dob = exact_dob or approximate_dob
    age_months = (today - dob).days / _DAYS_PER_MONTH if dob else None
    if age_months is None:
        age_group = "unknown"
    elif age_months < _PEDIATRIC_MAX_MONTHS:
        age_group = "pediatric"
    else:
        age_group = "adult"

    # --- doses ---------------------------------------------------------------
    completed_rows: list[dict] = []
    for row in rows:
        if _is_completed(row):
            completed_rows.append(row)
    completed_rows.sort(key=_dose_sort_key)

    def _doses_for(antigen: str) -> list[dict]:
        return [row for row in completed_rows if antigen in parse_antigens(row)]

    def _records_for(antigen: str) -> list[dict]:
        out = [row for row in rows if antigen in parse_antigens(row)]
        out.sort(key=_dose_sort_key, reverse=True)
        return [_compact_record(row) for row in out]

    # --- schedule selection --------------------------------------------------
    antigens: list[dict] = []
    active_antigens: set[str] = set()
    if age_group == "adult":
        schedule_label = _ADULT_LABEL
        for antigen in _ADULT_ANTIGEN_ORDER:
            min_age = _ADULT_MIN_AGE.get(antigen)
            if min_age is not None and (age_months is None or age_months < min_age):
                continue
            doses = _doses_for(antigen)
            if antigen in _RECURRING:
                view = _recurring_view(antigen, today, age_months, doses)
                recurring = True
            else:
                # An adult series has no age-based expected date.
                view = _series_status(
                    antigen, _ADULT_SERIES[antigen], age_months, None, doses
                )
                recurring = False
            active_antigens.add(antigen)
            antigens.append(
                _antigen_payload(antigen, view, recurring, doses, _records_for(antigen))
            )
    else:
        schedule_label = _PEDIATRIC_LABELS[key]
        table = _PEDIATRIC_SCHEDULES[key]
        for antigen, milestones in table.items():
            doses = _doses_for(antigen)
            view = _series_status(antigen, milestones, age_months, exact_dob, doses)
            active_antigens.add(antigen)
            antigens.append(
                _antigen_payload(antigen, view, False, doses, _records_for(antigen))
            )
        # Seasonal influenza starts at 6 months and repeats every year.
        doses = _doses_for("influenza")
        view = _recurring_view(
            "influenza", today, age_months, doses, min_age_months=6.0
        )
        active_antigens.add("influenza")
        antigens.append(
            _antigen_payload("influenza", view, True, doses, _records_for("influenza"))
        )

    # --- roll-ups ------------------------------------------------------------
    counts = {
        "up_to_date": 0,
        "due": 0,
        "due_soon": 0,
        "overdue": 0,
        "upcoming": 0,
        "pending_review": sum(1 for row in rows if not _verified(row)),
        "total_recorded": len(rows),
    }
    next_candidates: list[dict] = []
    for entry in antigens:
        status = entry["status"]
        if status in counts:
            counts[status] += 1
        for milestone in entry["milestones"]:
            if milestone["status"] not in _NEXT_DUE_RANK:
                continue
            next_candidates.append(
                {
                    "antigen": entry["antigen"],
                    "label": entry["label"],
                    "dose_label": milestone["dose_label"],
                    "age_label": milestone["age_label"],
                    "status": milestone["status"],
                    "expected_date": milestone["expected_date"],
                    "_rank": _NEXT_DUE_RANK[milestone["status"]],
                    "_age": milestone.get("_recommended_age_months", 0.0),
                }
            )
    next_candidates.sort(
        key=lambda item: (
            item["_rank"],
            item["_age"],
            item["expected_date"] or "9999-99-99",
            item["antigen"],
        )
    )
    next_due = [
        {key_: value for key_, value in item.items() if not key_.startswith("_")}
        for item in next_candidates[:4]
    ]

    other_records = [
        _record_view(row)
        for row in rows
        if not (set(parse_antigens(row)) & active_antigens)
    ]
    other_records.sort(key=_dose_sort_key, reverse=True)

    # Internal sort keys never leave this function.
    for entry in antigens:
        entry["milestones"] = [
            {key_: value for key_, value in milestone.items() if not key_.startswith("_")}
            for milestone in entry["milestones"]
        ]

    return {
        "member_id": _field(member, "id") or _field(member, "member_id"),
        "schedule": key,
        "schedule_label": schedule_label,
        "age_group": age_group,
        "age_months": None if age_months is None else round(age_months, 1),
        "dob_missing": dob_missing,
        "counts": counts,
        "next_due": next_due,
        "antigens": antigens,
        "other_records": other_records,
    }


def _antigen_payload(antigen, view, recurring, doses, records) -> dict:
    return {
        "antigen": antigen,
        "label": ANTIGEN_LABELS.get(antigen, antigen.replace("_", " ").title()),
        "description": ANTIGEN_DESCRIPTIONS.get(antigen, ""),
        "status": view["status"],
        "recurring": recurring,
        "completed_doses": len(doses),
        "expected_doses": len(view["milestones"]),
        "milestones": view["milestones"],
        "records": records,
    }
