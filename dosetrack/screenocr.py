"""Dose screens read with physicist-drawn templates (v0.16).

Some units send no dose report, only a picture of the dose summary (a secondary capture: Siemens "Patient
Protocol", GE "Dose Report" screen save, older C-arms' exam summary). DoseTrack reads those pictures like this:

  1. The first screen from a new layout (manufacturer, model, software version, image size) waits for a template.
  2. A physicist opens it and draws a box around each value (DLP total, CTDIvol column, Air Kerma, DAP, fluoro time)
     and picks its unit. The boxes are stored as fractions of the image, so they are reused for every later screen
     with the same layout.
  3. Each later screen is read with the local Tesseract OCR engine (no network, nothing leaves the server).
     Every value is checked: it must read cleanly, with good confidence, and be plausible. A screen where anything
     fails goes to the review queue; this also catches software updates that move values around.
  4. Values read this way are stored as "dose screen, unconfirmed" until a physicist checks them against the
     image and confirms. Then the image is deleted (patient details are burned into the pixels).

The image is kept only until it is confirmed or screen_keep_days pass. (The other pixel data DoseTrack keeps is
the reduced localizer picture, see anatomy.py.)
"""

from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
import zlib
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from pydicom.dataset import Dataset
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import DoseScreen, ScreenTemplate, Study

log = logging.getLogger(__name__)

# ----------------------------------------------------------------------------- fields a box can hold

# field -> (label, modality, kind, units {unit: factor to the stored unit}, stored unit, (lo, hi) plausible range)
FIELDS: dict[str, dict] = {
    "dlp_total": dict(label="Total DLP", mod="CT", kind="value", units={"mGy·cm": 1.0, "Gy·cm": 1000.0},
                      store="mGy·cm", rng=(0.5, 30000)),
    "ctdivol": dict(label="CTDIvol (one per row)", mod="CT", kind="column", units={"mGy": 1.0},
                    store="mGy", rng=(0.01, 3000)),
    "dlp": dict(label="DLP (one per row)", mod="CT", kind="column", units={"mGy·cm": 1.0}, store="mGy·cm",
                rng=(0.01, 30000)),
    "kvp": dict(label="kV (one per row)", mod="CT", kind="column", units={"kV": 1.0}, store="kV", rng=(60, 150)),
    "kap_total": dict(label="Total DAP / KAP", mod="XA", kind="value",
                      units={"Gy·cm²": 1.0, "mGy·cm²": 0.001, "cGy·cm²": 0.01, "dGy·cm²": 0.1, "µGy·m²": 0.01,
                             "mGy·m²": 10.0},
                      store="Gy·cm²", rng=(0.0001, 3000)),
    "kar_total": dict(label="Total Air Kerma (Ka,r)", mod="XA", kind="value", units={"mGy": 0.001, "Gy": 1.0},
                      store="Gy", rng=(0.00001, 30)),
    "fluoro_time": dict(label="Fluoro time", mod="XA", kind="value", units={"min": 60.0, "s": 1.0, "mm:ss": 1.0,
                                                                          "h:mm:ss": 1.0},
                        store="s", rng=(0.1, 6 * 3600)),
    "fluoro_kap": dict(label="Fluoro DAP", mod="XA", kind="value",
                       units={"Gy·cm²": 1.0, "mGy·cm²": 0.001, "cGy·cm²": 0.01, "dGy·cm²": 0.1, "µGy·m²": 0.01},
                       store="Gy·cm²", rng=(0.0001, 3000)),
    "acq_kap": dict(label="Acquisition DAP", mod="XA", kind="value",
                    units={"Gy·cm²": 1.0, "mGy·cm²": 0.001, "cGy·cm²": 0.01, "dGy·cm²": 0.1, "µGy·m²": 0.01},
                    store="Gy·cm²", rng=(0.0001, 3000)),
    "fluoro_kar": dict(label="Fluoro Air Kerma", mod="XA", kind="value", units={"mGy": 0.001, "Gy": 1.0},
                       store="Gy", rng=(0.00001, 30)),
    "acq_kar": dict(label="Acquisition Air Kerma", mod="XA", kind="value", units={"mGy": 0.001, "Gy": 1.0},
                    store="Gy", rng=(0.00001, 30)),
    "frames": dict(label="Frames / images", mod="XA", kind="value", units={"": 1.0}, store="", rng=(0, 100000)),
    # v0.16.2 biplane: one box per plane (totals are the sum; peak plane Ka,r kept for the alert rules)
    "kap_a": dict(label="Plane A (frontal) DAP", mod="XA", kind="value", units={"Gy·cm²": 1.0, "mGy·cm²": 0.001, "cGy·cm²": 0.01, "dGy·cm²": 0.1, "µGy·m²": 0.01}, store="Gy·cm²",
                  rng=(0.0001, 3000)),
    "kar_a": dict(label="Plane A (frontal) Air Kerma", mod="XA", kind="value", units={"mGy": 0.001, "Gy": 1.0, "µGy": 1e-6}, store="Gy",
                  rng=(0.00001, 30)),
    "kap_b": dict(label="Plane B (lateral) DAP", mod="XA", kind="value", units={"Gy·cm²": 1.0, "mGy·cm²": 0.001, "cGy·cm²": 0.01, "dGy·cm²": 0.1, "µGy·m²": 0.01}, store="Gy·cm²",
                  rng=(0.0001, 3000)),
    "kar_b": dict(label="Plane B (lateral) Air Kerma", mod="XA", kind="value", units={"mGy": 0.001, "Gy": 1.0, "µGy": 1e-6}, store="Gy",
                  rng=(0.00001, 30)),
    # v0.16.2 run table: one number per run (row); gives an approximate skin dose map from the angles
    "run_kar": dict(label="Air Kerma per run", mod="XA", kind="column", units={"mGy": 0.001, "Gy": 1.0, "µGy": 1e-6}, store="Gy", rng=(0, 30)),
    "run_kap": dict(label="DAP per run", mod="XA", kind="column", units={"Gy·cm²": 1.0, "mGy·cm²": 0.001, "cGy·cm²": 0.01, "dGy·cm²": 0.1, "µGy·m²": 0.01}, store="Gy·cm²", rng=(0, 3000)),
    "run_primary": dict(label="RAO / LAO angle per run", mod="XA", kind="column", units={"°": 1.0}, store="°",
                        rng=(-180, 180), parse="angle_p"),
    "run_secondary": dict(label="CRA / CAU angle per run", mod="XA", kind="column", units={"°": 1.0}, store="°",
                          rng=(-90, 90), parse="angle_s"),
    "run_kv": dict(label="kV per run", mod="XA", kind="column", units={"kV": 1.0}, store="kV", rng=(40, 150)),
    "run_plane": dict(label="Plane per run (A / B)", mod="XA", kind="column", units={"": 1.0}, store="",
                      rng=(1, 2), parse="plane"),
}
# one of each tuple must be present
REQUIRED = {"CT": [("dlp_total", "dlp")], "XA": [("kap_total", "kar_total", "kap_a", "kar_a", "run_kar", "run_kap")]}
LETTERS = "RAOLCUBFTNraolcubftn "  # RAO/LAO/CRA/CAU and plane A/B (Frontal/Lateral) in angle and plane columns
MIN_CONF = 60.0  # tesseract word confidence (0-100) below which a value goes to review

