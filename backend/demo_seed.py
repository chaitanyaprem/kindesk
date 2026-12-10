"""100% synthetic demo family seed (Linux Edition). NEVER real PHI.

"Aarav" and "Priya" Verma are fictional personas with invented lab
values, invented documents, and teaching images drawn programmatically with
Pillow. Every rendered page is stamped "SYNTHETIC DEMO" on the pixels
themselves. All files are written via ``write_private_bytes`` (0600) under
``data/files/<member_id>/``; members/documents carry ``is_demo=1`` so
``clear_demo_data`` can remove exactly this seed and nothing else.
"""
from __future__ import annotations

import io
import json
import math
import uuid
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .db import backfill_documents_fts, create_member, get_connection
from .normalizer import normalize_biomarker
from .vault import delete_member_files, ensure_member_files_dir, write_private_bytes

DEMO_AARAV_ID = "demo-aarav"
DEMO_PRIYA_ID = "demo-priya"

_SYNTH_BANNER = "SYNTHETIC DEMO LAB — NOT A REAL PATIENT"
_SYNTH_FOOTER = (
    "100% synthetic demo data generated for KinDesk. No real patient "
    "information. Fictional persona, invented values."
)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # older Pillow
        return ImageFont.load_default()


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Synthetic page renderers
# ---------------------------------------------------------------------------


def render_lab_page_png(
    *, title: str, patient_line: str, date_line: str, rows: list[tuple], page_label: str
) -> bytes:
    """A synthetic rendered lab-report page: header, patient line, result
    table, and an unmistakable SYNTHETIC DEMO stamp."""
    img = Image.new("RGB", (880, 1120), "#FFFFFF")
    d = ImageDraw.Draw(img)
    f_title = _font(24)
    f_body = _font(15)
    f_small = _font(12)
    f_header = _font(14)

    d.rectangle([28, 28, 852, 1092], outline="#2F3B36", width=2)
    y = 52
    d.text((48, y), _SYNTH_BANNER, font=f_small, fill="#8B1A1A")
    y += 26
    d.text((48, y), title, font=f_title, fill="#111111")
    y += 40
    d.text((48, y), patient_line, font=f_body, fill="#222222")
    y += 24
    d.text((48, y), date_line, font=f_body, fill="#222222")
    y += 40

    d.text((48, y), "Test", font=f_header, fill="#2F3B36")
    d.text((400, y), "Result", font=f_header, fill="#2F3B36")
    d.text((520, y), "Unit", font=f_header, fill="#2F3B36")
    d.text((620, y), "Reference (synthetic)", font=f_header, fill="#2F3B36")
    d.line([(48, y + 22), (832, y + 22)], fill="#2F3B36", width=1)
    y += 32
    for name, result, unit, reference in rows:
        d.text((48, y), name, font=f_body, fill="#111111")
        d.text((400, y), result, font=f_body, fill="#111111")
        d.text((520, y), unit, font=f_body, fill="#111111")
        d.text((620, y), reference, font=f_small, fill="#555555")
        y += 28
        if y > 980:
            break

    d.line([(48, 1020), (832, 1020)], fill="#AAAAAA", width=1)
    d.text((48, 1032), _SYNTH_FOOTER, font=f_small, fill="#8B1A1A")
    d.text((48, 1052), page_label, font=f_small, fill="#555555")
    return _png_bytes(img)


def render_cxr_png() -> bytes:
    """A program-drawn educational PA chest silhouette (lungs, heart &
    mediastinum, pleural spaces, bones) stamped SYNTHETIC DEMO."""
    img = Image.new("RGB", (720, 860), "#0E1216")
    d = ImageDraw.Draw(img)
    f = _font(15)
    f_small = _font(12)

    # Thorax outline.
    d.ellipse([80, 70, 640, 790], outline="#C8CDD2", width=4)
    # Lung fields.
    d.ellipse([130, 130, 330, 650], fill="#1C242C", outline="#9AA4AE", width=2)
    d.ellipse([390, 130, 590, 650], fill="#1C242C", outline="#9AA4AE", width=2)
    # Spine.
    d.rectangle([345, 110, 375, 730], fill="#39424B", outline="#8A939C")
    # Clavicles.
    d.arc([140, 100, 350, 190], 200, 340, fill="#C8CDD2", width=4)
    d.arc([370, 100, 580, 190], 200, 340, fill="#C8CDD2", width=4)
    # Ribs.
    for i in range(6):
        yy = 200 + i * 72
        d.arc([110, yy, 350, yy + 96], 250, 110, fill="#5A646E", width=3)
        d.arc([370, yy, 610, yy + 96], 70, 290, fill="#5A646E", width=3)
    # Heart silhouette (apex toward patient's left = viewer's right).
    d.ellipse([350, 380, 545, 630], fill="#2A323B", outline="#778089", width=2)
    # Diaphragm domes.
    d.arc([130, 560, 340, 710], 0, 180, fill="#9AA4AE", width=3)
    d.arc([380, 560, 590, 710], 0, 180, fill="#9AA4AE", width=3)

    d.text((36, 22), "SYNTHETIC DEMO — TEACHING IMAGE (NOT A REAL RADIOGRAPH)", fill="#F2BA68", font=f)
    d.text(
        (36, 812),
        "Educational PA silhouette: LUNGS, HEART & MEDIASTINUM, PLEURAL SPACES, BONES.",
        fill="#C8CDD2",
        font=f_small,
    )
    return _png_bytes(img)


