"""Synthetic tests for DICOM study storage, folder/zip ingestion, 16-bit pixel
decoding, thumbnails, zip export, patient-mismatch reconciliation, and strict
member isolation. 100% synthetic pixel arrays — zero real PHI.
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import numpy as np
import pydicom
from fastapi.testclient import TestClient
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, MRImageStorage, SecondaryCaptureImageStorage, generate_uid

from backend.dicom import (
    decode_dicom_frame,
    format_dicom_patient_name,
    parse_dicom_metadata,
    render_dicom_thumbnail_png,
)


def _make_synthetic_dicom(
    *,
    study_uid: str,
    series_uid: str,
    sop_uid: str | None = None,
    patient_name: str = "SHARMA^AARAV",
    study_date: str = "20250514",
    study_desc: str = "MRI BRAIN WITHOUT CONTRAST",
    series_desc: str = "AXIAL T2 TSE",
    series_number: int = 1,
    instance_number: int = 1,
    slice_z: float = 0.0,
    modality: str = "MR",
    body_part: str = "BRAIN",
    institution: str = "Synthetic Imaging Center",
    rows: int = 32,
    cols: int = 32,
    fill_value: int = 400,
    num_frames: int = 1,
    rgb: bool = False,
) -> bytes:
    """Build a valid Part-10 DICOM file in memory using synthetic pixel data."""
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage if rgb else MRImageStorage
    sop = sop_uid or generate_uid()
    file_meta.MediaStorageSOPInstanceUID = sop
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    file_meta.ImplementationClassUID = generate_uid()

    ds = FileDataset(None, {}, file_meta=file_meta, preamble=b"\0" * 128)
    ds.SOPClassUID = file_meta.MediaStorageSOPClassUID
    ds.SOPInstanceUID = sop
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = series_uid
    ds.PatientName = patient_name
    ds.StudyDate = study_date
    ds.StudyDescription = study_desc
    ds.SeriesDescription = series_desc
    ds.SeriesNumber = series_number
    ds.InstanceNumber = instance_number
    ds.Modality = modality
    ds.BodyPartExamined = body_part
    ds.InstitutionName = institution
    ds.ImagePositionPatient = [0.0, 0.0, float(slice_z)]
    ds.ImageOrientationPatient = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0]
    ds.PixelSpacing = [0.5, 0.5]
    ds.SliceThickness = 4.0
    ds.Rows = rows
    ds.Columns = cols

    if rgb:
        ds.SamplesPerPixel = 3
        ds.PhotometricInterpretation = "RGB"
        ds.PlanarConfiguration = 0
        ds.BitsAllocated = 8
        ds.BitsStored = 8
        ds.HighBit = 7
        ds.PixelRepresentation = 0
        arr = np.zeros((rows, cols, 3), dtype=np.uint8)
        arr[..., 0] = 200
        arr[..., 1] = 80
        arr[..., 2] = 40
        ds.PixelData = arr.tobytes()
    else:
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 1
        ds.RescaleSlope = 1.0
        ds.RescaleIntercept = 0.0
        ds.WindowCenter = 400
        ds.WindowWidth = 800
        if num_frames > 1:
            ds.NumberOfFrames = num_frames
            stack = np.zeros((num_frames, rows, cols), dtype=np.int16)
            for f in range(num_frames):
                stack[f] = fill_value + f * 100
            ds.PixelData = stack.tobytes()
        else:
            arr = np.full((rows, cols), fill_value, dtype=np.int16)
            arr[0:4, 0:4] = fill_value + 250
            ds.PixelData = arr.tobytes()

    buf = io.BytesIO()
    pydicom.dcmwrite(buf, ds, enforce_file_format=True)
    return buf.getvalue()


def _login(client: TestClient, passphrase: str) -> None:
    resp = client.post("/api/auth/login", json={"passphrase": passphrase})
    assert resp.status_code == 200


def test_dicom_unit_parsing_and_pixel_decoding(tmp_path: Path) -> None:
    study_uid = generate_uid()
    series_uid = generate_uid()

    assert format_dicom_patient_name("SHARMA^AARAV^K") == "Aarav K Sharma"
    assert format_dicom_patient_name("Jane Doe") == "Jane Doe"

    # Extensionless DICOM filename with DICM magic
    dcm_bytes = _make_synthetic_dicom(
        study_uid=study_uid,
        series_uid=series_uid,
        slice_z=-12.5,
        fill_value=500,
    )
    meta = parse_dicom_metadata(dcm_bytes, filename="IM00001")
    assert meta is not None
    assert meta.patient_name == "Aarav Sharma"
    assert meta.study_date == "2025-05-14"
    assert meta.modality == "MR"
    assert meta.slice_location == -12.5
    assert meta.pixel_spacing_y == 0.5
    assert meta.pixel_spacing_x == 0.5

    # Non-DICOM companion files skipped cleanly
    assert parse_dicom_metadata(b"[autorun]\nopen=viewer.exe\n", filename="AUTORUN.INF") is None
    assert parse_dicom_metadata(b"not a dicom file" * 20, filename="readme.txt") is None

    # Grayscale int16 decoding + PNG thumbnail
    dcm_path = tmp_path / "slice.dcm"
    dcm_path.write_bytes(dcm_bytes)
    frame = decode_dicom_frame(dcm_path, frame_index=0)
    assert frame.pixel_format == "int16"
    assert frame.rows == 32 and frame.cols == 32
    arr = np.frombuffer(frame.data, dtype="<i2").reshape(32, 32)
    assert int(arr[10, 10]) == 500
    assert int(arr[0, 0]) == 750

    thumb = render_dicom_thumbnail_png(dcm_path)
    assert thumb.startswith(b"\x89PNG\r\n\x1a\n")

    # Multi-frame grayscale decoding
    mf_bytes = _make_synthetic_dicom(
        study_uid=study_uid, series_uid=series_uid, num_frames=3, fill_value=100
    )
    mf_path = tmp_path / "mf.dcm"
    mf_path.write_bytes(mf_bytes)
    f2 = decode_dicom_frame(mf_path, frame_index=2)
    arr2 = np.frombuffer(f2.data, dtype="<i2").reshape(32, 32)
    assert int(arr2[5, 5]) == 300

    # Color RGB decoding
    rgb_bytes = _make_synthetic_dicom(study_uid=study_uid, series_uid=series_uid, rgb=True)
    rgb_path = tmp_path / "rgb.dcm"
    rgb_path.write_bytes(rgb_bytes)
    rgb_frame = decode_dicom_frame(rgb_path, frame_index=0)
    assert rgb_frame.pixel_format == "rgb8"
    rgb_arr = np.frombuffer(rgb_frame.data, dtype=np.uint8).reshape(32, 32, 3)
    assert tuple(int(c) for c in rgb_arr[0, 0]) == (200, 80, 40)


def test_dicom_folder_batch_upload_viewer_zip_export_and_delete(app, settings, passphrase) -> None:
    study_uid = generate_uid()
    ser1_uid = generate_uid()
    ser2_uid = generate_uid()

    # Upload slices intentionally out of Z order to verify anatomical sorting
    s1_z10 = _make_synthetic_dicom(
        study_uid=study_uid,
        series_uid=ser1_uid,
        patient_name="MEHTA^AARAV",  # matches former_names!
        series_number=1,
        series_desc="AXIAL T2",
        instance_number=3,
        slice_z=10.0,
        fill_value=300,
    )
    s1_z0 = _make_synthetic_dicom(
        study_uid=study_uid,
        series_uid=ser1_uid,
        patient_name="MEHTA^AARAV",
        series_number=1,
        series_desc="AXIAL T2",
        instance_number=1,
        slice_z=0.0,
        fill_value=100,
    )
    s1_z5 = _make_synthetic_dicom(
        study_uid=study_uid,
        series_uid=ser1_uid,
        patient_name="MEHTA^AARAV",
        series_number=1,
        series_desc="AXIAL T2",
        instance_number=2,
        slice_z=5.0,
        fill_value=200,
    )
    s2_1 = _make_synthetic_dicom(
        study_uid=study_uid,
        series_uid=ser2_uid,
        patient_name="MEHTA^AARAV",
        series_number=2,
        series_desc="SAGITTAL T1",
        instance_number=1,
        slice_z=-4.0,
        fill_value=450,
    )

    with TestClient(app) as client:
        _login(client, passphrase)
        m_resp = client.post(
            "/api/members",
            json={"name": "Aarav Sharma", "former_names": ["Aarav Mehta"]},
        )
        assert m_resp.status_code == 201
        member_id = m_resp.json()["id"]

        # 1. Start batched folder study upload
        start = client.post(
            f"/api/members/{member_id}/dicom/studies",
            json={"notes": "Baseline MRI brain", "original_filename": "MRI_BRAIN_CD"},
        )
        assert start.status_code == 201
        doc_id = start.json()["document_id"]

        # 2. Batch 1: out-of-order slices + non-DICOM CD junk
        b1 = client.post(
            f"/api/members/{member_id}/dicom/studies/{doc_id}/instances",
            files=[
                ("files", ("IM00003", s1_z10, "application/octet-stream")),
                ("files", ("IM00001", s1_z0, "application/octet-stream")),
                ("files", ("AUTORUN.INF", b"[autorun]\nopen=cd.exe\n", "text/plain")),
            ],
        )
        assert b1.status_code == 200
        assert b1.json()["added"] == 2
        assert b1.json()["skipped"] == 1

        # 3. Batch 2: remaining slice + second series + duplicate of IM00001
        b2 = client.post(
            f"/api/members/{member_id}/dicom/studies/{doc_id}/instances",
            files=[
                ("files", ("IM00002", s1_z5, "application/octet-stream")),
                ("files", ("IM00001", s1_z0, "application/octet-stream")),  # duplicate
                ("files", ("SAG01.dcm", s2_1, "application/dicom")),
            ],
        )
        assert b2.status_code == 200
        assert b2.json()["added"] == 2
        assert b2.json()["duplicates"] == 1
        assert b2.json()["series_count"] == 2
        assert b2.json()["total_instances"] == 4

        # 4. Finalize study
        fin = client.post(f"/api/members/{member_id}/dicom/studies/{doc_id}/finalize", json={})
        assert fin.status_code == 200
        payload = fin.json()
        assert payload["document"]["status"] == "completed"
        assert payload["document"]["kind"] == "dicom"
        assert payload["document"]["modality"] == "dicom"
        assert payload["document"]["page_count"] == 4
        assert payload["document"]["report_date"] == "2025-05-14"
        assert payload["document"]["extracted_patient_name"] == "Aarav Mehta"
        # Matches former_names -> zero mismatch!
        assert payload["document"]["patient_mismatch"] == 0
        assert len(payload["series"]) == 2

        # Series 1 slices must be anatomically sorted by slice_location (0.0, 5.0, 10.0)
        ser1 = payload["series"][0]
        assert ser1["series_description"] == "AXIAL T2"
        assert [i["slice_location"] for i in ser1["instances"]] == [0.0, 5.0, 10.0]

        # 5. Appears in ?kind=dicom filter and FTS5 search
        listed = client.get(f"/api/members/{member_id}/documents?kind=dicom")
        assert listed.status_code == 200
        assert [d["id"] for d in listed.json()] == [doc_id]

        search = client.get(f"/api/members/{member_id}/search?q=Brain")
        assert search.status_code == 200
        assert any(h["document_id"] == doc_id for h in search.json()["hits"])

        # 6. Fetch 16-bit pixel frame
        first_inst_id = ser1["instances"][0]["id"]
        px = client.get(
            f"/api/members/{member_id}/dicom/studies/{doc_id}/instances/{first_inst_id}/pixels"
        )
        assert px.status_code == 200
        assert px.headers["X-Dicom-Format"] == "int16"
        assert px.headers["X-Dicom-Rows"] == "32"
        assert px.headers["X-Dicom-Cols"] == "32"
        assert len(px.content) == 32 * 32 * 2

        # 7. Series thumbnail (generates & caches PNG)
        thumb = client.get(
            f"/api/members/{member_id}/dicom/studies/{doc_id}/series/{ser1['id']}/thumbnail"
        )
        assert thumb.status_code == 200
        assert thumb.headers["content-type"] == "image/png"
        assert thumb.content.startswith(b"\x89PNG\r\n\x1a\n")

        # 8. Download original study as .zip
        dl = client.get(f"/api/members/{member_id}/documents/{doc_id}/file")
        assert dl.status_code == 200
        assert dl.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
            names = zf.namelist()
            assert len(names) == 4
            assert all(n.endswith(".dcm") for n in names)

        # 9. Re-extract is cleanly rejected for DICOM studies
        reex = client.post(f"/api/members/{member_id}/documents/{doc_id}/reextract")
        assert reex.status_code == 400

        # 10. Delete removes DB rows AND on-disk DICOM directory
        study_dir = Path(settings.data_dir) / "files" / member_id / "dicom" / doc_id
        assert study_dir.is_dir()
        deleted = client.delete(f"/api/members/{member_id}/documents/{doc_id}")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert not study_dir.exists()


def test_dicom_zip_upload_mismatch_and_member_isolation(app, passphrase) -> None:
    study_uid = generate_uid()
    series_uid = generate_uid()
    dcm1 = _make_synthetic_dicom(
        study_uid=study_uid,
        series_uid=series_uid,
        patient_name="KUMAR^ROHAN",
        series_desc="CORONAL FLAIR",
        instance_number=1,
        slice_z=1.0,
    )
    dcm2 = _make_synthetic_dicom(
        study_uid=study_uid,
        series_uid=series_uid,
        patient_name="KUMAR^ROHAN",
        series_desc="CORONAL FLAIR",
        instance_number=2,
        slice_z=5.0,
    )

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("CD_EXPORT/AUTORUN.INF", b"[autorun]\n")
        zf.writestr("__MACOSX/._IM00001", b"appledouble")
        zf.writestr("CD_EXPORT/DICOM/ST00001/SE00001/IM00001", dcm1)
        zf.writestr("CD_EXPORT/DICOM/ST00001/SE00001/IM00002", dcm2)
    zip_bytes = zip_buf.getvalue()

    with TestClient(app) as client:
        # Unauthenticated rejected
        assert client.get("/api/members/m1/dicom/studies/d1").status_code == 401

        _login(client, passphrase)
        m1 = client.post("/api/members", json={"name": "Meera Nair"}).json()["id"]
        m2 = client.post("/api/members", json={"name": "Rohan Kumar"}).json()["id"]
        scen = client.post(
            f"/api/members/{m1}/scenarios", json={"title": "Headache Workup"}
        ).json()["id"]

        up = client.post(
            f"/api/members/{m1}/dicom/upload",
            files=[("files", ("mri_export.zip", zip_bytes, "application/zip"))],
            data={"title": "MRI Brain Export", "scenario_ids": str(scen)},
        )
        assert up.status_code == 201
        body = up.json()
        doc_id = body["document"]["id"]
        series_id = body["series"][0]["id"]
        inst_id = body["series"][0]["instances"][0]["id"]

        assert body["added"] == 2
        assert body["document"]["title"] == "MRI Brain Export"
        assert body["document"]["patient_mismatch"] == 1
        assert body["document"]["extracted_patient_name"] == "Rohan Kumar"
        assert body["document"]["scenario_ids"] == [scen]

        # Member B MUST get 404 (never 403) on every DICOM route for Member A's study
        assert client.get(f"/api/members/{m2}/dicom/studies/{doc_id}").status_code == 404
        assert (
            client.get(
                f"/api/members/{m2}/dicom/studies/{doc_id}/instances/{inst_id}/pixels"
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/members/{m2}/dicom/studies/{doc_id}/series/{series_id}/thumbnail"
            ).status_code
            == 404
        )
        assert client.get(f"/api/members/{m2}/documents/{doc_id}/file").status_code == 404
