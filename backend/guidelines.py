"""Curated offline guideline library + FTS5 BM25 search (Linux Edition).

Original concise educational summaries (not copied text) covering KDIGO, ADA,
ACC/AHA, ATA and Endocrine Society domains plus hematology/hepatology basics.
Stored in the local ``guidelines_fts`` FTS5 table; searched deterministically
with sanitized OR-joined tokens. The LLM quotes results — it never invents
guideline text.
"""
from __future__ import annotations

import re
import sqlite3

# ---------------------------------------------------------------------------
# Curated educational entries (original summaries)
# ---------------------------------------------------------------------------

GUIDELINE_ENTRIES: list[dict] = [
    {
        "topic": "ckd_staging",
        "source_org": "KDIGO",
        "title": "CKD Staging: eGFR G1–G5 and Albuminuria A1–A3",
        "biomarkers": "egfr,creatinine,uacr,cystatin_c",
        "content": (
            "KDIGO classifies chronic kidney disease on two axes. The G category uses eGFR "
            "(mL/min/1.73m²): G1 >= 90 (normal or high), G2 60–89 (mildly decreased), "
            "G3a 45–59 (mild-to-moderately decreased), G3b 30–44 (moderate-to-severely "
            "decreased), G4 15–29 (severely decreased), G5 < 15 (kidney failure). The A "
            "category uses urine albumin-to-creatinine ratio: A1 < 30 mg/g, A2 30–300 mg/g, "
            "A3 > 300 mg/g. Risk and monitoring intensity rise with both categories. KDIGO "
            "2024 standardizes the race-free 2021 CKD-EPI creatinine equation for all eGFR "
            "reporting. Nephrology referral is generally considered at eGFR < 30, persistent "
            "A3 albuminuria with falling eGFR, or CKD with hard-to-control hypertension."
        ),
    },
    {
        "topic": "ckd_epi_2021_equation",
        "source_org": "KDIGO / NKF-ASN Taskforce",
        "title": "Race-Free 2021 CKD-EPI Creatinine Equation",
        "biomarkers": "egfr,creatinine",
        "content": (
            "The 2021 race-free CKD-EPI creatinine equation is eGFR = 142 × min(Scr/κ, 1)^α × "
            "max(Scr/κ, 1)^−1.200 × 0.9938^Age × 1.012 (if female), where κ = 0.7 (female) or "
            "0.9 (male) and α = −0.241 (female) or −0.302 (male); Scr is serum creatinine in "
            "mg/dL. No race term appears in any modern variant. When sex_at_birth is unknown, "
            "report both sex bounds rather than guessing — KinDesk's ckd_epi_2021_egfr "
            "calculator does exactly this with a full equation trace."
        ),
    },
    {
        "topic": "ckd_monitoring",
        "source_org": "KDIGO",
        "title": "CKD Monitoring Frequency and Cardio-Renal Protection",
        "biomarkers": "egfr,uacr",
        "content": (
            "Monitoring frequency increases with stage and albuminuria: roughly annual for "
            "G1–G2 with A1, every 6–12 months for G3a, every 3–6 months for G3b, and about "
            "every 3 months for G4. KDIGO 2024 emphasizes disease-modifying therapy beyond "
            "blood-pressure control: SGLT2 inhibitors and, where indicated, RAS blockade with "
            "ACE inhibitors/ARBs for kidney and cardiovascular protection, plus statins and "
            "glycemic agents with renal benefit. Lifestyle review (salt, NSAID avoidance, "
            "dietary protein) accompanies every stage discussion."
        ),
    },
    {
        "topic": "glycemic_targets",
        "source_org": "ADA Standards of Care",
        "title": "Glycemic Categories and Individualized Targets (HbA1c, Glucose)",
        "biomarkers": "hba1c,glucose_fasting,glucose_pp,glucose_random",
        "content": (
            "ADA diagnostic thresholds: HbA1c normal < 5.7%, prediabetes 5.7–6.4%, diabetes "
            ">= 6.5% (confirmed repeat testing). Fasting plasma glucose: normal 70–99 mg/dL, "
            "impaired fasting glucose (prediabetes) 100–125 mg/dL, diabetes >= 126 mg/dL. "
            "Targets are individualized: < 7% HbA1c for many non-pregnant adults; less strict "
            "(e.g., < 8%) with limited life expectancy, advanced complications, or severe "
            "hypoglycemia risk; tighter (< 6.5%) when safely achievable. Pregnancy glycemia "
            "uses different thresholds and needs specialist management."
        ),
    },
    {
        "topic": "prediabetes_prevention",
        "source_org": "ADA Standards of Care",
        "title": "Prediabetes: Recognition and Prevention",
        "biomarkers": "hba1c,glucose_fasting,glucose_pp",
        "content": (
            "Prediabetes (HbA1c 5.7–6.4% or fasting glucose 100–125 mg/dL) is a warning "
            "signal: annual screening is advised for adults with overweight or obesity plus "
            "additional risk factors. Prevention centers on 7–10% sustained weight loss and "
            "at least 150 minutes/week of moderate activity; structured programs (such as "
            "national diabetes prevention programs) cut progression to type 2 diabetes by "
            "about half in trials. Metformin is considered in selected higher-risk cases. "
            "Rechecking HbA1c yearly tracks whether prevention is working."
        ),
    },
    {
        "topic": "lipid_management",
        "source_org": "ACC/AHA",
        "title": "Cholesterol & Lipids: LDL, Non-HDL, HDL, Triglycerides, ApoB",
        "biomarkers": "cholesterol_total,ldl_cholesterol,hdl_cholesterol,triglycerides,non_hdl_cholesterol,apob",
        "content": (
            "ACC/AHA guidance treats LDL cholesterol as the primary target, with non-HDL "
            "cholesterol and ApoB as secondary targets capturing all atherogenic particles. "
            "Educational reference bands (mg/dL): LDL < 100 near-optimal, 100–129 borderline "
            "high, 130–159 high, >= 160 very high — treatment thresholds depend on 10-year "
            "ASCVD risk. Non-HDL = total cholesterol − HDL, with < 130 a common secondary "
            "goal. HDL < 40 (men) / < 50 (women) counts as low. Triglycerides: < 150 normal, "
            "150–199 borderline, 200–499 high, >= 500 very high (pancreatitis risk). ApoB "
            "< 90–110 mg/dL is a reasonable secondary goal in higher-risk patients."
        ),
    },
    {
        "topic": "blood_pressure_categories",
        "source_org": "ACC/AHA",
        "title": "Blood Pressure Categories and Mean Arterial Pressure",
        "biomarkers": "blood_pressure,map,systolic,diastolic",
        "content": (
            "ACC/AHA office BP categories (mmHg): normal < 120 and < 80; elevated 120–129 and "
            "< 80; stage 1 hypertension 130–139 or 80–89; stage 2 hypertension >= 140 or >= 90. "
            "The higher category stages the reading. Mean arterial pressure ≈ (systolic + "
            "2 × diastolic) / 3 approximates perfusion pressure (educational range ~70–100 "
            "mmHg). Home readings typically run a few mmHg below office readings; correct "
            "technique (seated, rested, back supported, cuff at heart level) matters as much "
            "as the device."
        ),
    },
    {
        "topic": "thyroid_monitoring",
        "source_org": "ATA",
        "title": "Thyroid Function Tests and Levothyroxine Monitoring",
        "biomarkers": "tsh,free_t4,anti_tp_o,free_t3",
        "content": (
            "Typical adult TSH reference interval is about 0.4–4.5 mIU/L (lab-specific; "
            "pregnancy uses trimester-specific ranges). Free T4 (about 0.8–1.8 ng/dL) helps "
            "separate overt from subclinical disease; anti-TPO antibodies mark autoimmune "
            "thyroiditis. For treated hypothyroidism, levothyroxine is taken on an empty "
            "stomach (30–60 minutes before food, or at bedtime several hours after eating) and "
            "separated from calcium/iron supplements by about 4 hours. After any dose change, "
            "recheck TSH in 6–8 weeks; stable patients are monitored every 6–12 months."
        ),
    },
    {
        "topic": "vitamin_d",
        "source_org": "Endocrine Society",
        "title": "Vitamin D: Deficiency, Insufficiency, Sufficiency and Maintenance",
        "biomarkers": "vitamin_d,calcium,parathyroid_hormone",
        "content": (
            "Serum 25-OH vitamin D (ng/mL): < 20 deficiency, 20–29 insufficiency, >= 30 "
            "sufficiency (Endocrine Society framework). Deficiency is commonly corrected with "
            "cholecalciferol (for example 50,000 IU weekly for 6–8 weeks or daily equivalents), "
            "followed by maintenance dosing around 800–2000 IU/day; recheck 25-OH D roughly 3 "
            "months after starting. Higher-dose regimens warrant monitoring for hypercalcemia. "
            "Sufficiency supports calcium absorption and bone health; routine mega-dosing "
            "without documented deficiency is not recommended."
        ),
    },
    {
        "topic": "anemia_iron_b12",
        "source_org": "Hematology Consensus Summary",
        "title": "CBC Anemia Basics: Hemoglobin, Ferritin, MCV, Vitamin B12",
        "biomarkers": "hemoglobin,ferritin,mcv,vitamin_b12,serum_iron,reticulocytes",
        "content": (
            "Anemia on CBC means hemoglobin below the sex-specific lower limit (< 13 g/dL men, "
            "< 12 g/dL women) with low hematocrit. MCV classifies it: microcytic (< 80 fL — "
            "iron deficiency, thalassemia), normocytic (80–100 fL — anemia of chronic disease, "
            "acute blood loss), macrocytic (> 100 fL — B12/folate deficiency, alcohol, liver "
            "disease). Ferritin < 15–30 ng/mL indicates iron deficiency, though ferritin is an "
            "acute-phase reactant that inflammation can falsely raise. Vitamin B12 < 200 pg/mL "
            "is deficient; borderline 200–400 may warrant methylmalonic acid testing. "
            "Reticulocyte count helps separate underproduction from loss."
        ),
    },
    {
        "topic": "liver_function",
        "source_org": "AASLD Educational Summary",
        "title": "Liver Function Tests: ALT/SGPT, AST/SGOT, Bilirubin, GGT",
        "biomarkers": "alt,ast,ggt,bilirubin_total,alp,albumin",
        "content": (
            "ALT/SGPT and AST/SGOT mark hepatocellular injury (upper limits around 30–40 U/L, "
            "lab-specific); ALT-predominant elevation points to the liver, while an AST:ALT "
            "ratio near 2:1 classically suggests alcohol-related pattern. GGT rises with "
            "biliary obstruction and enzyme induction (alcohol, certain drugs); isolated GGT "
            "with normal ALT/AST is nonspecific. Alkaline phosphatase alongside GGT points to "
            "cholestasis. Total bilirubin (0.1–1.2 mg/dL) rises with obstruction, hemolysis, "
            "or impaired conjugation. Persistence beyond 3–6 months warrants fibrosis "
            "assessment such as FIB-4."
        ),
    },
]