def _ecg_beat_points(x0: int, baseline: int) -> list[tuple[int, int]]:
    """One synthetic P-QRS-T beat as pixel coordinates."""
    pts: list[tuple[int, int]] = [(x0 + i, baseline) for i in range(14)]
    # P wave.
    for i in range(15):
        pts.append((x0 + 14 + i, baseline - int(12 * math.sin(math.pi * i / 14))))
    pts.append((x0 + 30, baseline))
    # PR segment.
    pts += [(x0 + 30 + i, baseline) for i in range(8)]
    # QRS complex.
    pts.append((x0 + 38, baseline + 6))
    pts.append((x0 + 42, baseline - 92))
    pts.append((x0 + 46, baseline + 14))
    pts.append((x0 + 50, baseline))
    # ST segment.
    pts += [(x0 + 50 + i, baseline) for i in range(10)]
    # T wave.
    for i in range(22):
        pts.append((x0 + 60 + i, baseline - int(18 * math.sin(math.pi * i / 21))))
    pts.append((x0 + 84, baseline))
    pts += [(x0 + 84 + i, baseline) for i in range(16)]
    return pts


def render_ecg_png() -> bytes:
    """Synthetic 12-lead-style ECG grid with a sinus rhythm trace, stamped
    SYNTHETIC DEMO."""
    img = Image.new("RGB", (920, 430), "#FDF3F0")
    d = ImageDraw.Draw(img)
    f = _font(15)
    f_small = _font(12)

    # Minor grid (~1 mm).
    for x in range(0, 920, 8):
        d.line([(x, 0), (x, 430)], fill="#F3C9C0", width=1)
    for y in range(0, 430, 8):
        d.line([(0, y), (920, y)], fill="#F3C9C0", width=1)
    # Major grid (~5 mm).
    for x in range(0, 920, 40):
        d.line([(x, 0), (x, 430)], fill="#E8A99C", width=1)
    for y in range(0, 430, 40):
        d.line([(0, y), (920, y)], fill="#E8A99C", width=1)

    # Sinus rhythm strip.
    baseline = 260
    points: list[tuple[int, int]] = []
    x = 30
    while x < 860:
        points.extend(_ecg_beat_points(x, baseline))
        x += 100
    d.line(points, fill="#7A1F1F", width=2)

    # Calibration pulse (10 mm/mV box).
    d.line([(40, 380), (55, 380), (55, 340), (70, 340), (70, 380), (85, 380)],
           fill="#7A1F1F", width=2)

    d.text((30, 20), "SYNTHETIC DEMO — SINUS RHYTHM TEACHING TRACE (NOT A REAL ECG)", fill="#8B1A1A", font=f)
    d.text(
        (30, 400),
        "Calibration: 25 mm/s, 10 mm/mV. Regular P-QRS-T; rate approx 70 bpm (synthetic).",
        fill="#5A3A3A",
        font=f_small,
    )
    return _png_bytes(img)


# ---------------------------------------------------------------------------
# Demo content definitions
# ---------------------------------------------------------------------------