SC_CLASSES = {
    "1.2.840.10008.5.1.4.1.1.7",  # Secondary Capture
    "1.2.840.10008.5.1.4.1.1.7.1", "1.2.840.10008.5.1.4.1.1.7.2", "1.2.840.10008.5.1.4.1.1.7.3",
    "1.2.840.10008.5.1.4.1.1.7.4",  # Multi-frame SC (single bit, byte, word, true colour)
}
SCREEN_WORDS = ("dose report", "dose info", "dose summary", "patient protocol", "exam protocol", "dose screen",
                "radiation dose", "dose record", "exposure summary", "examination summary", "dosis", "dose")


def is_dose_screen(ds: Dataset) -> bool:
    cls = str(ds.get("SOPClassUID", ""))
    itype = {str(x).upper() for x in (ds.get("ImageType") or [])}
    desc = " ".join(str(ds.get(k, "") or "") for k in ("SeriesDescription", "ImageComments", "DerivationDescription"))
    desc = desc.lower()
    worded = any(w in desc for w in SCREEN_WORDS)
    if "SCREEN SAVE" in itype and (worded or cls in SC_CLASSES or str(ds.get("SeriesNumber", "")) in ("999", "997")):
        return True
    return worded and (cls in SC_CLASSES or str(ds.get("Modality", "")) in ("SC", "OT", "CT", "XA", "RF"))


def screen_modality(ds: Dataset) -> str:
    mod = str(ds.get("Modality", "") or "").upper()
    if mod == "CT" or str(ds.get("SOPClassUID", "")).startswith("1.2.840.10008.5.1.4.1.1.2"):
        return "CT"
    if mod in ("XA", "RF"):
        return "XA"
    text = " ".join(str(ds.get(k, "") or "") for k in ("ManufacturerModelName", "StudyDescription",
                                                         "SeriesDescription")).lower()
    return "CT" if any(w in text for w in ("ct", "somatom", "revolution", "lightspeed", "aquilion", "brilliance",
                                           "dlp", "ctdi")) else "XA"


