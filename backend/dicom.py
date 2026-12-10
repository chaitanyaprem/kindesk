"""DICOM study/series/instance parser, pixel decoder, and thumbnail renderer.

Supports single-file, multi-file folder, and .zip DICOM imaging studies (MRI, CT,
CR/DX X-ray, Ultrasound, etc.) using pydicom + pylibjpeg codecs.

Privacy & safety:
- All storage paths are strictly confined inside the member's vault directory.
- Zip extraction enforces entry count, per-file size, and total uncompressed size
  guards, and skips non-DICOM CD companion files (AUTORUN.INF, .exe, __MACOSX).
"""
from __future__ import annotations

import hashlib
import io
import math
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import numpy as np
import pydicom
from PIL import Image
from pydicom.multival import MultiValue
from pydicom.pixels import apply_color_lut, convert_color_space

# ---------------------------------------------------------------------------
# Limits & constants
# ---------------------------------------------------------------------------

MAX_DICOM_INSTANCE_BYTES = 250 * 1024 * 1024  # 250 MB single enhanced/cine DICOM
MAX_DICOM_ZIP_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB compressed or uncompressed zip cap
MAX_DICOM_ZIP_ENTRIES = 5_000
MAX_STUDY_INSTANCES = 5_000
_DICOM_EXTENSIONS = {".dcm", ".dic", ".dicom", ".ima"}
_SKIP_EXTENSIONS = {
    ".exe", ".dll", ".bat", ".cmd", ".inf", ".ini", ".txt", ".html", ".htm",
    ".css", ".js", ".json", ".xml", ".pdf", ".jpg", ".jpeg", ".png", ".gif",
    ".bmp", ".tif", ".tiff", ".ico", ".mp4", ".avi", ".mov", ".doc", ".docx",
    ".zip", ".rar", ".7z", ".gz", ".tar", ".ds_store", ".db", ".sh", ".app",
}
_NON_IMAGE_SOP_CLASSES = {
    "1.2.840.10008.1.3.10",  # Media Storage Directory Storage (DICOMDIR)
    "1.2.840.10008.5.1.4.1.1.11.1",  # Grayscale Softcopy Presentation State
    "1.2.840.10008.5.1.4.1.1.88.11",  # Basic Text SR
    "1.2.840.10008.5.1.4.1.1.88.22",  # Enhanced SR
    "1.2.840.10008.5.1.4.1.1.88.33",  # Comprehensive SR
    "1.2.840.10008.5.1.4.1.1.88.59",  # Key Object Selection
    "1.2.840.10008.5.1.4.1.1.66",  # Raw Data Storage
}

_SAFE_PATH_RE = re.compile(r"[^A-Za-z0-9._-]+")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def is_dicom_magic(data: bytes) -> bool:
    """True when ``data`` carries the standard Part 10 'DICM' preamble at offset 128."""
    return len(data) >= 132 and data[128:132] == b"DICM"


def should_attempt_dicom(filename: str | None, data: bytes) -> bool:
    """Fast pre-filter before calling pydicom.dcmread.

    Accepts any file with the standard 'DICM' magic header (even with no
    extension, like ``IM00001``) or explicit DICOM extensions when the 128-byte
    preamble is absent. Rejects obvious non-DICOM CD companion files.
    """
    if len(data) < 64:
        return False
    if is_dicom_magic(data):
        return True
    name = (filename or "").strip()
    base = Path(name).name.lower() if name else ""
    if not base or base == "dicomdir" or base.startswith("."):
        return False
    ext = Path(base).suffix
    if ext in _SKIP_EXTENSIONS:
        return False
    return ext in _DICOM_EXTENSIONS


