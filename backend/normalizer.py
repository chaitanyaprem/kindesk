"""Deterministic normalization for KinDesk (Linux Edition).

Pure-Python, curated, offline — the LLM NEVER supplies LOINC codes or unit
conversions; everything here is decided deterministically from a catalog of
92 clinical biomarkers with verified LOINC + UCUM codes (cross-checked against
the NLM/Regenstrief "LOINC Top 2000++ Lab Observations" list and loinc.org),
Indian lab synonyms (TLC, PCV, FBS, PPBS, SGPT, SGOT, ...), Indian drug brands
(Crocin, Dolo, Thyronorm, Glycomet, Telma, Shelcal, ...), Indian date formats
(DD/MM/YYYY — 03/04/2026 is always 3 April), and given-name patient-mismatch
detection that catches shared family surnames.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Text/unit normalization helpers
# ---------------------------------------------------------------------------

_PUNCT_RE = re.compile(r"[^\w\s]+")
_WS_RE = re.compile(r"\s+")
_MICRO_RE = re.compile(r"[\u00b5\u03bc]")  # µ and μ -> u
_PAREN_RE = re.compile(r"\([^)]*\)")
_PAREN_CONTENT_RE = re.compile(r"\(([^)]*)\)")
# Clinical qualifiers inside parentheses identify WHICH test is meant, so they
# must never be stripped ("Bilirubin (Direct)" != "Bilirubin").
_QUALIFIER_RE = re.compile(
    r"\b(?:free|total|direct|indirect|fasting|pp|post|random|absolute|hdl|ldl"
    r"|vldl|pm|evening|urine|serum|plasma|ionized|reverse|ratio|a|b|1c)\b",
    re.IGNORECASE,
)
# Head gate for _name_variants: identity qualifiers only. "RANDOM" specifies
# the specimen state, not which analyte ("URINE KETONES (RANDOM)" is still
# the urine-ketones test), so it must not withhold the bare head.
_HEAD_GATE_RE = re.compile(
    r"\b(?:free|total|direct|indirect|fasting|pp|post|absolute|hdl|ldl"
    r"|vldl|pm|evening|urine|serum|plasma|ionized|reverse|ratio|a|b|1c)\b",
    re.IGNORECASE,
)
_REF_SUFFIXES = (" test", " level", " levels", " serum", " profile", " panel", " count")
_CANDIDATE_SPLIT_RE = re.compile(r"\s*[,;]\s*|\s+-\s+")


def normalize_text(raw: str | None) -> str:
    """Lowercase, strip punctuation to single spaces, collapse whitespace."""
    if not raw:
        return ""
    s = _PUNCT_RE.sub(" ", str(raw).lower())
    return _WS_RE.sub(" ", s).strip()


def _normalize_unit(unit: str | None) -> str:
    if not unit:
        return ""
    s = _MICRO_RE.sub("u", str(unit).strip().lower())
    s = s.replace("%", "%")
    s = _WS_RE.sub(" ", s).strip()
    # Legacy Indian/US lab shorthand.
    aliases = {
        "mg%": "mg/dl",
        "g%": "g/dl",
        # "mg/day" is NOT folded globally: it is a genuine 24-h excretion
        # unit; apob carries its own mg/day conversion instead.
        "mg/dl ": "mg/dl",
        "umol/l": "umol/l",
        "micromol/l": "umol/l",
        "mmol/l": "mmol/l",
        "nmol/l": "nmol/l",
        "pmol/l": "pmol/l",
        "meq/l": "meq/l",
        "ui/u": "ui/ml",
        "u/u": "u/ml",
        "u/l": "u/l",
        "iu/ml": "iu/ml",
        "ui/ml": "iu/ml",
        "iu/l": "iu/l",
        "ui/l": "iu/l",
        # 1 mIU/mL = 1000 uIU/mL — NEVER alias mIU/mL to uIU/mL (1000x bug);
        # 1 mIU/L == 1 uIU/mL.
        "miu/ml": "miu/ml",
        "miu/l": "miu/l",
        "u iu/ml": "uiu/ml",
        "uiu/ml": "uiu/ml",
        "mcg/dl": "ug/dl",
        "microgram/dl": "ug/dl",
        "ug/l": "ug/l",
        "ng/ml": "ng/ml",
        "pg/ml": "pg/ml",
        "ng/dl": "ng/dl",
        "ug/dl": "ug/dl",
        "g/l": "g/l",
        "mg/l": "mg/l",
        "mm/h": "mm/h",
        "mmol/mol": "mmol/mol",
        "fl": "fl",
        "10*3/ul": "10*3/ul",
        "10*6/ul": "10*6/ul",
        "k/ul": "10*3/ul",
        "m/ul": "10*6/ul",
        "m/uL": "10*6/ul",
        # Indian hematology shorthand (SRL / Thyrocare / Metropolis prints).
        "/cumm": "/ul",
        "cells/cumm": "/ul",
        "cells/mm3": "/ul",
        "/mm3": "/ul",
        "/ul": "/ul",
        "cells/ul": "/ul",
        "cumm": "/ul",
        "lakhs/cumm": "lakhs/ul",
        "lakh/cumm": "lakhs/ul",
        "lakhs/ul": "lakhs/ul",
        "lakh/ul": "lakhs/ul",
        "lakhs/mm3": "lakhs/ul",
        "mill/cumm": "10*6/ul",
        "million/cumm": "10*6/ul",
        "mill/mm3": "10*6/ul",
        "mill/ul": "10*6/ul",
        "10^6/ul": "10*6/ul",
        "thou/cumm": "10*3/ul",
        "thous/cumm": "10*3/ul",
        "thou/ul": "10*3/ul",
        "10^3/ul": "10*3/ul",
    }
    return aliases.get(s, s)


_UNIT_HPF = frozenset(("/hpf", "hpf", "cells/hpf", "perhpf", "/hp"))
_UNIT_LPF = frozenset(("/lpf", "lpf", "cells/lpf", "perlpf"))


def urine_microscopy_remap(canonical_key: str, unit: str | None) -> str:
    """Map blood-cell keys onto their urine counterparts for microscopy units.

    /hpf and /lpf counts measure the same cell type in urine, not blood; the
    remap is shared with merge dedup so both see one measurement identity.
    """
    u = re.sub(r"\s*/\s*", "/", _normalize_unit(unit)).replace(" ", "")
    if u in _UNIT_HPF:
        return {"rbc": "urine_rbc", "wbc": "pus_cells"}.get(
            canonical_key, canonical_key
        )
    if u in _UNIT_LPF:
        return {"rbc": "urine_rbc"}.get(canonical_key, canonical_key)
    return canonical_key


# ---------------------------------------------------------------------------
# Catalog model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BiomarkerEntry:
    canonical_key: str
    display_name: str
    loinc_code: str
    canonical_unit: str
    ucum_code: str
    aliases: tuple[str, ...]
    # "default" is mandatory; "male"/"female" optional. Bounds may be None for
    # one-sided intervals (e.g. HbA1c (None, 5.7) means "< 5.7 is normal").
    ref_ranges: dict = field(default_factory=dict)
    visual_bounds: tuple[float, float] = (0.0, 1.0)
    # Normalized unit string -> (scale, offset): canonical = value * scale + offset.
    conversions: dict = field(default_factory=dict)


def _entry(
    key: str,
    display: str,
    loinc: str,
    unit: str,
    ucum: str,
    aliases: tuple[str, ...],
    default: tuple,
    visual: tuple,
    male: tuple | None = None,
    female: tuple | None = None,
    conversions: dict | None = None,
) -> BiomarkerEntry:
    refs: dict = {"default": default}
    if male is not None:
        refs["male"] = male
    if female is not None:
        refs["female"] = female
    return BiomarkerEntry(
        canonical_key=key,
        display_name=display,
        loinc_code=loinc,
        canonical_unit=unit,
        ucum_code=ucum,
        aliases=aliases,
        ref_ranges=refs,
        visual_bounds=visual,
        conversions=conversions or {},
    )


# Shared conversion factors (scale, offset) — canonical = value * scale + offset.
_GLU_MG_DL = {"mmol/l": (18.0182, 0.0)}
_CHOL_MG_DL = {"mmol/l": (38.67, 0.0)}
_TG_MG_DL = {"mmol/l": (88.57, 0.0)}
_UMOL_MG_DL_CREAT = {"umol/l": (1 / 88.4, 0.0)}
_UMOL_MG_DL_URATE = {"umol/l": (1 / 59.48, 0.0)}
_UMOL_MG_DL_BILI = {"umol/l": (1 / 17.104, 0.0)}
_MMEQ_ID = {"meq/l": (1.0, 0.0)}
_CRP_MG_L = {"mg/l": (0.1, 0.0)}
_CELL_COUNT_10X3 = {"/ul": (0.001, 0.0), "lakhs/ul": (100.0, 0.0)}
_G_PER_DL = {"g/l": (0.1, 0.0)}

BIOMARKER_CATALOG: tuple[BiomarkerEntry, ...] = (
    # -- CBC & Hematology (20) --------------------------------------------
    _entry("hemoglobin", "Hemoglobin", "718-7", "g/dL", "g/dL",
           ("hb", "hgb", "haemoglobin", "hemoglobin", "hb estimation"),
           (12.0, 16.0), (8.0, 20.0),
           male=(13.0, 17.5), female=(12.0, 15.5),
           conversions={"g/l": (0.1, 0.0)}),
    _entry("hematocrit", "Hematocrit (PCV)", "20570-8", "%", "%",
           ("hct", "pcv", "packed cell volume", "haematocrit", "pcv %"),
           (36.0, 46.0), (20.0, 65.0),
           male=(40.0, 50.0), female=(36.0, 46.0)),
    _entry("rbc", "RBC Count", "789-8", "10*6/uL", "10*6/uL",
           ("rbc count", "erythrocyte count", "erythrocytes", "red blood cells", "red cell count"),
           (4.0, 5.5), (3.0, 7.0),
           male=(4.5, 5.9), female=(4.0, 5.2)),
    _entry("wbc", "WBC / TLC", "6690-2", "10*3/uL", "10*3/uL",
           ("tlc", "total leucocyte count", "total leukocyte count", "leukocytes",
            "white blood cells", "wbc count", "leucocyte count"),
           (4.0, 11.0), (2.0, 20.0),
           conversions=dict(_CELL_COUNT_10X3)),
    # Urine microscopy RBC is a DIFFERENT measurement than the blood count
    # (1 /hpf vs 4.92 10*6/uL) — trends must never mix the two.
    _entry("urine_rbc", "Urine RBC", "5808-1", "/hpf", "/hpf",
           ("urine rbc", "urine erythrocytes", "urine rbc count", "rbc hpf",
            "erythrocytes hpf", "urine microscopy rbc", "rbc per hpf",
            "rbc urine"),
           (0.0, 2.0), (0.0, 2.0)),
    _entry("platelets", "Platelet Count", "26515-7", "10*3/uL", "10*3/uL",
           ("plt", "platelet count", "thrombocytes", "platelets"),
           (150.0, 400.0), (50.0, 600.0),
           conversions=dict(_CELL_COUNT_10X3)),
    _entry("mcv", "MCV", "787-2", "fL", "fL",
           ("mean corpuscular volume", "mcv"),
           (80.0, 100.0), (60.0, 120.0)),
    _entry("mch", "MCH", "785-6", "pg", "pg",
           ("mean corpuscular hemoglobin", "mean corpuscular haemoglobin", "mch"),
           (27.0, 33.0), (20.0, 40.0)),
    _entry("mchc", "MCHC", "786-4", "g/dL", "g/dL",
           ("mean corpuscular hemoglobin concentration", "mean corpuscular haemoglobin concentration", "mchc"),
           (32.0, 36.0), (25.0, 40.0)),
    _entry("rdw", "RDW", "788-0", "%", "%",
           ("red cell distribution width", "rdw cv", "erythrocyte distribution width", "rdw"),
           (11.5, 14.5), (10.0, 20.0)),
    _entry("neutrophils_pct", "Neutrophils %", "26511-6", "%", "%",
           ("neutrophils", "neutrophil %", "neut %", "polymorphs", "neutrophils %", "polymorphs %"),
           (40.0, 75.0), (10.0, 90.0)),
    _entry("lymphocytes_pct", "Lymphocytes %", "26478-8", "%", "%",
           ("lymphocytes", "lymphocyte %", "lymph %", "lymphocytes %"),
           (20.0, 40.0), (10.0, 60.0)),
    _entry("monocytes_pct", "Monocytes %", "26485-3", "%", "%",
           ("monocytes", "monocyte %", "mono", "monocytes %"),
           (2.0, 10.0), (0.0, 20.0)),
    _entry("eosinophils_pct", "Eosinophils %", "26450-7", "%", "%",
           ("eosinophils", "eosinophil %", "eos", "eosinophils %", "eosino"),
           (1.0, 6.0), (0.0, 20.0)),
    _entry("basophils_pct", "Basophils %", "30180-4", "%", "%",
           ("basophils", "basophil %", "baso", "basophils %"),
           (0.0, 1.0), (0.0, 5.0)),
    _entry("anc", "Absolute Neutrophil Count", "26499-4", "10*3/uL", "10*3/uL",
           ("absolute neutrophil count", "anc", "neutrophils absolute", "neutrophil count"),
           (1.5, 8.0), (0.5, 15.0),
           conversions=dict(_CELL_COUNT_10X3)),
    _entry("alc", "Absolute Lymphocyte Count", "26474-7", "10*3/uL", "10*3/uL",
           ("absolute lymphocyte count", "alc", "lymphocytes absolute"),
           (1.0, 4.0), (0.3, 10.0),
           conversions=dict(_CELL_COUNT_10X3)),
    _entry("aec", "Absolute Eosinophil Count", "26449-9", "10*3/uL", "10*3/uL",
           ("absolute eosinophil count", "aec", "eosinophils absolute"),
           (0.0, 0.5), (0.0, 3.0),
           conversions=dict(_CELL_COUNT_10X3)),
    _entry("mpv", "MPV", "32623-1", "fL", "fL",
           ("mean platelet volume", "platelet mean volume", "mpv"),
           (7.5, 11.5), (5.0, 15.0)),
    _entry("esr", "ESR", "4537-7", "mm/h", "mm/h",
           ("erythrocyte sedimentation rate", "sed rate", "esment", "esr"),
           (0.0, 20.0), (0.0, 100.0),
           male=(0.0, 15.0), female=(0.0, 20.0)),
    _entry("reticulocytes", "Reticulocyte Count", "17849-1", "%", "%",
           ("retic count", "reticulocyte count", "retics", "reticulocyte %", "retic %"),
           (0.5, 2.5), (0.1, 8.0)),
    # -- Glycemic & Metabolic (7) ------------------------------------------
    _entry("hba1c", "HbA1c", "4548-4", "%", "%",
           ("a1c", "glycated hemoglobin", "glycosylated hemoglobin", "hba1c %",
            "glycated haemoglobin", "a1c %", "hg a1c", "hemoglobin a1c"),
           (None, 5.7), (3.5, 14.0),
           conversions={"mmol/mol": (0.09148, 2.152)}),
    _entry("glucose_fasting", "Fasting Glucose (FBS)", "1558-6", "mg/dL", "mg/dL",
           ("fbs", "fasting blood sugar", "fasting glucose", "glucose fasting",
            "fasting blood glucose", "fbg", "fasting serum glucose"),
           (70.0, 100.0), (40.0, 400.0),
           conversions=dict(_GLU_MG_DL)),
    _entry("glucose_pp", "Post-Prandial Glucose (PPBS)", "16915-1", "mg/dL", "mg/dL",
           ("ppbs", "post prandial blood sugar", "pp glucose", "postprandial glucose",
            "glucose pp", "post prandial glucose", "2 hour post prandial"),
           (None, 140.0), (40.0, 400.0),
           conversions=dict(_GLU_MG_DL)),
    _entry("glucose_random", "Random Glucose (RBS)", "2345-7", "mg/dL", "mg/dL",
           ("rbs", "random blood sugar", "random glucose", "casual glucose", "glucose random"),
           (None, 140.0), (40.0, 400.0),
           conversions=dict(_GLU_MG_DL)),
    _entry("insulin_fasting", "Fasting Insulin", "20448-7", "uIU/mL", "u[IU]/mL",
           ("insulin", "fasting insulin", "serum insulin", "insulin fasting"),
           (2.0, 25.0), (0.0, 100.0),
           conversions={"pmol/l": (1.0 / 6.945, 0.0), "miu/l": (1.0, 0.0)}),
    _entry("c_peptide", "C-Peptide", "1986-9", "ng/mL", "ng/mL",
           ("c peptide", "peptide c", "connecting peptide", "c-peptide"),
           (1.1, 4.4), (0.2, 8.0)),
    _entry("glucose_eag", "Estimated Average Glucose (eAG)", "27353-2", "mg/dL", "mg/dL",
           ("eag", "estimated average glucose", "avg glucose", "average glucose"),
           (None, 126.0), (50.0, 300.0),
           conversions=dict(_GLU_MG_DL)),
    # -- Lipid Panel (9) ----------------------------------------------------
    _entry("cholesterol_total", "Total Cholesterol", "2093-3", "mg/dL", "mg/dL",
           ("tc", "total cholesterol", "cholesterol", "cholesterol total", "serum cholesterol"),
           (None, 200.0), (100.0, 400.0),
           conversions=dict(_CHOL_MG_DL)),
    _entry("ldl_cholesterol", "LDL Cholesterol", "13457-7", "mg/dL", "mg/dL",
           ("ldl", "ldl cholesterol", "ldl direct", "ldl calculated",
            "cholesterol ldl"),
           (None, 100.0), (50.0, 250.0),
           conversions=dict(_CHOL_MG_DL)),
    _entry("hdl_cholesterol", "HDL Cholesterol", "2085-9", "mg/dL", "mg/dL",
           ("hdl", "hdl cholesterol", "hdl direct", "cholesterol hdl"),
           (40.0, None), (20.0, 120.0),
           male=(40.0, None), female=(50.0, None),
           conversions=dict(_CHOL_MG_DL)),
    _entry("triglycerides", "Triglycerides", "2571-8", "mg/dL", "mg/dL",
           ("tg", "serum triglycerides", "triglycerides fasting", "triglyceride"),
           (None, 150.0), (50.0, 500.0),
           conversions=dict(_TG_MG_DL)),
    _entry("vldl_cholesterol", "VLDL Cholesterol", "2091-7", "mg/dL", "mg/dL",
           ("vldl", "vldl cholesterol"),
           (5.0, 40.0), (0.0, 100.0),
           conversions=dict(_CHOL_MG_DL)),
    _entry("non_hdl_cholesterol", "Non-HDL Cholesterol", "43396-1", "mg/dL", "mg/dL",
           ("non hdl", "nonhdl", "non hdl cholesterol", "nonhdl cholesterol"),
           (None, 130.0), (50.0, 250.0),
           conversions=dict(_CHOL_MG_DL)),
    _entry("apob", "Apolipoprotein B", "1884-6", "mg/dL", "mg/dL",
           ("apolipoprotein b", "apo b", "apob"),
           (60.0, 130.0), (30.0, 200.0),
           conversions={"mg/day": (1.0, 0.0)}),
    _entry("apoa1", "Apolipoprotein A-I", "1869-7", "g/L", "g/L",
           ("apolipoprotein a1", "apo a1", "apolipoprotein a-i", "apoa1"),
           (1.2, 1.8), (0.6, 2.5),
           conversions={"mg/dl": (0.01, 0.0)}),
    _entry("lipoprotein_a", "Lipoprotein(a)", "10835-7", "mg/dL", "mg/dL",
           ("lp(a)", "lpa", "lipoprotein a", "lipoprotein (a)"),
           (None, 30.0), (0.0, 120.0)),
    # -- Renal & Electrolytes (14) ------------------------------------------
    _entry("creatinine", "Serum Creatinine", "2160-0", "mg/dL", "mg/dL",
           ("serum creatinine", "creat", "creatinine serum", "s creatinine", "creatinine"),
           (0.6, 1.2), (0.3, 8.0),
           male=(0.7, 1.3), female=(0.6, 1.1),
           conversions=dict(_UMOL_MG_DL_CREAT)),
    _entry("egfr", "eGFR", "98979-8", "mL/min/1.73m²", "mL/min/{1.73_m2}",
           ("gfr", "estimated gfr", "egfr", "estimated glomerular filtration rate"),
           (60.0, None), (5.0, 130.0)),
    _entry("bun", "BUN", "3094-0", "mg/dL", "mg/dL",
           ("blood urea nitrogen", "urea nitrogen", "serum bun", "bun"),
           (7.0, 20.0), (3.0, 60.0),
           conversions={"mmol/l": (2.801, 0.0)}),
    _entry("urea", "Blood Urea", "3091-6", "mg/dL", "mg/dL",
           ("blood urea", "serum urea", "urea serum", "urea"),
           (15.0, 45.0), (5.0, 120.0),
           conversions={"mmol/l": (6.006, 0.0)}),
    _entry("uric_acid", "Uric Acid", "3084-1", "mg/dL", "mg/dL",
           ("serum uric acid", "urate", "sua", "uric acid"),
           (2.4, 7.0), (1.0, 12.0),
           male=(3.4, 7.0), female=(2.4, 6.0),
           conversions=dict(_UMOL_MG_DL_URATE)),
    _entry("sodium", "Sodium", "2951-2", "mmol/L", "mmol/L",
           ("na", "serum sodium", "sodium serum"),
           (135.0, 145.0), (120.0, 160.0),
           conversions=dict(_MMEQ_ID)),
    _entry("potassium", "Potassium", "2823-3", "mmol/L", "mmol/L",
           ("k", "serum potassium", "potassium serum"),
           (3.5, 5.1), (2.5, 7.0),
           conversions=dict(_MMEQ_ID)),
    _entry("chloride", "Chloride", "2075-0", "mmol/L", "mmol/L",
           ("cl", "serum chloride"),
           (98.0, 107.0), (85.0, 120.0),
           conversions=dict(_MMEQ_ID)),
    _entry("bicarbonate", "Bicarbonate / CO2", "2028-9", "mmol/L", "mmol/L",
           ("co2", "hco3", "bicarb", "carbon dioxide", "total co2",
            "serum bicarbonate", "co2 content"),
           (22.0, 29.0), (10.0, 40.0),
           conversions=dict(_MMEQ_ID)),
    _entry("calcium", "Calcium", "17861-6", "mg/dL", "mg/dL",
           ("ca", "serum calcium", "calcium serum"),
           (8.5, 10.5), (6.0, 13.0),
           conversions={"mmol/l": (4.008, 0.0)}),
    _entry("phosphorus", "Phosphorus", "2777-1", "mg/dL", "mg/dL",
           ("phosphate", "serum phosphorus", "inorganic phosphate", "serum phosphate"),
           (2.7, 4.5), (1.0, 8.0),
           conversions={"mmol/l": (3.097, 0.0)}),
    _entry("magnesium", "Magnesium", "19123-9", "mg/dL", "mg/dL",
           ("mg serum", "serum magnesium", "magnesium"),
           (1.7, 2.4), (0.8, 4.0),
           conversions={"mmol/l": (2.431, 0.0)}),
    _entry("uacr", "Urine Albumin-Creatinine Ratio", "14959-1", "mg/g", "mg/g{creat}",
           ("uacr", "urine albumin creatinine ratio", "albumin creatinine ratio",
            "acr", "microalbumin creatinine", "urine acr", "albumin/creatinine ratio"),
           (None, 30.0), (0.0, 300.0)),
    _entry("cystatin_c", "Cystatin C", "33863-2", "mg/L", "mg/L",
           ("cystatin c", "cys c", "cystatin c serum"),
           (0.5, 1.0), (0.2, 4.0)),
    # -- Liver Function / LFT (12) -------------------------------------------
    _entry("alt", "ALT / SGPT", "1742-6", "U/L", "U/L",
           ("sgpt", "alanine aminotransferase", "alt/sgpt", "alt"),
           (7.0, 50.0), (3.0, 200.0),
           male=(7.0, 55.0), female=(7.0, 45.0)),
    _entry("ast", "AST / SGOT", "1920-8", "U/L", "U/L",
           ("sgot", "aspartate aminotransferase", "ast"),
           (10.0, 40.0), (5.0, 200.0)),
    _entry("alp", "Alkaline Phosphatase", "6768-6", "U/L", "U/L",
           ("alkaline phosphatase", "alk phos", "alp"),
           (40.0, 129.0), (20.0, 400.0)),
    _entry("ggt", "GGT", "2324-2", "U/L", "U/L",
           ("gamma gt", "gtp", "gamma glutamyl transferase",
            "gamma glutamyl transpeptidase", "ggt"),
           (7.0, 45.0), (5.0, 300.0),
           male=(9.0, 48.0), female=(7.0, 38.0)),
    _entry("bilirubin_total", "Total Bilirubin", "1975-2", "mg/dL", "mg/dL",
           ("total bilirubin", "bilirubin", "tbil", "t.bil", "bilirubin total"),
           (0.1, 1.2), (0.0, 15.0),
           conversions=dict(_UMOL_MG_DL_BILI)),
    _entry("bilirubin_direct", "Direct Bilirubin", "1968-7", "mg/dL", "mg/dL",
           ("direct bilirubin", "conjugated bilirubin", "dbil", "d.bil",
            "bilirubin direct", "bilirubin conjugated",
            "bilirubin conjugated direct"),
           (0.0, 0.3), (0.0, 5.0),
           conversions=dict(_UMOL_MG_DL_BILI)),
    _entry("bilirubin_indirect", "Indirect Bilirubin", "1971-1", "mg/dL", "mg/dL",
           ("indirect bilirubin", "unconjugated bilirubin", "ibil", "i.bil",
            "bilirubin indirect"),
           (0.1, 0.8), (0.0, 10.0),
           conversions=dict(_UMOL_MG_DL_BILI)),
    _entry("total_protein", "Total Protein", "2885-2", "g/dL", "g/dL",
           ("serum protein", "tp", "total proteins", "total protein",
            "protein total"),
           (6.4, 8.3), (4.0, 10.0),
           conversions=dict(_G_PER_DL)),
    _entry("albumin", "Albumin", "1751-7", "g/dL", "g/dL",
           ("serum albumin",),
           (3.4, 5.4), (2.0, 6.0),
           conversions=dict(_G_PER_DL)),
    _entry("globulin", "Globulin", "2336-6", "g/dL", "g/dL",
           ("serum globulin",),
           (2.0, 3.5), (1.0, 6.0),
           conversions=dict(_G_PER_DL)),
    _entry("ag_ratio", "A/G Ratio", "1759-0", "ratio", "{ratio}",
           ("a/g ratio", "ag ratio", "albumin globulin ratio", "albumin/globulin ratio"),
           (1.2, 2.2), (0.5, 4.0)),
    _entry("ldh", "LDH", "2532-0", "U/L", "U/L",
           ("lactate dehydrogenase", "ldh serum", "serum ldh"),
           (120.0, 240.0), (50.0, 600.0)),
    # -- Thyroid Panel (7) ----------------------------------------------------
    _entry("tsh", "TSH", "3016-3", "mIU/L", "m[IU]/L",
           ("thyroid stimulating hormone", "thyrotropin", "tsh"),
           (0.4, 4.0), (0.05, 20.0),
           conversions={"uiu/ml": (1.0, 0.0)}),
    _entry("free_t4", "Free T4", "3024-7", "ng/dL", "ng/dL",
           ("ft4", "free thyroxine", "t4 free"),
           (0.8, 1.8), (0.3, 4.0),
           conversions={"pmol/l": (1 / 12.87, 0.0)}),
    _entry("free_t3", "Free T3", "3051-0", "pg/mL", "pg/mL",
           ("ft3", "free triiodothyronine", "t3 free"),
           (2.3, 4.2), (1.0, 8.0),
           conversions={"pmol/l": (1 / 1.536, 0.0)}),
    _entry("total_t4", "Total T4", "3026-2", "ug/dL", "ug/dL",
           ("t4", "thyroxine", "total thyroxine", "thyroxine t4 total"),
           (4.5, 12.0), (2.0, 20.0)),
    _entry("total_t3", "Total T3", "3053-6", "ng/dL", "ng/dL",
           ("t3", "triiodothyronine", "total t3"),
           (80.0, 200.0), (40.0, 300.0)),
    _entry("anti_tp_o", "Anti-TPO Antibodies", "8099-4", "IU/mL", "[IU]/mL",
           ("anti tp o", "tpo ab", "tpo antibodies", "thyroid peroxidase antibodies",
            "thyroperoxidase ab", "anti thyroid peroxidase", "tpo"),
           (None, 34.0), (0.0, 200.0)),
    _entry("anti_tg", "Anti-Thyroglobulin Antibodies", "8098-6", "IU/mL", "[IU]/mL",
           ("tga", "anti tg", "thyroglobulin antibodies", "anti thyroglobulin",
            "thyroglobulin ab"),
           (None, 40.0), (0.0, 200.0)),
    # -- Vitamins & Iron Studies (7) ------------------------------------------
    _entry("vitamin_d", "Vitamin D (25-OH)", "1989-3", "ng/mL", "ng/mL",
           ("25 oh vitamin d", "25-hydroxy vitamin d", "vitamin d", "calcidiol",
            "25 o h vitamin d", "vitamin d 25 oh", "25 hydroxy vitamin d"),
           (30.0, None), (5.0, 100.0),
           conversions={"nmol/l": (1 / 2.496, 0.0)}),
    _entry("vitamin_b12", "Vitamin B12", "2132-9", "pg/mL", "pg/mL",
           ("b12", "cobalamin", "vitamin b 12", "b 12"),
           (200.0, 900.0), (100.0, 1500.0),
           conversions={"pmol/l": (1.355, 0.0)}),
    _entry("folate", "Folate / Folic Acid", "2284-8", "ng/mL", "ng/mL",
           ("folic acid", "vitamin b9", "serum folate", "folic acid serum", "folate"),
           (3.0, 17.0), (1.0, 30.0),
           conversions={"nmol/l": (0.441, 0.0)}),
    _entry("ferritin", "Ferritin", "2276-4", "ng/mL", "ng/mL",
           ("serum ferritin",),
           (20.0, 300.0), (5.0, 1000.0),
           male=(30.0, 400.0), female=(13.0, 150.0),
           conversions={"pmol/l": (1 / 2.247, 0.0)}),
    _entry("serum_iron", "Serum Iron", "2498-4", "ug/dL", "ug/dL",
           ("iron", "fe", "serum iron", "iron serum"),
           (50.0, 170.0), (20.0, 250.0),
           male=(60.0, 170.0), female=(50.0, 170.0),
           conversions={"umol/l": (5.587, 0.0)}),
    _entry("tibc", "TIBC", "2500-7", "ug/dL", "ug/dL",
           ("total iron binding capacity", "iron binding capacity", "tibc"),
           (240.0, 450.0), (150.0, 600.0)),
    _entry("transferrin_saturation", "Transferrin Saturation", "2502-3", "%", "%",
           ("tsat", "transferrin saturation", "iron saturation", "ts %",
            "of saturation", "saturation"),
           (20.0, 50.0), (5.0, 90.0)),
    # -- Inflammatory, Cardiac & Endocrine/Markers (16) ------------------------
    _entry("hscrp", "hs-CRP", "30522-7", "mg/L", "mg/L",
           ("hs crp", "high sensitivity crp", "hypersensitive crp", "crp hs"),
           (None, 1.0), (0.0, 10.0),
           conversions={"mg/dl": (10.0, 0.0)}),
    _entry("crp", "CRP", "1988-5", "mg/dL", "mg/dL",
           ("c reactive protein", "crp"),
           (None, 1.0), (0.0, 10.0),
           conversions=dict(_CRP_MG_L)),
    _entry("homocysteine", "Homocysteine", "13965-9", "umol/L", "umol/L",
           ("hcy", "serum homocysteine", "homocysteine serum"),
           (5.0, 15.0), (2.0, 50.0)),
    _entry("troponin_i", "Troponin I", "10839-9", "ng/mL", "ng/mL",
           ("troponin", "ctni", "cardiac troponin i"),
           (None, 0.04), (0.0, 10.0),
           conversions={"ng/l": (0.001, 0.0), "pg/ml": (0.001, 0.0)}),
    _entry("bnp", "BNP", "30934-4", "pg/mL", "pg/mL",
           ("b type natriuretic peptide", "brain natriuretic peptide", "bnp"),
           (None, 100.0), (0.0, 1000.0)),
    _entry("nt_probnp", "NT-proBNP", "33762-6", "pg/mL", "pg/mL",
           ("nt probnp", "nt-probnp", "probnp", "ntprobnp", "n terminal pro bnp",
            "nt-pro bnp"),
           (None, 125.0), (0.0, 5000.0)),
    _entry("prolactin", "Prolactin", "2842-3", "ng/mL", "ng/mL",
           ("prl",),
           (3.0, 25.0), (1.0, 100.0),
           male=(2.0, 18.0), female=(3.0, 32.0)),
    _entry("testosterone_total", "Testosterone (Total)", "2986-8", "ng/dL", "ng/dL",
           ("testosterone", "total testosterone", "t level"),
           (200.0, 800.0), (50.0, 1500.0),
           male=(300.0, 1000.0), female=(15.0, 70.0),
           conversions={"nmol/l": (28.84, 0.0)}),
    _entry("cortisol_am", "Cortisol (AM)", "9813-7", "ug/dL", "ug/dL",
           ("cortisol", "am cortisol", "morning cortisol", "8am cortisol",
            "serum cortisol"),
           (6.0, 23.0), (2.0, 40.0),
           conversions={"nmol/l": (1.0 / 27.59, 0.0)}),
    _entry("psa", "PSA", "2857-1", "ng/mL", "ng/mL",
           ("prostate specific antigen", "psa total"),
           (None, 4.0), (0.0, 20.0)),
    _entry("cea", "CEA", "2039-6", "ng/mL", "ng/mL",
           ("carcinoembryonic antigen", "carcinoembryonic ag"),
           (None, 5.0), (0.0, 50.0),
           conversions={"ug/l": (1.0, 0.0)}),
    _entry("ca125", "CA-125", "10334-1", "U/mL", "[arb'U]/mL",
           ("ca 125", "cancer antigen 125", "ca-125"),
           (None, 35.0), (0.0, 200.0)),
    _entry("ca199", "CA 19-9", "24108-3", "U/mL", "[arb'U]/mL",
           ("ca 19-9", "ca 19 9", "ca19-9", "cancer antigen 19-9"),
           (None, 37.0), (0.0, 250.0)),
    _entry("amylase", "Amylase", "1798-8", "U/L", "U/L",
           ("serum amylase",),
           (30.0, 110.0), (10.0, 400.0)),
    _entry("lipase", "Lipase", "3040-3", "U/L", "U/L",
           ("serum lipase",),
           (13.0, 60.0), (5.0, 500.0)),
    _entry("ck", "Creatine Kinase (CK)", "2157-6", "U/L", "U/L",
           ("creatine kinase", "cpk", "serum ck", "total ck", "ck total",
            "creatine phosphokinase"),
           (30.0, 170.0), (10.0, 1000.0),
           male=(55.0, 170.0), female=(30.0, 145.0)),
    # -- Urinalysis (15) ------------------------------------------------------
    _entry("specific_gravity", "Urine Specific Gravity", "53326-5", "", "1",
           ("sp gravity", "sp gr", "specific gravity", "urine sg", "sg urine",
            "specific gravity urine", "urine specific gravity"),
           (1.002, 1.030), (1.0, 1.03)),
    _entry("urine_ph", "Urine pH", "50560-2", "", "pH",
           ("ph", "urine ph", "ph urine", "urinary ph", "ph of urine"),
           (5.0, 8.0), (4.5, 8.5)),
    _entry("urine_protein", "Urine Protein", "50561-0", "", "{qualitative}",
           ("urine protein", "protein urine", "urinary protein"),
           (None, None), (0.0, 1.0)),
    _entry("urine_glucose", "Urine Glucose", "53328-1", "", "{qualitative}",
           ("urine glucose", "glucose urine", "urine sugar", "ug"),
           (None, None), (0.0, 1.0)),
    _entry("urine_ketones", "Urine Ketones", "50557-8", "", "{qualitative}",
           ("urine ketones", "ketones urine", "ketones", "ketone bodies",
            "urine ketone bodies"),
           (None, None), (0.0, 1.0)),
    _entry("urine_bilirubin", "Urine Bilirubin", "53327-3", "", "{qualitative}",
           ("urine bilirubin", "bilirubin urine", "bil"),
           (None, None), (0.0, 1.0)),
    _entry("urine_urobilinogen", "Urine Urobilinogen", "50563-6", "",
           "{qualitative}",
           ("urobilinogen", "urobilinogen urine", "urine urobilinogen",
            "ubr", "ubg"),
           (None, None), (0.0, 1.0)),
    _entry("urine_nitrite", "Urine Nitrite", "50558-6", "", "{qualitative}",
           ("nitrite", "urine nitrite", "nitrites"),
           (None, None), (0.0, 1.0)),
    _entry("urine_leukocyte_esterase", "Urine Leukocyte Esterase", "60026-2",
           "", "{qualitative}",
           ("leukocyte esterase", "leucocyte esterase",
            "urine leukocyte esterase", "leukocyte esterase urine", "le est"),
           (None, None), (0.0, 1.0)),
    _entry("pus_cells", "Urine Pus Cells", "5821-4", "/hpf", "/hpf",
           ("pus cells", "pus cell", "urine pus cells", "leukocytes hpf",
            "urine leukocytes"),
           (0.0, 5.0), (0.0, 5.0)),
    _entry("epithelial_cells", "Urine Epithelial Cells", "5787-7", "/hpf",
           "/hpf",
           ("epithelial cells", "epithelial cell", "urine epithelial cells",
            "epi cells"),
           (0.0, 5.0), (0.0, 5.0)),
    _entry("urine_casts", "Urine Casts", "9842-6", "/lpf", "/lpf",
           ("casts", "urine casts", "cast", "hyaline casts"),
           (0.0, 2.0), (0.0, 2.0)),
    _entry("urine_crystals", "Urine Crystals", "38459-4", "/hpf", "/hpf",
           ("crystals", "urine crystals", "crystal"),
           (None, None), (0.0, 1.0)),
    _entry("urine_color", "Urine Color", "5778-6", "", "{qualitative}",
           ("colour", "color", "urine colour", "urine color"),
           (None, None), (0.0, 1.0)),
    _entry("urine_clarity", "Urine Clarity", "32167-9", "", "{qualitative}",
           ("transparency", "clarity", "urine clarity", "urine transparency",
            "urine appearance"),
           (None, None), (0.0, 1.0)),
)

_LOINC_RE = re.compile(r"^\d{4,5}-\d$")

# Alias index: normalized name/alias/display/canonical-key -> entry.
_ALIAS_INDEX: dict[str, BiomarkerEntry] = {}
for _e in BIOMARKER_CATALOG:
    _names = {_e.canonical_key.replace("_", " "), _e.display_name.lower(), *_e.aliases}
    for _n in _names:
        _ALIAS_INDEX[normalize_text(_n)] = _e
    # Common misspacing: "25 oh vitamin d" etc. are covered by aliases; also
    # index the loinc-less key with underscores removed entirely.
    _ALIAS_INDEX.setdefault(
        normalize_text(_e.canonical_key.replace("_", "")), _e
    )


def _lookup_normalized(n: str) -> BiomarkerEntry | None:
    """Alias-index hit for an already-normalized name, tolerating printed
    reference suffixes ("serum", "test", "level", ...)."""
    if n in _ALIAS_INDEX:
        return _ALIAS_INDEX[n]
    for suffix in _REF_SUFFIXES:
        stripped = n
        while stripped.endswith(suffix):
            stripped = stripped[: -len(suffix)].strip()
        if stripped and stripped in _ALIAS_INDEX:
            return _ALIAS_INDEX[stripped]
    return None


def _name_variants(raw: str):
    """Progressively simpler forms of a printed test name.

    Labs print one analyte under many shapes: "HBA1C, GLYCATED HEMOGLOBIN"
    (abbreviation first), "eGFR - ESTIMATED GLOMERULAR FILTRATION RATE"
    (abbreviation, dash, expansion), "R.D.W" / "SP. GRAVITY" (internal dots),
    "TRI-IODOTHYRONINE (T3, TOTAL)" (hyphenated abbreviation plus a
    qualifier-bearing annotation). Order matters: stripped forms of the WHOLE
    name come before generic split parts, so "H.D.L, CHOLESTEROL" resolves to
    HDL rather than to total cholesterol. A bare head is withheld when the
    annotation carries an identity qualifier ("PSA (FREE)" is not PSA), while
    the joined head+annotation form is tried first so "Bilirubin Conjugated
    (Direct)" still reaches its entry.
    """
    annotations = _PAREN_CONTENT_RE.findall(raw)
    qualified = any(
        _HEAD_GATE_RE.search(normalize_text(a) or "") for a in annotations
    )
    head = raw.split(" (", 1)[0].strip()
    if head and head != raw:
        for a in annotations:
            yield f"{head} {a}"
        if not qualified or "-" in head:
            yield head
            if "-" in head:
                yield head.replace("-", "")
    if "-" in raw:
        yield raw.replace("-", "")
    nodots = raw.replace(".", "").strip()
    if nodots and nodots != raw:
        yield nodots
    for part in _CANDIDATE_SPLIT_RE.split(raw):
        part = part.strip()
        if part and part != raw:
            yield part
            stripped = part.replace(".", "").replace("-", "")
            if stripped != part:
                yield stripped


def _specimen_mismatch(raw: str, entry: BiomarkerEntry) -> bool:
    """True when a urine print must not collapse onto a serum entry.

    "CALCIUM, URINE" and "URINE CALCIUM" are the same test; the split
    fallback would otherwise map both onto serum calcium via the bare token.
    """
    if "urine" not in normalize_text(raw).split(" "):
        return False
    return not (
        entry.canonical_key.startswith("urine_")
        or entry.canonical_key == "pus_cells"
    )


def lookup_biomarker(raw_name: str | None) -> BiomarkerEntry | None:
    """Deterministically map a raw (possibly LLM- or lab-printed) test name to
    a catalog entry. NEVER consults the LLM or external services.

    Parenthetical text is only stripped when it carries NO clinical qualifier:
    "Bilirubin (Direct)" must never collapse to Total Bilirubin, while
    "Vitamin D (Calcidiol)" may safely drop the annotation.
    """
    if not raw_name:
        return None
    raw = str(raw_name)
    n = normalize_text(raw)
    if not n:
        return None
    # Full normalized name first (parenthetical text intact).
    hit = _lookup_normalized(n)
    if hit is not None:
        return hit
    # Parenthetical fallback ONLY when the annotation is not a clinical
    # qualifier (free/total/direct/indirect/fasting/... change WHICH test).
    annotations = _PAREN_CONTENT_RE.findall(raw)
    if annotations and not any(
        _QUALIFIER_RE.search(normalize_text(a) or "") for a in annotations
    ):
        hit = _lookup_normalized(normalize_text(_PAREN_RE.sub(" ", raw)))
        if hit is not None:
            return hit
    # Printed-shape fallbacks: comma/semicolon/dash-separated halves,
    # annotation-free heads, hyphen- and dot-stripped forms.
    for variant in _name_variants(raw):
        hit = _lookup_normalized(normalize_text(variant))
        if hit is not None and not _specimen_mismatch(raw, hit):
            return hit
    return None


def get_entry(canonical_key: str) -> BiomarkerEntry | None:
    for e in BIOMARKER_CATALOG:
        if e.canonical_key == canonical_key:
            return e
    return None


def resolve_canonical_key(raw_name: str | None) -> str | None:
    """Map a raw lab/test name (or alias, e.g. 'FBS', 'SGPT', '25-OH vitamin D')
    to a catalog ``canonical_key``. Returns None for unknown names. Deterministic
    and offline — never consults the LLM."""
    if not raw_name:
        return None
    entry = lookup_biomarker(str(raw_name))
    return entry.canonical_key if entry else None


def _to_float(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    # Strip comparison prefixes LLMs sometimes embed ("<5.7", "> 13").
    s = re.sub(r"^(<=|>=|<|>|≈|~)\s*", "", s).replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def compute_visual_bar(
    entry: BiomarkerEntry | None,
    value_num: float | None,
    ref_low: float | None = None,
    ref_high: float | None = None,
) -> dict:
    """Range-bar geometry for UI: healthy band + marker position as percentages."""
    if entry is not None:
        vmin, vmax = float(entry.visual_bounds[0]), float(entry.visual_bounds[1])
    else:
        if value_num is None:
            vmin, vmax = 0.0, 1.0
        else:
            vmin = min(0.0, value_num)
            vmax = max(value_num * 2.0, 1.0)
    if vmax <= vmin:
        vmax = vmin + 1.0

    def pct(x: float | None) -> float | None:
        if x is None:
            return None
        return round((_clamp(float(x), vmin, vmax) - vmin) / (vmax - vmin) * 100.0, 1)

    return {
        "min": vmin,
        "max": vmax,
        "healthy_start_pct": (
            None
            if ref_low is None and ref_high is None
            else (pct(ref_low) if ref_low is not None else 0.0)
        ),
        "healthy_end_pct": (
            None
            if ref_low is None and ref_high is None
            else (pct(ref_high) if ref_high is not None else 100.0)
        ),
        "marker_pct": pct(value_num),
    }


def normalize_biomarker(
    raw_name: str | None,
    value_num,
    unit: str | None,
    *,
    sex_at_birth: str = "unspecified",
    ref_low=None,
    ref_high=None,
    ref_text: str | None = None,
    comparator: str | None = None,
    value_text: str | None = None,
) -> dict:
    """Deterministically normalize one extracted lab result.

    - Maps ``raw_name`` to the catalog entry (never trusts LLM-supplied LOINC).
    - Converts ``value_num`` (and printed ``ref_low``/``ref_high`` when the unit
      was converted) to the canonical unit; an unrecognized unit is preserved
      as printed (no UCUM, no catalog ref ranges) instead of being silently
      relabeled.
    - Computes ``status`` (normal|high|low|unknown) and ``visual_bar`` geometry.
    """
    entry = lookup_biomarker(raw_name)
    # Microscopy counts (/hpf, /lpf) measure the same cell type in urine, not
    # blood — keep them on their own canonical key so trends never mix
    # 1 /hpf with 4.92 10*6/uL.
    if entry is not None:
        key = urine_microscopy_remap(entry.canonical_key, unit)
        if key != entry.canonical_key:
            entry = get_entry(key) or entry

    # Comparator embedded in the value string ("< 60") — capture if absent.
    if comparator is None:
        cmp_src = value_num if isinstance(value_num, str) else value_text
        if isinstance(cmp_src, str):
            m = re.match(r"^\s*(<=|>=|<|>)", cmp_src)
            if m:
                comparator = m.group(1)

    raw_value = _to_float(value_num)
    if raw_value is None and isinstance(value_text, str):
        # value_text like "< 60" with no numeric value: capture the number.
        m = re.match(r"^\s*(?:<=|>=|<|>)\s*(\d+(?:\.\d+)?)\s*$", value_text)
        if m:
            raw_value = float(m.group(1))

    canonical_unit: str | None = None
    ucum_code: str | None = None
    converted = False
    unit_unconverted = False
    unit_norm = _normalize_unit(unit)

    if entry is not None:
        # Unitless markers (pH, specific gravity, qualitative dipstick) have
        # no canonical unit to convert to: keep the catalog refs whatever the
        # printed unit says, instead of demoting to unit_unconverted.
        if (
            unit_norm
            and entry.canonical_unit
            and unit_norm != _normalize_unit(entry.canonical_unit)
        ):
            conv = entry.conversions.get(unit_norm)
            if conv is not None:
                scale, offset = conv
                if raw_value is not None:
                    raw_value = round(raw_value * scale + offset, 10)
                rl = _to_float(ref_low)
                rh = _to_float(ref_high)
                if rl is not None:
                    ref_low = round(rl * scale + offset, 10)
                if rh is not None:
                    ref_high = round(rh * scale + offset, 10)
                converted = True
                canonical_unit = entry.canonical_unit
                ucum_code = entry.ucum_code
            else:
                # Unrecognized unit for this marker: NEVER silently relabel it
                # as the canonical unit (the 1000x class of bug). Keep the
                # printed unit, drop UCUM, and skip catalog ref ranges — they
                # are expressed in canonical units.
                canonical_unit = (unit or "").strip() or None
                ucum_code = None
                unit_unconverted = True
        else:
            canonical_unit = entry.canonical_unit
            ucum_code = entry.ucum_code
    else:
        # Unknown marker: keep the printed value/unit; no catalog refs.
        canonical_unit = (unit or "").strip() or None
        ucum_code = None

    # Reference range resolution.
    printed_low = _to_float(ref_low)
    printed_high = _to_float(ref_high)
    if printed_low is not None or printed_high is not None:
        low, high = printed_low, printed_high
    elif entry is not None and not unit_unconverted:
        sex = (sex_at_birth or "unspecified").lower()
        refs = entry.ref_ranges.get(sex) if sex in ("male", "female") else None
        low, high = refs if refs else entry.ref_ranges["default"]
    else:
        low, high = None, None

    # Status — never "normal" when both bounds are unknown.
    if raw_value is None or (low is None and high is None):
        status = "unknown"
    elif high is not None and (
        raw_value > high or (comparator == ">" and raw_value >= high)
    ):
        status = "high"
    elif low is not None and (
        raw_value < low or (comparator == "<" and raw_value <= low)
    ):
        status = "low"
    else:
        status = "normal"

    visual_bar = compute_visual_bar(entry, raw_value, low, high)

    return {
        "canonical_key": entry.canonical_key if entry else None,
        "display_name": entry.display_name if entry else (raw_name or None),
        "raw_name": raw_name,
        "loinc_code": entry.loinc_code if entry else None,
        "value_num": raw_value,
        "value_text": value_text,
        "comparator": comparator,
        "unit": canonical_unit,
        "ucum_code": ucum_code,
        "raw_value_num": _to_float(value_num),
        "raw_unit": unit,
        "ref_low": low,
        "ref_high": high,
        "ref_text": ref_text,
        "status": status,
        "visual_bar": visual_bar,
        "known": entry is not None,
        "converted": converted,
        "unit_unconverted": unit_unconverted,
    }


# ---------------------------------------------------------------------------
# Indian drug brand -> generic
# ---------------------------------------------------------------------------

_INDIAN_BRAND_TO_GENERIC: dict[str, str] = {
    "crocin": "paracetamol",
    "dolo": "paracetamol",
    "dolo 650": "paracetamol",
    "calpol": "paracetamol",
    "p 500": "paracetamol",
    "combiflam": "paracetamol+ibuprofen",
    "brufen": "ibuprofen",
    "disprin": "aspirin",
    "ecosprin": "aspirin",
    "augmentin": "amoxicillin+clavulanate",
    "moxikind cv": "amoxicillin+clavulanate",
    "clavam": "amoxicillin+clavulanate",
    "azithral": "azithromycin",
    "azee": "azithromycin",
    "cifran": "ciprofloxacin",
    "ciplox": "ciprofloxacin",
    "norflox": "norfloxacin",
    "pan": "pantoprazole",
    "pantocid": "pantoprazole",
    "pan 40": "pantoprazole",
    "razo": "rabeprazole",
    "razo d": "rabeprazole+domperidone",
    "omez": "omeprazole",
    "rantac": "ranitidine",
    "zincovit": "multivitamin",
    "becosules": "vitamin b complex",
    "shelcal": "calcium+vitamin d3",
    "calcimax": "calcium+vitamin d3",
    "uprise d3": "vitamin d3",
    "tayo 60k": "vitamin d3",
    "thyronorm": "levothyroxine",
    "eltroxin": "levothyroxine",
    "metformin": "metformin",
    "glycomet": "metformin",
    "glimulin": "glimepiride",
    "amaryl": "glimepiride",
    "telma": "telmisartan",
    "amlong": "amlodipine",
    "amlokind": "amlodipine",
    "atorva": "atorvastatin",
    "rosuvas": "rosuvastatin",
    "ecospirin av": "aspirin+atorvastatin",
}

_DOSE_SUFFIX_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|µg|ug|ml|gm|g|iu|units?)\b")


def normalize_drug_name(raw: str | None) -> str | None:
    """Normalize a drug name. Known Indian brands map to their generic; other
    names are returned lowercased/cleaned. The original is preserved by callers."""
    if raw is None:
        return None
    n = normalize_text(raw)
    if not n:
        return None
    cleaned = _WS_RE.sub(" ", _DOSE_SUFFIX_RE.sub("", n)).strip()
    if cleaned in _INDIAN_BRAND_TO_GENERIC:
        return _INDIAN_BRAND_TO_GENERIC[cleaned]
    first = cleaned.split(" ", 1)[0] if cleaned else ""
    if first in _INDIAN_BRAND_TO_GENERIC:
        return _INDIAN_BRAND_TO_GENERIC[first]
    return cleaned or n


# ---------------------------------------------------------------------------
# Indian date parsing
# ---------------------------------------------------------------------------

_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        [
            "jan", "feb", "mar", "apr", "may", "jun",
            "jul", "aug", "sep", "oct", "nov", "dec",
        ]
    )
}


def _iso(y: int, m: int, d: int) -> str | None:
    if not (1 <= m <= 12 and 1 <= d <= 31 and 1900 <= y <= 2100):
        return None
    try:
        import calendar

        if d > calendar.monthrange(y, m)[1]:
            return None
    except Exception:
        return None
    return f"{y:04d}-{m:02d}-{d:02d}"


def parse_indian_date(raw: str | None) -> str | None:
    """Parse document dates to ISO YYYY-MM-DD.

    Handles ISO ``YYYY-MM-DD``, Indian ``DD/MM/YYYY``, ``DD-MM-YYYY``,
    ``DD.MM.YYYY``, ``DD Mon YYYY``, ``Mon DD, YYYY``, unseparated
    ``15May2026`` and ``YYYYMMDD``/``DDMMYYYY``, month-precision partial dates
    (``2024-03``, ``March 2024`` — normalized to day ``01``), each optionally
    preceded by a harmless label prefix (``Date: 03/04/2026``) and followed by
    a time (``03/04/2026 08:30 AM``, ``14-05-2025 14:22:00``). Day-first is
    ALWAYS assumed for ambiguous numeric dates: ``03/04/2026`` is 3 April
    2026, never March 4.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    # Strip harmless leading label prefixes ("date:", "dated:", "collected on:",
    # "reported on:", "report date:", "sample date:" …).
    s = re.sub(r"^(?:dated|dates?|collected(?:\s+on)?|reported(?:\s+on)?|report\s+date|sample\s+date)\s*:?\s*", "", s, count=1, flags=re.IGNORECASE).strip()
    if not s:
        return None
    # ISO / YYYY-MM-DD (optionally followed by time).
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        return _iso(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    # DD Mon(th) YYYY (e.g. "03 Apr 2026", "3rd April 2026", "15May2026").
    m = re.match(r"^(\d{1,2})(?:st|nd|rd|th)?[\s\-/.]*([A-Za-z]{3,9})[\s\-/,]*(\d{2,4})", s)
    if m:
        mon = _MONTHS.get(m.group(2)[:3].lower())
        if mon:
            year = int(m.group(3))
            if year < 100:
                year += 2000
            return _iso(year, mon, int(m.group(1)))
        return None
    # Mon(th) DD, YYYY (e.g. "Apr 03, 2026", "April 3 2026").
    m = re.match(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{2,4})", s)
    if m:
        mon = _MONTHS.get(m.group(1)[:3].lower())
        if mon:
            year = int(m.group(3))
            if year < 100:
                year += 2000
            return _iso(year, mon, int(m.group(2)))
        return None
    # Numeric day-first: DD/MM/YYYY, DD-MM-YYYY, DD.MM.YYYY, DD MM YYYY
    # (separators must be consistent), optionally followed by time/comma.
    m = re.match(r"^(\d{1,2})([/.\-\s])(\d{1,2})\2(\d{2,4})(?=$|\s|T|,)", s)
    if m:
        day, mon, year = int(m.group(1)), int(m.group(3)), int(m.group(4))
        if year < 100:
            year += 2000
        return _iso(year, mon, day)
    # 8-digit separatorless dates: YYYYMMDD (preferred) or DDMMYYYY.
    m = re.match(r"^(\d{8})(?=$|\s|T|,)", s)
    if m:
        digits = m.group(1)
        y, mo, d = int(digits[0:4]), int(digits[4:6]), int(digits[6:8])
        if 1900 <= y <= 2100 and _iso(y, mo, d) is not None:
            return _iso(y, mo, d)
        y2, mo2, d2 = int(digits[4:8]), int(digits[2:4]), int(digits[0:2])
        if 1900 <= y2 <= 2100 and _iso(y2, mo2, d2) is not None:
            return _iso(y2, mo2, d2)
        return None
    # Month-precision partial dates (normalized to day 01).
    m = re.match(r"^(\d{4})[-/.](\d{1,2})(?=$|\s|T|,)", s)
    if m:
        year, mon = int(m.group(1)), int(m.group(2))
        if 1900 <= year <= 2100 and 1 <= mon <= 12:
            return _iso(year, mon, 1)
        return None
    m = re.match(r"^([A-Za-z]{3,9})\.?[\s\-/,]+(\d{4})(?=$|\s|,)", s)
    if m:
        mon = _MONTHS.get(m.group(1)[:3].lower())
        year = int(m.group(2))
        if mon and 1900 <= year <= 2100:
            return _iso(year, mon, 1)
        return None
    return None


def resolve_observed_on(raw: str | None, report_date: str | None) -> str | None:
    """Parse a row-level observed date, disambiguating M/D/Y vs D/M/Y prints.

    ``parse_indian_date`` is day-first everywhere else, but Smart-report page
    tables print the collection date US-style (``3/6/2024`` for 6 March) while
    the document header says ``2024-03-06``. The transposition rule applies
    ONLY to ambiguous numeric day-first prints; ISO and month-name parses are
    unambiguous and never rewritten. When the day-first reading is invalid
    (``6/13/2024``), the month-first reading is used instead of being lost.
    """
    s = str(raw or "").strip()
    parsed = parse_indian_date(s)
    if parsed is None:
        m = re.match(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})", s)
        if m and int(m.group(1)) <= 12:
            year = int(m.group(3))
            if year < 100:
                year += 2000
            return _iso(year, int(m.group(1)), int(m.group(2)))
        return None
    if not report_date or parsed == report_date:
        return parsed
    if not re.match(r"^\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}", s):
        return parsed
    y, mth, d = parsed.split("-")
    return report_date if f"{y}-{d}-{mth}" == report_date else parsed