def layout_key(ds: Dataset) -> str:
    sw = ds.get("SoftwareVersions")
    if sw is not None and not isinstance(sw, str):
        sw = list(sw)[0] if len(list(sw)) else ""
    parts = [str(ds.get("Manufacturer", "") or "").strip(), str(ds.get("ManufacturerModelName", "") or "").strip(),
             str(sw or "").strip(), f"{ds.get('Columns', 0)}x{ds.get('Rows', 0)}"]
    return "|".join(parts)[:255]


def layout_label(key: str) -> str:
    man, model, sw, size = (key.split("|") + ["", "", "", ""])[:4]
    return " ".join(p for p in (man, model, f"sw {sw}" if sw else "", size) if p)


# ----------------------------------------------------------------------------- image handling (no PIL needed)

def to_gray8(ds: Dataset) -> np.ndarray:
    arr = ds.pixel_array
    if arr.ndim == 4:  # multi-frame colour
        arr = arr[0]
    if arr.ndim == 3 and arr.shape[-1] in (3, 4) and str(ds.get("PhotometricInterpretation", "")).startswith(("RGB", "YBR")):
        if str(ds.get("PhotometricInterpretation", "")).startswith("YBR"):
            try:
                from pydicom.pixels import convert_color_space

                arr = convert_color_space(arr, ds.PhotometricInterpretation, "RGB")
            except Exception:  # noqa: BLE001
                pass
        arr = arr[..., :3].astype(np.float32) @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    elif arr.ndim == 3:  # multi-frame grey
        arr = arr[0]
    arr = arr.astype(np.float32)
    lo, hi = float(np.percentile(arr, 0.5)), float(np.percentile(arr, 99.5))
    if hi <= lo:
        hi = lo + 1
    out = np.clip((arr - lo) / (hi - lo) * 255, 0, 255).astype(np.uint8)
    if str(ds.get("PhotometricInterpretation", "")) == "MONOCHROME1":
        out = 255 - out
    return out