def format_dicom_patient_name(raw: object) -> str | None:
    """Convert DICOM PersonName (``LAST^FIRST^MIDDLE^PREFIX^SUFFIX``) to display order.

    ``DOE^JANE^M`` -> ``Jane M Doe`` (preserving capitalization if mixed-case).
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    # Strip alphabetic=ideographic=phonetic secondary representations.
    text = text.split("=")[0].strip()
    if not text:
        return None
    if "^" in text:
        parts = [p.strip() for p in text.split("^")]
        last = parts[0] if len(parts) > 0 else ""
        first = parts[1] if len(parts) > 1 else ""
        middle = parts[2] if len(parts) > 2 else ""
        ordered = [p for p in (first, middle, last) if p]
        joined = " ".join(ordered).strip()
    else:
        joined = re.sub(r"\s+", " ", text).strip()
    if not joined:
        return None
    # If all uppercase (very common on scanners), title-case for display/matching.
    if joined.isupper():
        joined = " ".join(w.capitalize() for w in joined.split())
    return joined


def format_dicom_date(raw: object) -> str | None:
    """Parse DICOM DA (``YYYYMMDD``, or month precision ``YYYYMM``/``YYYYMM00``)
    into ISO ``YYYY-MM-DD`` (partial months normalize to day ``01``)."""
    if raw is None:
        return None
    digits = re.sub(r"[^0-9]", "", str(raw).strip())
    if len(digits) >= 8:
        y, m, d = int(digits[0:4]), int(digits[4:6]), int(digits[6:8])
        if 1900 <= y <= 2100 and 1 <= m <= 12:
            if d == 0:
                return f"{y:04d}-{m:02d}-01"
            if 1 <= d <= 31:
                return f"{y:04d}-{m:02d}-{d:02d}"
        return None
    if len(digits) == 6:
        y, m = int(digits[0:4]), int(digits[4:6])
        if 1900 <= y <= 2100 and 1 <= m <= 12:
            return f"{y:04d}-{m:02d}-01"
    return None


def _first_float(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, (MultiValue, list, tuple)):
        if not value:
            return None
        value = value[0]
    try:
        num = float(str(value).strip())
        return num if math.isfinite(num) else None
    except (ValueError, TypeError):
        return None


def _safe_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


def _clean_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _compute_slice_location(ds: pydicom.Dataset) -> float | None:
    """Compute a consistent anatomical slice position for stack ordering.

    Prefers the projection of ``ImagePositionPatient`` onto the slice normal
    derived from ``ImageOrientationPatient`` (handles axial, sagittal, coronal,
    and oblique acquisitions accurately); falls back to ``SliceLocation``.
    """
    ipp = getattr(ds, "ImagePositionPatient", None)
    iop = getattr(ds, "ImageOrientationPatient", None)
    if ipp is not None and iop is not None and len(ipp) == 3 and len(iop) == 6:
        try:
            pos = np.array([float(x) for x in ipp], dtype=np.float64)
            row = np.array([float(x) for x in iop[:3]], dtype=np.float64)
            col = np.array([float(x) for x in iop[3:6]], dtype=np.float64)
            normal = np.cross(row, col)
            norm_len = float(np.linalg.norm(normal))
            if norm_len > 1e-6:
                val = float(np.dot(pos, normal / norm_len))
                if math.isfinite(val):
                    return round(val, 4)
        except (ValueError, TypeError):
            pass
    return _first_float(getattr(ds, "SliceLocation", None))


def _pixel_spacing(ds: pydicom.Dataset) -> tuple[float | None, float | None]:
    ps = getattr(ds, "PixelSpacing", None) or getattr(ds, "ImagerPixelSpacing", None)
    if ps is not None and len(ps) >= 2:
        try:
            y = float(ps[0])
            x = float(ps[1])
            if math.isfinite(y) and math.isfinite(x) and y > 0 and x > 0:
                return (y, x)
        except (ValueError, TypeError):
            pass
    return (None, None)


# ---------------------------------------------------------------------------
# Metadata parsing
# ---------------------------------------------------------------------------


@dataclass
class DicomInstanceMeta:
    study_uid: str
    series_uid: str
    sop_instance_uid: str
    study_date: str | None
    study_description: str | None
    series_description: str | None
    series_number: int | None
    instance_number: int | None
    slice_location: float | None
    modality: str | None
    body_part: str | None
    institution_name: str | None
    patient_name: str | None
    rows: int
    cols: int
    num_frames: int
    window_center: float | None
    window_width: float | None
    rescale_slope: float
    rescale_intercept: float
    photometric: str
    pixel_spacing_y: float | None
    pixel_spacing_x: float | None
    slice_thickness: float | None
    sha256: str


def parse_dicom_metadata(
    data: bytes, filename: str | None = None
) -> DicomInstanceMeta | None:
    """Parse DICOM headers without decompressing pixel bytes.

    Returns ``None`` when ``data`` is not a displayable DICOM image (e.g.
    DICOMDIR, non-DICOM file, or non-image SR/GSPS object).
    """
    if not should_attempt_dicom(filename, data):
        return None
    has_magic = is_dicom_magic(data)
    try:
        ds = pydicom.dcmread(
            io.BytesIO(data),
            force=not has_magic,
            defer_size="1 KB",
        )
    except Exception:
        return None

    sop_class = _clean_str(getattr(ds, "SOPClassUID", None))
    if sop_class in _NON_IMAGE_SOP_CLASSES:
        return None

    has_pixel = (
        (0x7FE0, 0x0010) in ds
        or (0x7FE0, 0x0008) in ds
        or (0x7FE0, 0x0009) in ds
    )
    rows = _safe_int(getattr(ds, "Rows", None))
    cols = _safe_int(getattr(ds, "Columns", None))
    if not has_pixel or not rows or not cols or rows <= 0 or cols <= 0:
        return None

    digest = hashlib.sha256(data).hexdigest()
    study_uid = _clean_str(getattr(ds, "StudyInstanceUID", None)) or f"local.study.{digest[:16]}"
    series_uid = _clean_str(getattr(ds, "SeriesInstanceUID", None)) or f"local.series.{digest[:16]}"
    sop_uid = _clean_str(getattr(ds, "SOPInstanceUID", None)) or f"local.sop.{digest[:24]}"

    num_frames = _safe_int(getattr(ds, "NumberOfFrames", None)) or 1
    if num_frames < 1:
        num_frames = 1

    slope = _first_float(getattr(ds, "RescaleSlope", None))
    intercept = _first_float(getattr(ds, "RescaleIntercept", None))
    if slope is None or slope == 0:
        slope = 1.0
    if intercept is None:
        intercept = 0.0

    wc = _first_float(getattr(ds, "WindowCenter", None))
    ww = _first_float(getattr(ds, "WindowWidth", None))
    if ww is not None and ww <= 0:
        ww = None

    ps_y, ps_x = _pixel_spacing(ds)
    study_date = (
        format_dicom_date(getattr(ds, "StudyDate", None))
        or format_dicom_date(getattr(ds, "SeriesDate", None))
        or format_dicom_date(getattr(ds, "AcquisitionDate", None))
        or format_dicom_date(getattr(ds, "ContentDate", None))
    )

    return DicomInstanceMeta(
        study_uid=study_uid,
        series_uid=series_uid,
        sop_instance_uid=sop_uid,
        study_date=study_date,
        study_description=_clean_str(getattr(ds, "StudyDescription", None)),
        series_description=(
            _clean_str(getattr(ds, "SeriesDescription", None))
            or _clean_str(getattr(ds, "ProtocolName", None))
        ),
        series_number=_safe_int(getattr(ds, "SeriesNumber", None)),
        instance_number=_safe_int(getattr(ds, "InstanceNumber", None)),
        slice_location=_compute_slice_location(ds),
        modality=(_clean_str(getattr(ds, "Modality", None)) or "OT").upper(),
        body_part=_clean_str(getattr(ds, "BodyPartExamined", None)),
        institution_name=_clean_str(getattr(ds, "InstitutionName", None)),
        patient_name=format_dicom_patient_name(getattr(ds, "PatientName", None)),
        rows=rows,
        cols=cols,
        num_frames=num_frames,
        window_center=wc,
        window_width=ww,
        rescale_slope=slope,
        rescale_intercept=intercept,
        photometric=(_clean_str(getattr(ds, "PhotometricInterpretation", None)) or "MONOCHROME2").upper(),
        pixel_spacing_y=ps_y,
        pixel_spacing_x=ps_x,
        slice_thickness=_first_float(getattr(ds, "SliceThickness", None)),
        sha256=digest,
    )


# ---------------------------------------------------------------------------
# Zip streaming helper
# ---------------------------------------------------------------------------


def iter_zip_dicom_entries(zip_bytes: bytes) -> Iterator[tuple[str, bytes]]:
    """Safely yield ``(entry_name, raw_bytes)`` for candidate DICOM entries in a zip.

    Enforces zip-bomb size/count caps and skips directories, macOS metadata, and
    obvious non-DICOM files. Raises ``ValueError`` if the archive is corrupt or
    exceeds safety caps.
    """
    if len(zip_bytes) > MAX_DICOM_ZIP_BYTES:
        raise ValueError("ZIP archive exceeds the 2 GB size limit")
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid or corrupted ZIP archive") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_DICOM_ZIP_ENTRIES * 2:
            raise ValueError(f"ZIP archive has too many entries (max {MAX_DICOM_ZIP_ENTRIES * 2})")
        total_uncompressed = 0
        yielded = 0
        for info in infos:
            if info.is_dir():
                continue
            name = info.filename.replace("\\", "/")
            # Skip macOS resource forks and hidden dotfiles
            parts = [p for p in name.split("/") if p]
            if not parts or any(p == "__MACOSX" or p.startswith("._") for p in parts):
                continue
            base = parts[-1].lower()
            if base == "dicomdir" or base.startswith("."):
                continue
            ext = Path(base).suffix
            if ext in _SKIP_EXTENSIONS:
                continue
            if info.file_size > MAX_DICOM_INSTANCE_BYTES:
                continue
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_DICOM_ZIP_BYTES:
                raise ValueError("Uncompressed ZIP contents exceed the 2 GB size limit")
            if yielded >= MAX_DICOM_ZIP_ENTRIES:
                raise ValueError(f"ZIP contains more than {MAX_DICOM_ZIP_ENTRIES} candidate files")
            with zf.open(info, "r") as fh:
                raw = fh.read(MAX_DICOM_INSTANCE_BYTES + 1)
            if len(raw) > MAX_DICOM_INSTANCE_BYTES:
                continue
            if should_attempt_dicom(parts[-1], raw):
                yielded += 1
                yield parts[-1], raw


# ---------------------------------------------------------------------------
# Pixel decoding for interactive 16-bit client W/L + thumbnails
# ---------------------------------------------------------------------------


@dataclass
class DecodedFrame:
    rows: int
    cols: int
    pixel_format: str  # "int16" (little-endian signed 16-bit grayscale) or "rgb8" (H*W*3 uint8)
    data: bytes
    window_center: float
    window_width: float
    photometric: str
    min_val: float
    max_val: float


def _extract_frame_array(ds: pydicom.Dataset, frame_index: int) -> tuple[np.ndarray, bool, str]:
    """Return ``(2D or HxWx3 numpy array, is_color, photometric)`` for one frame."""
    photometric = (_clean_str(getattr(ds, "PhotometricInterpretation", None)) or "MONOCHROME2").upper()
    arr = ds.pixel_array
    samples_per_pixel = _safe_int(getattr(ds, "SamplesPerPixel", None)) or 1

    # Select frame when multi-frame
    if samples_per_pixel > 1:
        # Either (H, W, C) or (F, H, W, C)
        if arr.ndim == 4:
            idx = max(0, min(frame_index, arr.shape[0] - 1))
            arr = arr[idx]
        # Convert YBR to RGB if needed
        if photometric.startswith("YBR"):
            try:
                arr = convert_color_space(arr, photometric, "RGB")
                photometric = "RGB"
            except Exception:
                pass
        return arr, True, photometric

    # Single sample per pixel
    if arr.ndim == 3:
        idx = max(0, min(frame_index, arr.shape[0] - 1))
        arr = arr[idx]

    if photometric == "PALETTE COLOR":
        try:
            rgb = apply_color_lut(arr, ds)
            if rgb.dtype != np.uint8:
                max_v = float(rgb.max()) or 1.0
                rgb = np.clip((rgb.astype(np.float32) / max_v) * 255.0, 0, 255).astype(np.uint8)
            return rgb, True, "RGB"
        except Exception:
            pass

    return arr, False, photometric


def decode_dicom_frame(path: Path, frame_index: int = 0) -> DecodedFrame:
    """Decode one frame of a stored DICOM file into client-ready pixels.

    - Grayscale (MRI/CT/X-ray): applies RescaleSlope/RescaleIntercept and
      returns little-endian ``int16`` bytes so the browser can perform 60 FPS
      client-side Window/Level without server round-trips.
    - Color (Ultrasound/Secondary Capture): returns packed ``uint8`` RGB bytes.
    """
    ds = pydicom.dcmread(str(path), force=True)
    arr, is_color, photometric = _extract_frame_array(ds, frame_index)

    if is_color:
        if arr.ndim == 2:
            arr = np.stack([arr, arr, arr], axis=-1)
        elif arr.shape[-1] > 3:
            arr = arr[..., :3]
        if arr.dtype != np.uint8:
            arr_f = arr.astype(np.float32)
            lo, hi = float(arr_f.min()), float(arr_f.max())
            scale = 255.0 / (hi - lo) if hi > lo else 1.0
            arr = np.clip((arr_f - lo) * scale, 0, 255).astype(np.uint8)
        arr = np.ascontiguousarray(arr, dtype=np.uint8)
        rows, cols = int(arr.shape[0]), int(arr.shape[1])
        return DecodedFrame(
            rows=rows,
            cols=cols,
            pixel_format="rgb8",
            data=arr.tobytes(),
            window_center=128.0,
            window_width=255.0,
            photometric="RGB",
            min_val=0.0,
            max_val=255.0,
        )

    slope = _first_float(getattr(ds, "RescaleSlope", None))
    intercept = _first_float(getattr(ds, "RescaleIntercept", None))
    if slope is None or slope == 0:
        slope = 1.0
    if intercept is None:
        intercept = 0.0

    vals = arr.astype(np.float32) * float(slope) + float(intercept)
    rows, cols = int(vals.shape[0]), int(vals.shape[1])

    wc = _first_float(getattr(ds, "WindowCenter", None))
    ww = _first_float(getattr(ds, "WindowWidth", None))
    if ww is not None and ww <= 0:
        ww = None

    vmin = float(np.min(vals))
    vmax = float(np.max(vals))

    # If the rescaled values exceed signed int16 bounds, linearly compress into [-32000, 32000]
    # and map WC/WW into the exact same coordinate space so W/L stays faithful.
    if vmin < -32768.0 or vmax > 32767.0:
        span = vmax - vmin
        if span > 0:
            scale = 64000.0 / span
            vals = (vals - vmin) * scale - 32000.0
            if wc is not None and ww is not None:
                wc = (wc - vmin) * scale - 32000.0
                ww = max(1.0, ww * scale)
            vmin, vmax = -32000.0, 32000.0
        else:
            vals = np.zeros_like(vals, dtype=np.float32)
            vmin, vmax = 0.0, 0.0

    int16_arr = np.ascontiguousarray(np.rint(vals).astype("<i2"))

    # Compute sensible default W/L from robust percentiles if header lacks it
    if wc is None or ww is None:
        p1, p99 = np.percentile(vals, [1.0, 99.0])
        if p99 > p1:
            wc = float((p1 + p99) * 0.5)
            ww = float(max(1.0, p99 - p1))
        else:
            wc = float((vmin + vmax) * 0.5)
            ww = float(max(1.0, vmax - vmin))

    return DecodedFrame(
        rows=rows,
        cols=cols,
        pixel_format="int16",
        data=int16_arr.tobytes(),
        window_center=round(float(wc), 2),
        window_width=round(max(1.0, float(ww)), 2),
        photometric=photometric,
        min_val=round(vmin, 2),
        max_val=round(vmax, 2),
    )


def render_dicom_thumbnail_png(path: Path, max_edge: int = 160) -> bytes:
    """Render a small grayscale/RGB preview PNG for the series picker sidebar."""
    decoded = decode_dicom_frame(path, frame_index=0)
    if decoded.pixel_format == "rgb8":
        arr = np.frombuffer(decoded.data, dtype=np.uint8).reshape(decoded.rows, decoded.cols, 3)
        img = Image.fromarray(arr, mode="RGB")
    else:
        arr = np.frombuffer(decoded.data, dtype="<i2").reshape(decoded.rows, decoded.cols).astype(np.float32)
        lo = decoded.window_center - decoded.window_width / 2.0
        hi = decoded.window_center + decoded.window_width / 2.0
        if hi <= lo:
            hi = lo + 1.0
        norm = np.clip((arr - lo) / (hi - lo), 0.0, 1.0)
        if decoded.photometric == "MONOCHROME1":
            norm = 1.0 - norm
        u8 = (norm * 255.0).astype(np.uint8)
        img = Image.fromarray(u8, mode="L").convert("RGB")

    img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def safe_zip_component(text: str | None, fallback: str) -> str:
    """Sanitize a DICOM description into a portable zip folder/file name."""
    cleaned = _SAFE_PATH_RE.sub("_", (text or "").strip()).strip("._-")
    return (cleaned[:48] or fallback)