_AARAV_DOCS = [
    {
        "title": "Metabolic & Thyroid Follow-Up (May 2026)",
        "kind": "lab_pdf",
        "modality": "pdf",
        "report_date": "2026-05-12",
        "summary": (
            "Synthetic metabolic and thyroid follow-up panel for a fictional persona. "
            "HbA1c 6.4% (above the <5.7% reference), fasting glucose 114 mg/dL (above "
            "the 70–100 range), TSH 4.1 mIU/L (just above the 0.4–4.0 range), vitamin D "
            "21 ng/mL (below the >=30 sufficiency target), LDL 116 mg/dL (above <100), "
            "with normal kidney function (creatinine 0.86 mg/dL) and hemoglobin 14.4 g/dL. "
            "All values are invented for demonstration."
        ),
        "pages": [
            (
                "Metabolic & Thyroid Follow-Up (May 2026)",
                [
                    ("HbA1c", "6.4", "%", "< 5.7"),
                    ("Fasting Glucose", "114", "mg/dL", "70–100"),
                    ("TSH", "4.1", "mIU/L", "0.4–4.0"),
                    ("Vitamin D (25-OH)", "21", "ng/mL", ">= 30"),
                    ("LDL Cholesterol", "116", "mg/dL", "< 100"),
                    ("Serum Creatinine", "0.86", "mg/dL", "0.7–1.3"),
                    ("Hemoglobin", "14.4", "g/dL", "13.0–17.5"),
                ],
                "Page 1 of 1 — synthetic rendered lab page",
            )
        ],
        "biomarkers": [
            ("HbA1c", 6.4, "%"),
            ("Fasting Glucose", 114, "mg/dL"),
            ("TSH", 4.1, "mIU/L"),
            ("Vitamin D (25-OH)", 21, "ng/mL"),
            ("LDL Cholesterol", 116, "mg/dL"),
            ("Serum Creatinine", 0.86, "mg/dL"),
            ("Hemoglobin", 14.4, "g/dL"),
        ],
    },
    {
        "title": "Routine Chest X-Ray PA (Sep 2026)",
        "kind": "scan",
        "modality": "Chest X-Ray",
        "report_date": "2026-09-22",
        "summary": (
            "Synthetic teaching PA chest radiograph drawn programmatically for "
            "demonstration. Plain-English walkthrough: both lung fields are drawn clear "
            "and symmetric; the heart silhouette is drawn within normal size limits and "
            "the mediastinum is midline; the costophrenic angles are drawn sharp with no "
            "pleural fluid depicted; ribs, clavicles, and spine are drawn intact with "
            "adequate inspiration. This is an educational silhouette, not a real "
            "radiograph, and supports no clinical conclusion."
        ),
        "structured_notes": [
            {"title": "LUNGS", "note": "Both lung fields drawn clear and symmetric — no consolidation, mass, or collapse depicted."},
            {"title": "HEART & MEDIASTINUM", "note": "Cardiac silhouette drawn within normal size limits; mediastinum midline. Synthetic approximation."},
            {"title": "PLEURAL SPACES", "note": "Costophrenic angles drawn sharp — no pleural effusion or pneumothorax depicted."},
            {"title": "BONES & VIEW", "note": "Ribs, clavicles, and spine drawn intact; adequate PA inspiration and penetration for teaching."},
        ],
        "reasoning_trace": (
            "Step 1: Confirm view and patient — synthetic PA teaching image, stamped SYNTHETIC DEMO. "
            "Step 2: Lungs — fields symmetric and clear, no focal opacity depicted. "
            "Step 3: Heart & mediastinum — silhouette within drawn normal limits, midline. "
            "Step 4: Pleura — sharp costophrenic angles, no fluid layer depicted. "
            "Step 5: Bones & technique — intact bones, adequate inspiration. "
            "Conclusion: synthetic teaching study with no acute findings depicted; not a real radiograph."
        ),
        "pages": None,  # filled by render_cxr_png
        "biomarkers": [],
    },
    {
        "title": "Annual Blood Panel (Nov 2026)",
        "kind": "lab_pdf",
        "modality": "pdf",
        "report_date": "2026-11-18",
        "summary": (
            "Synthetic annual blood panel for a fictional persona, six months after the "
            "May follow-up. HbA1c improved to 6.1% (from 6.4%), fasting glucose 106 mg/dL "
            "(down from 114), TSH normalized to 3.2 mIU/L, vitamin D risen to 26 ng/mL "
            "(still below the >=30 target), LDL improved to 104 mg/dL. Kidney function "
            "excellent (creatinine 0.84 mg/dL, eGFR 117.4), lipids and CBC otherwise "
            "unremarkable, ALT 24 U/L normal. All values invented for demonstration."
        ),
        "pages": [
            (
                "Annual Blood Panel (Nov 2026) — Chemistry & Thyroid",
                [
                    ("HbA1c", "6.1", "%", "< 5.7"),
                    ("Fasting Glucose", "106", "mg/dL", "70–100"),
                    ("TSH", "3.2", "mIU/L", "0.4–4.0"),
                    ("Free T4", "1.24", "ng/dL", "0.8–1.8"),
                    ("Vitamin D (25-OH)", "26", "ng/mL", ">= 30"),
                    ("Vitamin B12", "385", "pg/mL", "200–900"),
                    ("Serum Creatinine", "0.84", "mg/dL", "0.7–1.3"),
                    ("eGFR", "117.4", "mL/min/1.73m²", ">= 60"),
                ],
                "Page 1 of 2 — synthetic rendered lab page",
            ),
            (
                "Annual Blood Panel (Nov 2026) — Lipids & CBC",
                [
                    ("LDL Cholesterol", "104", "mg/dL", "< 100"),
                    ("HDL Cholesterol", "54", "mg/dL", ">= 40"),
                    ("Triglycerides", "122", "mg/dL", "< 150"),
                    ("Hemoglobin", "14.8", "g/dL", "13.0–17.5"),
                    ("ALT / SGPT", "24", "U/L", "7–55"),
                ],
                "Page 2 of 2 — synthetic rendered lab page",
            ),
        ],
        "biomarkers": [
            ("HbA1c", 6.1, "%"),
            ("Fasting Glucose", 106, "mg/dL"),
            ("TSH", 3.2, "mIU/L"),
            ("Free T4", 1.24, "ng/dL"),
            ("Vitamin D (25-OH)", 26, "ng/mL"),
            ("Vitamin B12", 385, "pg/mL"),
            ("Serum Creatinine", 0.84, "mg/dL"),
            ("eGFR", 117.4, "mL/min/1.73m²"),
            ("LDL Cholesterol", 104, "mg/dL"),
            ("HDL Cholesterol", 54, "mg/dL"),
            ("Triglycerides", 122, "mg/dL"),
            ("Hemoglobin", 14.8, "g/dL"),
            ("ALT / SGPT", 24, "U/L"),
        ],
    },
]