def png_bytes(img: np.ndarray) -> bytes:
    """Encode an 8-bit grey image as PNG (zlib only)."""
    h, w = img.shape
    raw = b"".join(b"\x00" + img[y].tobytes() for y in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def read_png(data: bytes) -> np.ndarray:
    """Decode the grey PNGs written by png_bytes."""
    pos, w, h, idat = 8, 0, 0, b""
    while pos < len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        t = data[pos + 4:pos + 8]
        d = data[pos + 8:pos + 8 + n]
        if t == b"IHDR":
            w, h = struct.unpack(">II", d[:8])
        elif t == b"IDAT":
            idat += d
        pos += 12 + n
    raw = np.frombuffer(zlib.decompress(idat), dtype=np.uint8).reshape(h, w + 1)
    if raw[:, 0].any():
        raise ValueError("unsupported PNG filter")
    return raw[:, 1:].copy()


def screens_dir() -> Path:
    d = Path(get_settings().data_dir) / "screens"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def load_image(screen: DoseScreen) -> np.ndarray | None:
    if not screen.image_path or not Path(screen.image_path).exists():
        return None
    return read_png(Path(screen.image_path).read_bytes())


def delete_image(screen: DoseScreen) -> None:
    if screen.image_path:
        try:
            Path(screen.image_path).unlink(missing_ok=True)
        except OSError:
            log.warning("Could not delete dose screen image %s", screen.image_path)
    screen.image_path = None


# ----------------------------------------------------------------------------- OCR

def tesseract_path() -> str | None:
    cmd = get_settings().tesseract_cmd or "tesseract"
    return cmd if os.path.isabs(cmd) and os.access(cmd, os.X_OK) else shutil.which(cmd)


def crop(img: np.ndarray, r: dict) -> np.ndarray:
    h, w = img.shape
    x0, y0 = max(0, int(r["x"] * w)), max(0, int(r["y"] * h))
    x1, y1 = min(w, int(round((r["x"] + r["w"]) * w))), min(h, int(round((r["y"] + r["h"]) * h)))
    return img[y0:max(y1, y0 + 1), x0:max(x1, x0 + 1)]


def _otsu(a: np.ndarray) -> int:
    hist = np.bincount(a.ravel(), minlength=256).astype(np.float64)
    tot = a.size
    sum_all = np.dot(np.arange(256), hist)
    wb = sb = 0.0
    best, thr = -1.0, 127
    for t in range(256):
        wb += hist[t]
        if wb == 0 or wb == tot:
            continue
        sb += t * hist[t]
        mb, mf = sb / wb, (sum_all - sb) / (tot - wb)
        between = wb * (tot - wb) * (mb - mf) ** 2
        if between > best:
            best, thr = between, t
    return thr


def _upscale(a: np.ndarray, k: int) -> np.ndarray:
    """Bilinear upscale by an integer factor (smooth edges read better than blocky ones)."""
    h, w = a.shape
    ys, xs = np.linspace(0, h - 1, h * k), np.linspace(0, w - 1, w * k)
    y0, x0 = np.floor(ys).astype(int), np.floor(xs).astype(int)
    y1, x1 = np.minimum(y0 + 1, h - 1), np.minimum(x0 + 1, w - 1)
    fy, fx = (ys - y0)[:, None], (xs - x0)[None, :]
    a = a.astype(np.float32)
    top = a[y0][:, x0] * (1 - fx) + a[y0][:, x1] * fx
    bot = a[y1][:, x0] * (1 - fx) + a[y1][:, x1] * fx
    return (top * (1 - fy) + bot * fy).astype(np.uint8)


def prepare(c: np.ndarray, invert: bool | None = None) -> np.ndarray:
    """Dark text on a light background, 2x upscaled, contrast-stretched, with a white margin. Tesseract does its
    own binarisation; tests on synthetic screens read best this way (confidence > 90)."""
    if c.size == 0:
        return np.full((20, 20), 255, np.uint8)
    thr = _otsu(c)
    if invert is None:
        invert = (c > thr).mean() < 0.5  # text is the minority: if bright pixels are the minority, text is light
    if invert:
        c = 255 - c
    lo, hi = int(c.min()), int(c.max())
    if hi > lo:
        c = ((c.astype(np.float32) - lo) * (255.0 / (hi - lo))).astype(np.uint8)
    return np.pad(_upscale(c, 2), 20, constant_values=255)


def run_tesseract(img: np.ndarray, column: bool, letters: bool = False) -> tuple[str, list[tuple[str, float, int]]]:
    """Text and [(word, confidence, line number)] for one prepared crop."""
    exe = tesseract_path()
    if not exe:
        raise RuntimeError("Tesseract OCR is not installed (apt install tesseract-ocr, or set DOSETRACK_TESSERACT_CMD)")
    h, w = img.shape
    with tempfile.TemporaryDirectory(prefix="dt-ocr-") as td:
        p = Path(td) / "c.pgm"
        p.write_bytes(f"P5 {w} {h} 255\n".encode() + img.tobytes())
        out = subprocess.run([exe, str(p), "stdout", "--psm", "6" if column else "7", "-l", "eng",
                              "-c", "tessedit_char_whitelist=0123456789.,:-+" + (LETTERS if letters else ""), "tsv"],
                             capture_output=True, text=True, timeout=30,
                             env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    words = []
    for line in out.stdout.splitlines()[1:]:
        cols = line.split("\t")
        if len(cols) >= 12 and cols[11].strip():
            try:
                conf = float(cols[10])
            except ValueError:
                conf = -1
            words.append((cols[11].strip(), conf, int(cols[2]) * 1000 + int(cols[3]) * 100 + int(cols[4])))
    text = "\n".join(" ".join(w for w, _, ln in words if ln == key) for key in dict.fromkeys(ln for _, _, ln in words))
    return text, words


NUM_RE = re.compile(r"-?\d+(?:[.,]\d+)?")


def parse_number(tok: str) -> float | None:
    tok = tok.strip().strip(".,:")
    if not tok:
        return None
    if tok.count(",") == 1 and "." not in tok and len(tok.split(",")[1]) != 3:
        tok = tok.replace(",", ".")  # decimal comma
    tok = tok.replace(",", "")
    m = NUM_RE.fullmatch(tok)
    return float(m.group(0)) if m else None


def parse_time(tok: str) -> float | None:
    parts = tok.strip().split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return None


def parse_angle(entry: str, primary: bool) -> float | None:
    """'RAO 30', 'LAO15', 'CRA 20', 'CAU 10', '-30', '+12.5' -> DICOM sign (LAO and CRA positive)."""
    e = entry.replace(" ", "").upper()
    m = re.fullmatch(r"(RAO|LAO|CRA|CRAN|CAU|CAUD|R|L)?([+-]?\d+(?:[.,]\d+)?)(RAO|LAO|CRA|CAU)?", e)
    if not m:
        return None
    v = float(m.group(2).replace(",", "."))
    tag = m.group(1) or m.group(3) or ""
    if tag:
        if primary and tag not in ("RAO", "LAO", "R", "L"):
            return None  # a CRA/CAU value in the RAO/LAO column: wrong box
        if not primary and tag not in ("CRA", "CRAN", "CAU", "CAUD"):
            return None
        v = abs(v) * (-1 if tag in ("RAO", "R", "CAU", "CAUD") else 1)
    return v


def parse_plane(entry: str) -> float | None:
    e = entry.strip().upper()
    if e in ("A", "F", "FR", "FRONTAL", "1"):
        return 1.0
    if e in ("B", "L", "LAT", "LATERAL", "2"):
        return 2.0
    return None


def interpret(field: str, unit: str, text: str, words: list[tuple[str, float, int]]) -> dict:
    """Turn OCR text into stored values, with problems that send the screen to review. A value box holds one
    entry; a column box holds one entry per line (row)."""
    spec = FIELDS[field]
    factor = spec["units"].get(unit, 1.0)
    kind = spec.get("parse", "time" if spec["store"] == "s" else "num")
    problems, values = [], []
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    entries = lines if spec["kind"] == "column" else ([" ".join(lines)] if lines else [])
    for ent in entries:
        if kind == "angle_p" or kind == "angle_s":
            v = parse_angle(ent, kind == "angle_p")
        elif kind == "plane":
            v = parse_plane(ent)
        else:
            toks = ent.split()
            if len(toks) > 1:
                problems.append(f"{len(toks)} numbers where one was expected ('{ent}')")
                v = None
            elif kind == "time" and (":" in ent or unit in ("mm:ss", "h:mm:ss")):
                v = parse_time(ent)
            else:
                v = parse_number(ent.replace(":", ""))
                if v is not None:
                    v *= factor
        if v is None:
            if not problems or not problems[-1].endswith(f"'{ent}')"):
                problems.append(f"could not read '{ent}'")
        else:
            values.append(round(v, 6))
    conf = min((c for _, c, _ in words if c >= 0), default=0.0)
    if not values:
        problems.append("no number found")
    if values and conf < MIN_CONF:
        problems.append(f"low OCR confidence ({conf:.0f})")
    lo, hi = spec["rng"]
    for v in values:
        if not lo <= v <= hi:
            problems.append(f"{v:g} {spec['store']} outside the plausible range {lo:g}–{hi:g}")
    return {"values": values, "conf": round(conf, 1), "ok": not problems, "msg": "; ".join(problems)}


def read_regions(img: np.ndarray, regions: list[dict], invert: bool | None = None,
                 with_crops: bool = False) -> list[dict]:
    out = []
    for r in regions:
        f = r.get("field")
        if f not in FIELDS:
            continue
        spec = FIELDS[f]
        prep = prepare(crop(img, r), invert)
        try:
            text, words = run_tesseract(prep, spec["kind"] == "column", spec.get("parse") in ("angle_p", "angle_s",
                                                                                                  "plane"))
            res = interpret(f, r.get("unit") or spec["store"], text, words)
        except Exception as e:  # noqa: BLE001
            text, res = "", {"values": [], "conf": 0.0, "ok": False, "msg": str(e)}
        row = {"field": f, "label": spec["label"], "kind": spec["kind"], "unit": r.get("unit") or spec["store"],
               "store": spec["store"], "text": text, **res}
        if with_crops:
            row["crop"] = "data:image/png;base64," + base64.b64encode(png_bytes(prep)).decode()
        out.append(row)
    return out


def check_complete(modality: str, readings: list[dict]) -> list[str]:
    problems = [f"{r['label']}: {r['msg']}" for r in readings if not r["ok"]]
    have = {r["field"] for r in readings if r["values"]}
    for alts in REQUIRED.get(modality, []):
        if not have & set(alts):
            problems.append("missing " + " or ".join(FIELDS[a]["label"] for a in alts))
    cols = [r for r in readings if r["kind"] == "column" and r["values"]]
    if len({len(r["values"]) for r in cols}) > 1:
        problems.append("columns have different numbers of rows: " + ", ".join(f"{r['label']} {len(r['values'])}"
                                                                              for r in cols))
    tot = next((r["values"][0] for r in readings if r["field"] == "dlp_total" and r["values"]), None)
    rows = next((r["values"] for r in readings if r["field"] == "dlp" and r["values"]), None)
    if tot and rows and abs(sum(rows) - tot) > max(0.02 * tot, 1.5):
        problems.append(f"DLP rows add up to {sum(rows):g}, total says {tot:g} mGy·cm")
    return problems


# ----------------------------------------------------------------------------- dose record from readings

def build_report(screen: DoseScreen, readings: list[dict]):
    from .imagedose import _dt
    from .rdsr.parser import ParsedEvent, ParsedReport, parse_age, parse_da_tm, parse_date

    head = screen.header or {}
    val = {r["field"]: r["values"] for r in readings if r.get("values")}

    def one(f):
        v = val.get(f)
        return v[0] if v else None

    bd = parse_date(head.get("PatientBirthDate"))
    sdt = parse_da_tm(head.get("StudyDate"), head.get("StudyTime")) or _dt(head.get("ContentDateTime")) or \
        screen.received_at or datetime.now().replace(microsecond=0)
    age = parse_age(head.get("PatientAge"))
    if age is None and bd:
        age = round((sdt.date() - bd).days / 365.25, 2)
    key = head.get("DeviceUID") or "|".join(str(head.get(k) or "") for k in ("Manufacturer", "ManufacturerModelName",
                                                                            "DeviceSerialNumber", "StationName"))
    ct = screen.modality == "CT"
    rep = ParsedReport(
        sop_instance_uid="", sop_class_uid="", kind="ct" if ct else "projection", modality="CT" if ct else "XA",
        patient_id=head.get("PatientID") or "UNKNOWN", issuer=head.get("IssuerOfPatientID") or "",
        patient_name=head.get("PatientName"), birth_date=bd, sex=head.get("PatientSex"), age_years=age,
        weight_kg=_num(head.get("PatientWeight")), height_m=_num(head.get("PatientSize")),
        study_instance_uid=screen.study_uid, accession_number=head.get("AccessionNumber"), study_datetime=sdt,
        study_description=head.get("StudyDescription"), procedure_name=head.get("StudyDescription"),
        performing_physician=head.get("PerformingPhysicianName"), operator=head.get("OperatorsName"),
        referring_physician=head.get("ReferringPhysicianName"), device_key=key,
        manufacturer=head.get("Manufacturer"), model=head.get("ManufacturerModelName"),
        serial_number=head.get("DeviceSerialNumber"), station_name=head.get("StationName"),
        institution=head.get("InstitutionName"), department=head.get("InstitutionalDepartmentName"),
        warnings=["Dose read from a dose screen image with a template (OCR); unconfirmed until a physicist checks it"],
    )
    if ct:
        ctdi, dlp, kvp = val.get("ctdivol") or [], val.get("dlp") or [], val.get("kvp") or []
        n = max(len(ctdi), len(dlp))
        for i in range(n):
            c = ctdi[i] if i < len(ctdi) else None
            d = dlp[i] if i < len(dlp) else None
            if not c and not d:
                continue  # rows with 0 / blank (topograms usually show no CTDIvol)
            rep.events.append(ParsedEvent(event_uid=f"ocr:{screen.id}:{i + 1}", datetime_started=sdt,
                                          event_type="Spiral Acquisition", ct_acquisition_type=None,
                                          protocol=f"Row {i + 1} (dose screen)", ctdivol_mgy=c, dlp_mgycm=d,
                                          kvp=kvp[i] if i < len(kvp) else None))
        rep.dlp_total_mgycm = one("dlp_total") or (round(sum(e.dlp_mgycm or 0 for e in rep.events), 2) or None)
        rep.reported_event_count = len(rep.events)
    else:
        _xa_totals(rep, one)
        _xa_runs(rep, val, sdt, screen)
    rep.extras["OCR:screen_id"] = float(screen.id)
    rep.extra_meta["OCR:screen_id"] = {"meaning": "Dose screen number", "unit": None, "vt": "NUM", "level": "study"}
    return rep


def _xa_totals(rep, one) -> None:
    def add(*xs):
        xs = [x for x in xs if x is not None]
        return round(sum(xs), 6) if xs else None

    ka, kb = one("kar_a"), one("kar_b")
    biplane = any(one(f) is not None for f in ("kap_b", "kar_b"))
    rep.dap_total_gycm2 = one("kap_total") or add(one("kap_a"), one("kap_b")) or add(one("fluoro_kap"), one("acq_kap"))
    rep.rp_dose_total_gy = one("kar_total") or add(ka, kb) or add(one("fluoro_kar"), one("acq_kar"))
    rep.rp_dose_max_plane_gy = max([x for x in (ka, kb) if x is not None], default=None) or rep.rp_dose_total_gy
    rep.fluoro_dap_gycm2, rep.acq_dap_gycm2 = one("fluoro_kap"), one("acq_kap")
    rep.fluoro_rp_dose_gy, rep.acq_rp_dose_gy = one("fluoro_kar"), one("acq_kar")
    rep.fluoro_time_s = one("fluoro_time")
    fr = one("frames")
    rep.frames_total = int(fr) if fr is not None else None
    rep.plane_count = 2 if biplane else 1
    rep.reference_point_definition = "Dose screen (as displayed)"


def _xa_runs(rep, val: dict, sdt, screen) -> None:
    """Run table on the screen -> one irradiation event per row, so the skin dose map can use the angles.

    Air kerma per run is used when the screen shows it; otherwise the total (per plane when given) is shared out
    by each run's DAP, or equally when no per-run dose is shown. Field size, distances and table position are not
    on a dose screen, so the map uses its standard geometry and says so."""
    cols = {f: val.get(f) or [] for f in ("run_kar", "run_kap", "run_primary", "run_secondary", "run_kv", "run_plane")}
    n = max((len(v) for v in cols.values()), default=0)
    if not n:
        return

    def at(f, i):
        v = cols[f]
        return v[i] if i < len(v) else None

    planes = [("B" if at("run_plane", i) == 2 else "A") for i in range(n)]
    kar = [at("run_kar", i) for i in range(n)]
    method = "shown per run"
    if not any(k is not None for k in kar):
        tot = {"A": None, "B": None}
        a_b = [x for x in (val.get("kar_a") or [None])[:1] + (val.get("kar_b") or [None])[:1]]
        if a_b[0] is not None or a_b[1] is not None:
            tot = {"A": a_b[0], "B": a_b[1]}
        elif rep.rp_dose_total_gy:
            tot = {"A": rep.rp_dose_total_gy, "B": None} if "B" not in planes else {"A": None, "B": None, "all": rep.rp_dose_total_gy}
        kap = [at("run_kap", i) for i in range(n)]
        groups = {"A": [i for i in range(n) if planes[i] == "A"], "B": [i for i in range(n) if planes[i] == "B"]}
        if tot.get("all"):
            groups, tot = {"all": list(range(n))}, {"all": tot["all"]}
        for g, idx in groups.items():
            t = tot.get(g)
            if not t or not idx:
                continue
            w = [kap[i] for i in idx]
            if all(x is not None for x in w) and sum(w) > 0:
                for i, x in zip(idx, w):
                    kar[i] = t * x / sum(w)
                method = "total shared out by each run's DAP"
            else:
                for i in idx:
                    kar[i] = t / len(idx)
                method = "total shared out equally (no per-run dose on the screen)"
    from .rdsr.parser import ParsedEvent

    for i in range(n):
        rep.events.append(ParsedEvent(
            event_uid=f"ocr:{screen.id}:{i + 1}", datetime_started=sdt, event_type="Fluoroscopy",
            acquisition_plane="Plane B" if planes[i] == "B" else ("Plane A" if rep.plane_count == 2 else "Single Plane"),
            kvp=at("run_kv", i), dap_gycm2=at("run_kap", i),
            rp_dose_gy=round(kar[i], 6) if kar[i] is not None else None,
            primary_angle_deg=at("run_primary", i), secondary_angle_deg=at("run_secondary", i)))
    rep.reported_event_count = n
    if rep.rp_dose_total_gy is None and any(k is not None for k in kar):
        rep.rp_dose_total_gy = round(sum(k for k in kar if k is not None), 6)
    if rep.dap_total_gycm2 is None and cols["run_kap"]:
        rep.dap_total_gycm2 = round(sum(cols["run_kap"]), 6)
    rep.warnings.append(f"Run table read from the dose screen ({n} runs; air kerma per run: {method}). Skin dose map "
                        "is approximate: angles only, standard field size, distances and table position.")
    rep.extras["OCR:run_kar_method"] = method
    rep.extra_meta["OCR:run_kar_method"] = {"meaning": "Air kerma per run (dose screen)", "unit": None,
                                            "vt": "TEXT", "level": "study"}


def _num(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def store_values(db: Session, screen: DoseScreen, readings: list[dict], confirmed_by: str | None = None):
    from .ingest import ingest_report

    rep = build_report(screen, readings)
    res = ingest_report(rep, f"screen:{screen.id}", db, "ocr", sop=f"ocr:{screen.sop_instance_uid}"[:64], replace=True)
    if res.study_id:
        screen.study_id = res.study_id
        st = db.get(Study, res.study_id)
        if st is not None:
            screen.device_id = st.device_id
            if confirmed_by:
                st.dose_confirmed_by, st.dose_confirmed_at = confirmed_by, datetime.now().replace(microsecond=0)
    return res


# ----------------------------------------------------------------------------- receiving and reading

def add_screen(db: Session, ds: Dataset, source: str = "") -> tuple[str, str]:
    """Keep a dose screen until it is read and confirmed; read it now if its layout has a template."""
    from .imagedose import study_header

    sop = str(ds.get("SOPInstanceUID", "")).strip()
    study_uid = str(ds.get("StudyInstanceUID", "")).strip()
    if not sop or not study_uid:
        return "ignored", "no UIDs"
    if db.scalar(select(DoseScreen.id).where(DoseScreen.sop_instance_uid == sop)):
        return "ignored", "dose screen already received"
    have = db.scalars(select(Study).where(Study.study_instance_uid == study_uid)).all()
    if any(st.dose_source in (None, "rdsr") and (st.events or st.dap_total_gycm2) for st in have):
        return "ignored", "dose report already received; screen not needed"
    try:
        img = to_gray8(ds)
    except Exception as e:  # noqa: BLE001
        return "error", f"could not decode the screen pixels: {e}"
    key = layout_key(ds)
    head = study_header(ds)
    for kw in ("ContentDate", "ContentTime", "SeriesDescription", "Modality"):
        if ds.get(kw) not in (None, ""):
            head[kw] = str(ds.get(kw))
    if head.get("ContentDate"):
        head["ContentDateTime"] = head["ContentDate"] + head.get("ContentTime", "")
    scr = DoseScreen(sop_instance_uid=sop[:64], study_uid=study_uid[:64], modality=screen_modality(ds),
                     layout_key=key, width=int(img.shape[1]), height=int(img.shape[0]), header=head,
                     status="needs_template")
    db.add(scr)
    db.flush()
    path = screens_dir() / f"{scr.id}.png"
    path.write_bytes(png_bytes(img))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    scr.image_path = str(path)
    tpl = db.scalar(select(ScreenTemplate).where(ScreenTemplate.layout_key == key))
    if tpl is None:
        return "stored", f"dose screen kept; layout '{layout_label(key)}' needs a template"
    return read_screen(db, scr, tpl)


def read_screen(db: Session, scr: DoseScreen, tpl: ScreenTemplate) -> tuple[str, str]:
    img = load_image(scr)
    if img is None:
        return "error", "image no longer kept"
    scr.template_id = tpl.id
    readings = read_regions(img, tpl.regions or [], tpl.invert)
    problems = check_complete(scr.modality, readings)
    scr.readings, scr.problems = readings, problems or None
    tpl.reads = (tpl.reads or 0) + 1
    if problems:
        scr.status = "needs_review"
        tpl.failed = (tpl.failed or 0) + 1
        return "stored", "dose screen needs review: " + "; ".join(problems[:3])
    res = store_values(db, scr, readings)
    scr.status = "read"
    return "stored", f"dose screen read ({res.detail}); unconfirmed"


def reread_layout(db: Session, tpl: ScreenTemplate) -> int:
    """Read every waiting screen of this layout (after a template is saved or changed)."""
    n = 0
    for scr in db.scalars(select(DoseScreen).where(DoseScreen.layout_key == tpl.layout_key,
                                                   DoseScreen.status.in_(("needs_template", "needs_review")))):
        if scr.image_path:
            read_screen(db, scr, tpl)
            n += 1
    return n


def confirm(db: Session, scr: DoseScreen, edited: dict[str, list[float]], user: str) -> dict:
    """Physicist checked the values against the image: store them, mark confirmed, delete the image."""
    readings = [dict(r) for r in (scr.readings or [])]
    corrected = False
    for r in readings:
        if r["field"] in edited:
            new = [round(v, 6) for v in edited[r["field"]]]
            if new != r.get("values"):
                corrected = True
                r["read_values"], r["values"] = r.get("values"), new
            r["ok"], r["msg"] = True, ""
    for f, vals in edited.items():
        if f in FIELDS and not any(r["field"] == f for r in readings) and vals:
            readings.append({"field": f, "label": FIELDS[f]["label"], "kind": FIELDS[f]["kind"],
                             "unit": FIELDS[f]["store"], "store": FIELDS[f]["store"], "text": "", "values": vals,
                             "conf": None, "ok": True, "msg": "entered by physicist"})
            corrected = True
    problems = [p for p in check_complete(scr.modality, readings) if p.startswith("missing")]
    if problems:
        return {"ok": False, "msg": "; ".join(problems)}
    res = store_values(db, scr, readings, confirmed_by=user)
    scr.readings, scr.problems = readings, None
    scr.status, scr.reviewed_by, scr.reviewed_at = "confirmed", user, datetime.now().replace(microsecond=0)
    tpl = db.get(ScreenTemplate, scr.template_id) if scr.template_id else None
    if tpl is not None and corrected:
        tpl.corrected = (tpl.corrected or 0) + 1
    delete_image(scr)
    return {"ok": True, "msg": f"Confirmed; {res.detail}. Image deleted.", "study_id": res.study_id}


def reject(db: Session, scr: DoseScreen, user: str, why: str = "") -> None:
    scr.status, scr.reviewed_by, scr.reviewed_at = "rejected", user, datetime.now().replace(microsecond=0)
    scr.problems = [f"rejected: {why}" if why else "rejected (not a dose screen)"]
    delete_image(scr)


def purge_old(db: Session) -> int:
    """Delete unconfirmed screen images older than screen_keep_days (values already stored stay)."""
    cut = datetime.now() - timedelta(days=get_settings().screen_keep_days)
    n = 0
    for scr in db.scalars(select(DoseScreen).where(DoseScreen.image_path.is_not(None), DoseScreen.received_at < cut)):
        delete_image(scr)
        scr.problems = (scr.problems or []) + [f"image deleted after {get_settings().screen_keep_days} days unreviewed"]
        if scr.status in ("needs_template", "needs_review"):
            scr.status = "expired"
        n += 1
    return n


def counts(db: Session) -> dict:
    from sqlalchemy import func

    rows = db.execute(select(DoseScreen.status, func.count()).group_by(DoseScreen.status)).all()
    return {s: n for s, n in rows}