# ---------------------------------------------------------------------------
# Seeding + search
# ---------------------------------------------------------------------------


def seed_guidelines_fts(conn: sqlite3.Connection) -> int:
    """Idempotently populate guidelines_fts. Returns rows inserted (0 if the
    table already has content)."""
    count = conn.execute("SELECT COUNT(*) FROM guidelines_fts").fetchone()[0]
    if count > 0:
        return 0
    for entry in GUIDELINE_ENTRIES:
        conn.execute(
            "INSERT INTO guidelines_fts (topic, source_org, title, content, biomarkers)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                entry["topic"],
                entry["source_org"],
                entry["title"],
                entry["content"],
                entry["biomarkers"],
            ),
        )
    conn.commit()
    return len(GUIDELINE_ENTRIES)


_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def _sanitize_match_query(query: str) -> str | None:
    """FTS5-safe match expression: unique alphanumeric tokens, each quoted,
    joined with OR. Returns None when nothing usable remains (punctuation-only
    queries must never raise an FTS5 syntax error)."""
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _TOKEN_RE.findall(query or ""):
        token = match.lower()
        if token not in seen:
            seen.add(token)
            tokens.append(token)
    if not tokens:
        return None
    return " OR ".join(f'"{token}"' for token in tokens[:16])


def search_local_guidelines(
    conn: sqlite3.Connection, query: str, limit: int = 5
) -> list[dict]:
    """BM25-ranked search over the local guideline library. Query tokens are
    sanitized (alphanumeric only, OR-joined) so punctuation/operator-heavy
    input can never throw an FTS5 error."""
    match = _sanitize_match_query(query)
    if match is None:
        return []
    try:
        limit = max(1, min(int(limit), 20))
    except (TypeError, ValueError):
        limit = 5
    try:
        rows = conn.execute(
            "SELECT topic, source_org, title, content, biomarkers,"
            " bm25(guidelines_fts) AS rank"
            " FROM guidelines_fts WHERE guidelines_fts MATCH ?"
            " ORDER BY rank LIMIT ?",
            (match, limit),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]