_PRIYA_DOCS = [
    {
        "title": "Cardio-Metabolic & Lipid Panel (Oct 2026)",
        "kind": "lab_pdf",
        "modality": "pdf",
        "report_date": "2026-10-24",
        "summary": (
            "Synthetic cardio-metabolic and lipid panel for a fictional persona. Every "
            "value is within its reference range: total cholesterol 182 mg/dL, LDL 96 "
            "mg/dL, HDL 64 mg/dL (good), triglycerides 108 mg/dL, HbA1c 5.3%, TSH 2.1 "
            "mIU/L, vitamin D 38 ng/mL (sufficient), hemoglobin 13.1 g/dL. All values "
            "invented for demonstration."
        ),
        "pages": [
            (
                "Cardio-Metabolic & Lipid Panel (Oct 2026)",
                [
                    ("Total Cholesterol", "182", "mg/dL", "< 200"),
                    ("LDL Cholesterol", "96", "mg/dL", "< 100"),
                    ("HDL Cholesterol", "64", "mg/dL", ">= 50"),
                    ("Triglycerides", "108", "mg/dL", "< 150"),
                    ("HbA1c", "5.3", "%", "< 5.7"),
                    ("TSH", "2.1", "mIU/L", "0.4–4.0"),
                    ("Vitamin D (25-OH)", "38", "ng/mL", ">= 30"),
                    ("Hemoglobin", "13.1", "g/dL", "12.0–15.5"),
                ],
                "Page 1 of 1 — synthetic rendered lab page",
            )
        ],
        "biomarkers": [
            ("Total Cholesterol", 182, "mg/dL"),
            ("LDL Cholesterol", 96, "mg/dL"),
            ("HDL Cholesterol", 64, "mg/dL"),
            ("Triglycerides", 108, "mg/dL"),
            ("HbA1c", 5.3, "%"),
            ("TSH", 2.1, "mIU/L"),
            ("Vitamin D (25-OH)", 38, "ng/mL"),
            ("Hemoglobin", 13.1, "g/dL"),
        ],
    },
    {
        "title": "Annual 12-Lead ECG (Oct 2026)",
        "kind": "scan",
        "modality": "12-Lead ECG",
        "report_date": "2026-10-24",
        "summary": (
            "Synthetic teaching 12-lead ECG trace drawn programmatically for "
            "demonstration. Plain-English walkthrough: the rhythm strip shows a regular "
            "sinus pattern — every QRS is preceded by a P wave, at roughly 70 beats per "
            "minute on the synthetic grid; PR and QRS intervals are drawn within normal "
            "limits; the axis is normal with no ST elevation or depression depicted; the "
            "calibration mark shows standard 25 mm/s and 10 mm/mV settings. This is an "
            "educational trace, not a real ECG."
        ),
        "structured_notes": [
            {"title": "RATE & RHYTHM", "note": "Regular sinus rhythm depicted: a P wave precedes every QRS; rate approx 70 bpm on the synthetic trace."},
            {"title": "INTERVALS", "note": "PR interval approx 160 ms and QRS < 120 ms on the teaching grid; QT within normal limits for the drawn rate."},
            {"title": "AXES & ST-T", "note": "Axis normal; no ST elevation or depression depicted; T waves upright in the rhythm strip."},
            {"title": "CALIBRATION", "note": "Standard calibration mark shown: 25 mm/s paper speed, 10 mm/mV gain (synthetic grid)."},
        ],
        "reasoning_trace": (
            "Step 1: Confirm trace origin — synthetic teaching ECG, stamped SYNTHETIC DEMO. "
            "Step 2: Rate & rhythm — regular P-QRS-T at approx 70 bpm. "
            "Step 3: Intervals — PR ~160 ms, narrow QRS, normal QT for rate. "
            "Step 4: Axes & ST-T — normal axis, no ST deviation depicted. "
            "Step 5: Calibration — standard 25 mm/s, 10 mm/mV mark present. "
            "Conclusion: synthetic normal sinus teaching trace; not a real ECG."
        ),
        "pages": None,  # filled by render_ecg_png
        "biomarkers": [],
    },
]


