"""HL7 FHIR R4 Bundle export (Patient + DiagnosticReport + Observations + Immunizations).

Deterministic, offline: codes come from the curated catalog (verified LOINC /
UCUM), never from LLM output. Verified biomarkers export as ``final``
Observations; unverified ones as ``preliminary``.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

_LOINC_SYSTEM = "http://loinc.org"
_UCUM_SYSTEM = "http://unitsofmeasure.org"
_OBS_CATEGORY_SYSTEM = "http://terminology.hl7.org/CodeSystem/observation-category"
_INTERP_SYSTEM = "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation"

_GENDER_MAP = {"male": "male", "female": "female", "other": "other"}
_INTERP_MAP = {"high": "H", "low": "L", "normal": "N"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_ref() -> tuple[str, str]:
    """Return (urn full URL, bare resource id) pair."""
    rid = str(uuid.uuid4())
    return f"urn:uuid:{rid}", rid


def _human_name(raw_name: str, *, use: str | None = None) -> dict | None:
    text = (raw_name or "").strip()
    if not text:
        return None
    tokens = text.split()
    if len(tokens) >= 2:
        family, given = tokens[-1], tokens[:-1]
    else:
        family, given = tokens[0], []
    entry: dict = {"text": text}
    if use:
        entry["use"] = use
    if family:
        entry["family"] = family
    if given:
        entry["given"] = given
    return entry


def _patient_resource(member: dict) -> dict:
    gender = _GENDER_MAP.get(str(member.get("sex_at_birth") or "").lower(), "unknown")
    resource: dict = {
        "resourceType": "Patient",
        "gender": gender,
    }
    names: list[dict] = []
    former = [str(n).strip() for n in (member.get("former_names") or ()) if str(n).strip()]
    primary = _human_name(member.get("name") or "", use="official" if former else None)
    if primary:
        names.append(primary)
    for old_name in former:
        old_entry = _human_name(old_name, use="old")
        if old_entry:
            names.append(old_entry)
    if names:
        resource["name"] = names
    birth_year = member.get("birth_year")
    if birth_year:
        resource["birthDate"] = str(int(birth_year))
    return resource


def _observation_resource(
    biomarker: dict, patient_ref: str, document: dict
) -> dict:
    coding = []
    if biomarker.get("loinc_code"):
        coding.append(
            {
                "system": _LOINC_SYSTEM,
                "code": biomarker["loinc_code"],
                "display": biomarker.get("display_name") or biomarker.get("raw_name"),
            }
        )
    code: dict = {}
    if coding:
        code["coding"] = coding
    code["text"] = (
        biomarker.get("display_name") or biomarker.get("raw_name") or "Unknown test"
    )

    resource: dict = {
        "resourceType": "Observation",
        "status": "final" if biomarker.get("verified") else "preliminary",
        "category": [
            {
                "coding": [
                    {
                        "system": _OBS_CATEGORY_SYSTEM,
                        "code": "laboratory",
                        "display": "Laboratory",
                    }
                ],
                "text": "Laboratory",
            }
        ],
        "code": code,
        "subject": {"reference": patient_ref},
    }

    observed = biomarker.get("observed_on") or document.get("report_date")
    if observed:
        resource["effectiveDateTime"] = observed

    value_num = biomarker.get("value_num")
    if value_num is not None:
        value_quantity: dict = {"value": float(value_num)}
        unit = biomarker.get("unit")
        if unit:
            value_quantity["unit"] = unit
        comparator = biomarker.get("comparator")
        if comparator in ("<", "<=", ">", ">="):
            value_quantity["comparator"] = comparator
        if biomarker.get("ucum_code"):
            value_quantity["system"] = _UCUM_SYSTEM
            value_quantity["code"] = biomarker["ucum_code"]
        resource["valueQuantity"] = value_quantity
    elif biomarker.get("value_text"):
        resource["valueString"] = biomarker["value_text"]

    ref_low = biomarker.get("ref_low")
    ref_high = biomarker.get("ref_high")
    ref_text = biomarker.get("ref_text")
    if ref_low is not None or ref_high is not None or ref_text:
        ref_range: dict = {}
        unit = biomarker.get("unit")
        ucum = biomarker.get("ucum_code")
        if ref_low is not None:
            low_q: dict = {"value": float(ref_low)}
            if unit:
                low_q["unit"] = unit
            if ucum:
                low_q["system"] = _UCUM_SYSTEM
                low_q["code"] = ucum
            ref_range["low"] = low_q
        if ref_high is not None:
            high_q: dict = {"value": float(ref_high)}
            if unit:
                high_q["unit"] = unit
            if ucum:
                high_q["system"] = _UCUM_SYSTEM
                high_q["code"] = ucum
            ref_range["high"] = high_q
        if ref_text:
            ref_range["text"] = ref_text
        resource["referenceRange"] = [ref_range]

    interp = _INTERP_MAP.get(biomarker.get("status") or "")
    if interp:
        resource["interpretation"] = [
            {"coding": [{"system": _INTERP_SYSTEM, "code": interp}]}
        ]

    method = biomarker.get("method")
    if isinstance(method, str) and method.strip():
        resource["method"] = {"text": method.strip()}
    return resource


def _immunization_resource(immunization: dict, patient_ref: str) -> dict | None:
    """One FHIR R4 ``Immunization``; None when no occurrence date is known.

    R4 makes ``occurrence[x]`` mandatory, so a row with neither a date given nor
    a printed due date cannot be exported as a valid resource.
    """
    name = str(immunization.get("vaccine_name") or "").strip()
    occurrence = str(
        immunization.get("administered_on") or immunization.get("due_on") or ""
    ).strip()
    if not name or not occurrence:
        return None
    status = str(immunization.get("status") or "").strip().lower()
    resource: dict = {
        "resourceType": "Immunization",
        "status": "completed" if status == "completed" else "not-done",
        "vaccineCode": {"text": name},
        "patient": {"reference": patient_ref},
        "occurrenceDateTime": occurrence[:10],
    }
    lot = str(immunization.get("lot_number") or "").strip()
    if lot:
        resource["lotNumber"] = lot
    return resource


def build_fhir_r4_bundle(
    member: dict,
    document: dict,
    biomarkers: list[dict],
    immunizations: list[dict] | None = None,
) -> dict:
    """Spec-valid FHIR R4 collection Bundle for one document + its biomarkers.

    ``immunizations`` are the vaccination-card rows extracted from this document;
    each becomes an ``Immunization`` resource referencing the same Patient.
    """
    entries: list[dict] = []

    patient_full, patient_id = _new_ref()
    entries.append({"fullUrl": patient_full, "resource": _patient_resource(member)})
    entries[-1]["resource"]["id"] = patient_id

    obs_refs: list[str] = []
    for biomarker in biomarkers or []:
        obs_full, obs_id = _new_ref()
        resource = _observation_resource(biomarker, patient_full, document)
        resource["id"] = obs_id
        entries.append({"fullUrl": obs_full, "resource": resource})
        obs_refs.append(obs_full)

    for immunization in immunizations or []:
        resource = _immunization_resource(immunization, patient_full)
        if resource is None:
            continue
        imm_full, imm_id = _new_ref()
        resource["id"] = imm_id
        entries.append({"fullUrl": imm_full, "resource": resource})

    report_full, report_id = _new_ref()
    code_text = document.get("title") or "Laboratory report"
    report: dict = {
        "resourceType": "DiagnosticReport",
        "id": report_id,
        "status": "final",
        "code": {"text": code_text},
        "subject": {"reference": patient_full},
    }
    if obs_refs:
        report["result"] = [{"reference": ref} for ref in obs_refs]
    if document.get("report_date"):
        report["effectiveDateTime"] = document["report_date"]
    if document.get("summary"):
        report["conclusion"] = document["summary"]
    entries.append({"fullUrl": report_full, "resource": report})

    return {
        "resourceType": "Bundle",
        "id": str(uuid.uuid4()),
        "type": "collection",
        "timestamp": _now_iso(),
        "entry": entries,
    }