# ---------------------------------------------------------------------------
# Patient mismatch detection (given-name focused)
# ---------------------------------------------------------------------------

_HONORIFIC_RE = re.compile(
    r"^(?:mr|mrs|ms|dr|shri|smt|master|miss|prof|ca|er)\.?\s+", re.IGNORECASE
)


def _name_tokens(name: str | None) -> list[str]:
    if not name:
        return []
    s = str(name).strip()
    prev = None
    while prev != s:
        prev = s
        s = _HONORIFIC_RE.sub("", s).strip()
    s = _PUNCT_RE.sub(" ", s.lower())
    return [t for t in _WS_RE.sub(" ", s).split(" ") if t]


def _given_names_match(a: str, b: str) -> bool:
    """Case-insensitive equality, initial match, or unambiguous prefix match."""
    if a == b:
        return True
    if len(a) == 1 and b.startswith(a):
        return True
    if len(b) == 1 and a.startswith(b):
        return True
    if len(a) >= 3 and b.startswith(a):
        return True
    if len(b) >= 3 and a.startswith(b):
        return True
    return False


def detect_patient_mismatch(
    extracted_name: str | None,
    member_name: str,
    *,
    former_names: Sequence[str] | None = None,
) -> tuple[bool, str | None]:
    """Compare GIVEN-NAME tokens specifically so shared family surnames
    (Priya Verma vs Aarav Verma) always trigger a mismatch,
    while the same given name (case-insensitive / initial / prefix) — matching
    either the member's current name or any recorded former/alternate name —
    does not.

    Returns ``(mismatch, explanation)`` — non-blocking; callers surface a banner.
    """
    if not extracted_name or not str(extracted_name).strip():
        return (False, None)
    ex_tokens = _name_tokens(extracted_name)
    if not ex_tokens:
        return (False, None)
    ex_given = ex_tokens[0]

    mb_tokens = _name_tokens(member_name)
    valid_former = [
        str(n).strip() for n in (former_names or ()) if n and str(n).strip()
    ]
    candidates = [t for t in (mb_tokens, *(_name_tokens(n) for n in valid_former)) if t]
    if not candidates:
        return (False, None)

    for cand_tokens in candidates:
        if _given_names_match(ex_given, cand_tokens[0]):
            return (False, None)

    if valid_former:
        also = ", ".join(f"'{n}'" for n in valid_former)
        return (
            True,
            f"Document patient name '{str(extracted_name).strip()}' does not match member "
            f"'{str(member_name).strip()}' (or previous names: {also}): given names differ. "
            "Please verify this report belongs to this member — extraction still completed, "
            "but results may belong to another person.",
        )

    mb_given = mb_tokens[0]
    return (
        True,
        f"Document patient name '{str(extracted_name).strip()}' does not match member "
        f"'{str(member_name).strip()}': given names differ ('{ex_given}' vs '{mb_given}'). "
        "Please verify this report belongs to this member — extraction still completed, "
        "but results may belong to another person.",
    )