# ---------------------------------------------------------------------------
# Seeding / clearing
# ---------------------------------------------------------------------------


def _insert_document(
    conn,
    data_dir: Path,
    member_id: str,
    member_name: str,
    sex: str,
    spec: dict,
) -> str:
    doc_id = uuid.uuid4().hex
    now = _utcnow()
    report_date = spec["report_date"]

    # Render pages (lab PDFs) or the single teaching scan image.
    page_pngs: list[bytes] = []
    if spec.get("pages") is not None:
        for title, rows, page_label in spec["pages"]:
            page_pngs.append(
                render_lab_page_png(
                    title=title,
                    patient_line=f"Patient: {member_name} (fictional synthetic persona)",
                    date_line=f"Report date: {report_date} (synthetic)",
                    rows=rows,
                    page_label=page_label,
                )
            )
    elif spec.get("modality") == "Chest X-Ray":
        page_pngs.append(render_cxr_png())
    elif spec.get("modality") == "12-Lead ECG":
        page_pngs.append(render_ecg_png())


    structured_notes_json = (
        json.dumps(spec["structured_notes"]) if spec.get("structured_notes") else None
    )
    conn.execute(
        "INSERT INTO documents (id, member_id, kind, modality, title,"
        " original_filename, mime_type, file_uuid, page_count, report_date,"
        " extracted_patient_name, patient_mismatch, summary, structured_notes_json,"
        " reasoning_trace, provider_org, status, error_message, llm_tier_used,"
        " is_demo, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'completed',"
        " NULL, 'synthetic-seed', 1, ?, ?)",
        (
            doc_id,
            member_id,
            spec["kind"],
            spec["modality"],
            spec["title"],
            None,
            "image/png" if spec.get("pages") is None else "application/pdf",
            uuid.uuid4().hex,
            len(page_pngs),
            report_date,
            member_name,
            spec["summary"],
            structured_notes_json,
            spec.get("reasoning_trace"),
            "Synthetic Demo Health System (fictional)",
            now,
            now,
        ),
    )
    for index, png in enumerate(page_pngs, start=1):
        rel = f"files/{member_id}/{doc_id}_p{index}.png"
        write_private_bytes(data_dir / rel, png)
        conn.execute(
            "INSERT INTO document_pages (document_id, page_num, image_relpath,"
            " extracted_text) VALUES (?, ?, ?, ?)",
            (
                doc_id,
                index,
                rel,
                f"Synthetic demo page {index} — {spec['title']}. 100% invented data.",
            ),
        )

    for raw_name, value, unit in spec.get("biomarkers", []):
        normalized = normalize_biomarker(raw_name, value, unit, sex_at_birth=sex)
        conn.execute(
            "INSERT INTO biomarkers (document_id, member_id, canonical_key,"
            " display_name, raw_name, loinc_code, value_num, value_text, comparator,"
            " unit, ucum_code, raw_value_num, raw_unit, ref_low, ref_high, ref_text,"
            " status, page_num, observed_on, verified, original_ai_value, created_at,"
            " updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, NULL, ?, 1,"
            " ?, 1, ?, ?, ?)",
            (
                doc_id,
                member_id,
                normalized["canonical_key"],
                normalized["display_name"],
                raw_name,
                normalized["loinc_code"],
                normalized["value_num"],
                normalized["unit"],
                normalized["ucum_code"],
                value,
                unit,
                normalized["ref_low"],
                normalized["ref_high"],
                normalized["status"],
                report_date,
                json.dumps({"value_num": value, "unit": unit}),
                now,
                now,
            ),
        )
    return doc_id


def _seed(conn, data_dir: Path) -> dict:
    ensure_member_files_dir(data_dir, DEMO_AARAV_ID)
    ensure_member_files_dir(data_dir, DEMO_PRIYA_ID)

    create_member(
        conn,
        DEMO_AARAV_ID,
        name="Aarav Verma",
        relationship="Self",
        birth_year=1992,
        sex_at_birth="male",
        avatar_color="#2E7462",
        allergies=["Sulfa drugs (mild rash)"],
        medications=["Levothyroxine 50 mcg daily", "Vitamin D3 1000 IU"],
        conditions=["Subclinical hypothyroidism (monitored)", "Vitamin D insufficiency"],
        is_demo=1,
    )
    create_member(
        conn,
        DEMO_PRIYA_ID,
        name="Priya Verma",
        relationship="Partner",
        birth_year=1995,
        sex_at_birth="female",
        avatar_color="#B86B58",
        allergies=["No known drug allergies"],
        medications=["Vitamin B12 1000 mcg", "Omega-3 1000 mg"],
        conditions=[],
        is_demo=1,
    )

    documents = 0
    for spec in _AARAV_DOCS:
        _insert_document(conn, data_dir, DEMO_AARAV_ID, "Aarav Verma", "male", spec)
        documents += 1
    for spec in _PRIYA_DOCS:
        _insert_document(conn, data_dir, DEMO_PRIYA_ID, "Priya Verma", "female", spec)
        documents += 1
    conn.commit()

    biomarker_count = conn.execute(
        "SELECT COUNT(*) FROM biomarkers WHERE member_id IN (?, ?)",
        (DEMO_AARAV_ID, DEMO_PRIYA_ID),
    ).fetchone()[0]
    return {
        "members": [DEMO_AARAV_ID, DEMO_PRIYA_ID],
        "documents": documents,
        "biomarkers": biomarker_count,
    }


def reset_demo_family(db_path: Path, data_dir: Path) -> dict:
    """(Re)seed the synthetic demo family. Idempotent: any previous demo
    members (rows + files) are removed first, then fresh synthetic profiles,
    documents, and 0600 PNG pages are written."""
    db_path = Path(db_path)
    data_dir = Path(data_dir)

    conn = get_connection(db_path)
    try:
        previous = [
            row["id"] for row in conn.execute("SELECT id FROM members WHERE is_demo = 1").fetchall()
        ]
    finally:
        conn.close()
    conn = get_connection(db_path)
    try:
        if previous:
            conn.execute("DELETE FROM members WHERE is_demo = 1")
            conn.commit()
    finally:
        conn.close()
    for member_id in previous:
        delete_member_files(data_dir, member_id)

    conn = get_connection(db_path)
    try:
        result = _seed(conn, data_dir)
        # Fresh demo documents must be searchable; the wipe above must leave no
        # orphan FTS rows (backfill both writes and prunes).
        backfill_documents_fts(conn)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        conn.close()
    return result


def clear_demo_data(db_path: Path, data_dir: Path) -> dict:
    """Remove exactly the demo members (is_demo=1): cascade rows, delete their
    file directories, and truncate the WAL. Non-demo members are untouched."""
    db_path = Path(db_path)
    data_dir = Path(data_dir)
    conn = get_connection(db_path)
    try:
        member_ids = [
            row["id"]
            for row in conn.execute("SELECT id FROM members WHERE is_demo = 1").fetchall()
        ]
    finally:
        conn.close()

    conn = get_connection(db_path)
    try:
        if member_ids:
            conn.execute("DELETE FROM members WHERE is_demo = 1")
            conn.commit()
        # Prune the FTS mirror of the removed demo documents.
        backfill_documents_fts(conn)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        conn.close()
    for member_id in member_ids:
        delete_member_files(data_dir, member_id)
    return {"cleared": len(member_ids), "member_ids": member_ids}
