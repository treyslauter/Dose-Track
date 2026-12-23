"""Parse DICOM X-Ray Radiation Dose SR objects into plain Python dataclasses.

The parser walks the SR content tree generically and then pulls values out by concept code,
so it tolerates vendor ordering differences, private extra items and unusual units.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import pydicom
from pydicom.dataset import Dataset

from .. import units
from . import codes as C

log = logging.getLogger(__name__)


def _known_codes() -> set[str]:
    out: set[str] = set()
    for k, v in vars(C).items():
        if not k.isupper():
            continue
        if isinstance(v, str):
            out.add(v)
        elif isinstance(v, (set, frozenset)):
            out.update(x for x in v if isinstance(x, str))
        elif isinstance(v, dict) and k != "RDSR_SOP_CLASSES":
            out.update(x for x in v if isinstance(x, str))
    return out


# Codes the parser reads into named columns. Everything else is kept as an "extra" field (v0.15).
KNOWN_CODES = _known_codes()
# Concept names that never become extras: identifiers and people (they stay in the stored report tree only)
_NO_EXTRA_VT = {"PNAME", "UIDREF", "DATETIME", "DATE", "TIME", "CONTAINER", "IMAGE", "COMPOSITE", "SCOORD", "SCOORD3D"}


class RDSRParseError(Exception):
    pass


class NotADoseReport(RDSRParseError):
    pass


# ----------------------------------------------------------------------------- SR tree


@dataclass
class Node:
    scheme: str
    code: str
    meaning: str
    vt: str
    value: object = None
    unit: str | None = None
    children: list["Node"] = field(default_factory=list)
    alias_of: str | None = None  # "SCHEME:CODE" when a physicist alias renamed this item (v0.15)

    def to_json(self) -> dict:
        d: dict = {"s": self.scheme, "c": self.code, "m": self.meaning, "t": self.vt}
        v = self.value
        if isinstance(v, tuple):
            v = list(v)
        if v is not None:
            d["v"] = v if isinstance(v, (int, float, str, list)) else str(v)
        if self.unit:
            d["u"] = self.unit
        if self.alias_of:
            d["a"] = self.alias_of
        if self.children:
            d["ch"] = [c.to_json() for c in self.children]
        return d

    def is_(self, code: str) -> bool:
        return self.code == code and self.scheme in ("DCM", "")

    def find(self, code: str) -> "Node | None":
        for c in self.children:
            if c.is_(code):
                return c
        return None

    def find_all(self, code: str) -> list["Node"]:
        return [c for c in self.children if c.is_(code)]

    def num(self, code: str, conv=None) -> float | None:
        """First numeric value with this concept. A physicist's alias wins over a missing or zero standard value
        (some scanners fill the standard item with 0 and put the real value in a vendor item)."""
        best = None
        for n in self.find_all(code):
            try:
                v = float(n.value) if n.value is not None else None
            except (TypeError, ValueError):
                v = None
            if v is None:
                continue
            if best is None:
                best = (v, n)
                if v != 0 or n.alias_of:
                    if not (v == 0 and any(m.alias_of for m in self.find_all(code))):
                        break
            elif n.alias_of and best[0] == 0 and v != 0:
                best = (v, n)
                break
        if best is None:
            return None
        v, n = best
        return conv(v, n.unit) if conv else v

    def text(self, code: str) -> str | None:
        n = self.find(code)
        if n is None or n.value in (None, ""):
            return None
        if n.vt == "CODE":
            return n.value[1] if isinstance(n.value, tuple) else str(n.value)
        return str(n.value).strip() or None

    def deep_num(self, code: str, conv=None, depth: int = 4) -> float | None:
        """First numeric value with this concept anywhere below this node (breadth first)."""
        level = [self]
        for _ in range(depth):
            nxt = []
            for n in level:
                v = n.num(code, conv)
                if v is not None:
                    return v
                nxt.extend(n.children)
            level = nxt
        return None

    def code_value(self, code: str) -> str | None:
        n = self.find(code)
        if n is None or n.vt != "CODE" or not isinstance(n.value, tuple):
            return None
        return n.value[0]


def _code_of(seq) -> tuple[str, str, str]:
    if not seq:
        return ("", "", "")
    c = seq[0]
    value = str(c.get("CodeValue", "") or c.get("LongCodeValue", "") or c.get("URNCodeValue", ""))
    return (str(c.get("CodingSchemeDesignator", "")), value, str(c.get("CodeMeaning", "")))


def _build(item: Dataset, aliases: dict | None = None) -> Node:
    scheme, code, meaning = _code_of(item.get("ConceptNameCodeSequence"))
    vt = str(item.get("ValueType", ""))
    node = Node(scheme=scheme, code=code, meaning=meaning, vt=vt)
    if aliases:
        target = aliases.get((scheme, code)) or aliases.get(("", code))
        if target and target != code:
            node.alias_of = f"{scheme}:{code}"
            node.code, node.scheme = target, "DCM"
    if vt == "NUM":
        mvs = item.get("MeasuredValueSequence")
        if mvs:
            mv = mvs[0]
            node.value = mv.get("NumericValue")
            if node.value is not None and not isinstance(node.value, (int, float)):
                try:
                    node.value = float(node.value)
                except (TypeError, ValueError):
                    node.value = None
            node.unit = _code_of(mv.get("MeasurementUnitsCodeSequence"))[1] or None
    elif vt == "CODE":
        _, v, m = _code_of(item.get("ConceptCodeSequence"))
        node.value = (v, m)
    elif vt == "TEXT":
        node.value = item.get("TextValue")
    elif vt == "UIDREF":
        node.value = item.get("UID")
    elif vt == "DATETIME":
        node.value = item.get("DateTime")
    elif vt == "DATE":
        node.value = item.get("Date")
    elif vt == "PNAME":
        node.value = str(item.get("PersonName", "")) or None
    for child in item.get("ContentSequence", []) or []:
        node.children.append(_build(child, aliases))
    return node


def extra_key(scheme: str, code: str) -> str:
    return f"{scheme or '?'}:{code}"


def collect_extras(node: Node, meta: dict, level: str, skip: set[str] = frozenset()) -> dict:
    """Every value below `node` that the parser does not read into a named column: {key: value}.

    `meta` collects {key: {"meaning", "unit", "vt", "level"}} for the code catalogue. Subtrees whose concept is in
    `skip` (irradiation events, when collecting study-level extras) are not visited.
    """
    out: dict = {}
    stack = list(reversed(node.children))
    while stack:
        n = stack.pop()
        if n.code in skip and n.scheme in ("DCM", ""):
            continue
        if n.children:
            stack.extend(reversed(n.children))
        if n.vt in _NO_EXTRA_VT or not n.code:
            continue
        if n.code in KNOWN_CODES and n.scheme in ("DCM", ""):
            continue
        key = extra_key(n.scheme, n.code)
        if key in out:
            continue
        if n.vt == "NUM":
            if not isinstance(n.value, (int, float)):
                continue
            val = float(n.value)
        elif n.vt == "CODE":
            val = (n.value[1] if isinstance(n.value, tuple) else str(n.value or ""))[:64] or None
        elif n.vt == "TEXT":
            val = str(n.value or "").strip()[:64] or None
        else:
            continue
        if val is None:
            continue
        out[key] = val
        m = meta.setdefault(key, {"meaning": n.meaning[:128], "unit": n.unit, "vt": n.vt, "level": level})
        if n.unit and not m.get("unit"):
            m["unit"] = n.unit
    return out


_NUM_VR = {"DS", "IS", "FL", "FD", "US", "SS", "UL", "SL", "UV", "SV"}
_TXT_VR = {"LO", "SH", "CS"}


def private_header(ds: Dataset, meta: dict) -> dict:
    """Short private header values (numbers, short codes). Person names, dates and long text are skipped."""
    out: dict = {}
    creators: dict = {}
    for el in ds:
        if not el.tag.is_private:
            continue
        g, e = el.tag.group, el.tag.element
        if 0x0010 <= e <= 0x00FF:  # private creator element
            creators[(g, e)] = str(el.value).strip()
            continue
        if el.VR not in _NUM_VR | _TXT_VR:
            continue
        creator = creators.get((g, e >> 8), "")
        key = f"PRIV:{g:04X}:{creator}:{e & 0xFF:02X}"
        v = el.value
        try:
            if el.VR in _NUM_VR:
                if isinstance(v, (list, tuple)) or hasattr(v, "__len__") and not isinstance(v, str):
                    v = list(v)
                    if len(v) != 1:
                        continue
                    v = v[0]
                v = float(v)
            else:
                v = str(v).strip()
                if not v or len(v) > 64:
                    continue
        except (TypeError, ValueError):
            continue
        out[key] = v
        meta.setdefault(key, {"meaning": f"Private ({g:04X},xx{e & 0xFF:02X}) {creator}".strip(), "unit": None,
                              "vt": "NUM" if isinstance(v, float) else "TEXT", "level": "study"})
    return out


# ----------------------------------------------------------------------------- helpers


def parse_dt(value) -> datetime | None:
    if not value:
        return None
    s = str(value).strip()
    s = re.split(r"[+-]", s, maxsplit=1)[0] if len(s) > 8 else s
    s = s.split(".")[0] if "." in s else s
    for fmt, n in (("%Y%m%d%H%M%S", 14), ("%Y%m%d%H%M", 12), ("%Y%m%d%H", 10), ("%Y%m%d", 8)):
        if len(s) >= n:
            try:
                return datetime.strptime(s[:n], fmt)
            except ValueError:
                continue
    return None


def parse_da_tm(da, tm) -> datetime | None:
    if not da:
        return None
    t = str(tm or "000000").split(".")[0].replace(":", "")
    t = (t + "000000")[:6]
    return parse_dt(str(da).replace("-", "") + t)


def parse_date(da) -> date | None:
    dt = parse_dt(str(da).replace("-", "")) if da else None
    return dt.date() if dt else None


def _z(params, scan_code: str, recon_code: str) -> float | None:
    """Irradiated (scanning length) z position, else the reconstructable volume's, in mm."""
    if params is None:
        return None
    v = params.deep_num(scan_code, units.to_mm)
    return v if v is not None else params.deep_num(recon_code, units.to_mm)


def parse_age(age: str | None) -> float | None:
    if not age:
        return None
    m = re.fullmatch(r"\s*(\d{1,3})\s*([DWMY]?)\s*", str(age).upper())
    if not m:
        return None
    n = int(m.group(1))
    return {"D": n / 365.25, "W": n / 52.18, "M": n / 12.0, "Y": float(n), "": float(n)}[m.group(2)]


def _s(ds: Dataset, kw: str) -> str | None:
    v = ds.get(kw)
    if v is None:
        return None
    v = str(v).strip()
    return v or None


def _f(ds: Dataset, kw: str) -> float | None:
    v = ds.get(kw)
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------------- results


@dataclass
class ParsedEvent:
    event_uid: str
    datetime_started: datetime | None = None
    event_type: str | None = None
    is_fluoro: bool = False
    protocol: str | None = None
    target_region: str | None = None
    acquisition_plane: str | None = None
    kvp: float | None = None
    tube_current_ma: float | None = None
    exposure_time_s: float | None = None
    # projection
    dap_gycm2: float | None = None
    rp_dose_gy: float | None = None
    primary_angle_deg: float | None = None
    secondary_angle_deg: float | None = None
    pulse_rate: float | None = None
    number_of_pulses: float | None = None
    irradiation_duration_s: float | None = None
    source_detector_mm: float | None = None
    source_isocenter_mm: float | None = None
    source_rp_mm: float | None = None
    table_longitudinal_mm: float | None = None
    table_lateral_mm: float | None = None
    table_height_mm: float | None = None
    field_area_cm2: float | None = None
    field_height_mm: float | None = None
    field_width_mm: float | None = None
    # CT
    ct_acquisition_type: str | None = None
    ctdivol_mgy: float | None = None
    dlp_mgycm: float | None = None
    phantom: str | None = None
    ssde_mgy: float | None = None
    scanning_length_mm: float | None = None
    pitch: float | None = None
    total_collimation_mm: float | None = None
    z_top_mm: float | None = None
    z_bottom_mm: float | None = None
    wed_cm: float | None = None
    wed_kind: str | None = None  # wed | effective
    extras: dict = field(default_factory=dict)


@dataclass
class ParsedReport:
    sop_instance_uid: str
    sop_class_uid: str
    kind: str  # "projection" | "ct"
    modality: str  # CT | XA | DX
    # patient
    patient_id: str
    issuer: str
    patient_name: str | None
    birth_date: date | None
    sex: str | None
    age_years: float | None
    weight_kg: float | None
    height_m: float | None
    # study
    study_instance_uid: str
    accession_number: str | None
    study_datetime: datetime
    study_description: str | None
    procedure_name: str | None
    performing_physician: str | None
    operator: str | None
    referring_physician: str | None
    # device
    device_key: str
    manufacturer: str | None
    model: str | None
    serial_number: str | None
    station_name: str | None
    institution: str | None
    department: str | None
    # accumulated
    reference_point_definition: str | None = None
    plane_count: int | None = None
    dap_total_gycm2: float | None = None
    rp_dose_total_gy: float | None = None
    rp_dose_max_plane_gy: float | None = None
    fluoro_dap_gycm2: float | None = None
    fluoro_rp_dose_gy: float | None = None
    acq_dap_gycm2: float | None = None
    acq_rp_dose_gy: float | None = None
    fluoro_time_s: float | None = None
    acq_time_s: float | None = None
    frames_total: int | None = None
    dlp_total_mgycm: float | None = None
    reported_event_count: int | None = None
    events: list[ParsedEvent] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # v0.15: everything else the report carried
    extras: dict = field(default_factory=dict)  # study-level values not read into named columns
    extra_meta: dict = field(default_factory=dict)  # key -> meaning, unit, vt, level
    tree: dict | None = None  # the whole SR content tree (private items included)
    unit_issues: list[str] = field(default_factory=list)
    aliases_used: list[str] = field(default_factory=list)


# ----------------------------------------------------------------------------- main parse


def parse_file(path: str | Path, aliases: dict | None = None) -> ParsedReport:
    try:
        ds = pydicom.dcmread(str(path), force=True)
    except Exception as e:  # pragma: no cover - pydicom error types vary
        raise RDSRParseError(f"Not a readable DICOM file: {e}") from e
    return parse_dataset(ds, aliases)


def _sum(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) if vals else None


def parse_dataset(ds: Dataset, aliases: dict | None = None) -> ParsedReport:
    """Parse one dose SR. `aliases` maps (scheme, code) of a vendor item to the standard code it stands for."""
    with units.collect() as unit_issues:
        rep = _parse(ds, aliases)
    rep.unit_issues = list(unit_issues)
    rep.warnings.extend(unit_issues)
    return rep


def _parse(ds: Dataset, aliases: dict | None) -> ParsedReport:
    sop_class = str(ds.get("SOPClassUID", ""))
    if "ContentSequence" not in ds:
        raise NotADoseReport("Object has no SR content (not a structured report)")
    root_code = _code_of(ds.get("ConceptNameCodeSequence"))[1]
    root = Node(scheme="DCM", code=root_code, meaning="", vt="CONTAINER")
    for item in ds.ContentSequence:
        root.children.append(_build(item, aliases))

    proc = root.code_value(C.PROCEDURE_REPORTED)
    if root_code != C.XRAY_RADIATION_DOSE_REPORT and proc is None:
        raise NotADoseReport(f"SR document title {root_code!r} is not an X-Ray Radiation Dose Report")
    if proc in C.MAMMO_PROCEDURE or str(ds.get("Modality", "")) == "MG":
        # checked first: mammography reports also carry the projection X-ray accumulated container
        raise NotADoseReport("Mammography dose reports are not tracked")
    if proc in C.CT_PROCEDURE or root.find(C.CT_ACCUMULATED) is not None:
        kind = "ct"
    elif proc in C.PROJECTION_XRAY or root.find(C.ACCUMULATED_XRAY_DOSE) is not None:
        kind = "projection"
    else:
        raise NotADoseReport(f"Unsupported procedure reported: {proc!r}")

    warnings: list[str] = []

    # --- patient / study from the header
    patient_id = _s(ds, "PatientID") or "UNKNOWN"
    if patient_id == "UNKNOWN":
        warnings.append("Missing Patient ID")
    study_uid = _s(ds, "StudyInstanceUID")
    scope = root.find(C.SCOPE_OF_ACCUMULATION)
    if not study_uid and scope is not None:
        n = scope.find(C.STUDY_INSTANCE_UID)
        study_uid = str(n.value) if n is not None and n.value else None
    if not study_uid:
        raise RDSRParseError("No Study Instance UID")

    birth_date = parse_date(_s(ds, "PatientBirthDate"))
    height = _f(ds, "PatientSize")

    # --- device
    obs_uid = root.text(C.DEVICE_OBSERVER_UID)
    manufacturer = _s(ds, "Manufacturer") or root.text(C.DEVICE_OBSERVER_MANUFACTURER)
    model = _s(ds, "ManufacturerModelName") or root.text(C.DEVICE_OBSERVER_MODEL)
    serial = _s(ds, "DeviceSerialNumber") or root.text(C.DEVICE_OBSERVER_SERIAL)
    station = _s(ds, "StationName") or root.text(C.DEVICE_OBSERVER_NAME)
    device_key = obs_uid or "|".join(x or "" for x in (manufacturer, model, serial, station))

    # --- events
    events: list[ParsedEvent] = []
    if kind == "projection":
        for i, ev in enumerate(root.find_all(C.IRRADIATION_EVENT_XRAY)):
            events.append(_projection_event(ev, i, sop=str(ds.get("SOPInstanceUID", ""))))
    else:
        for i, ev in enumerate(root.find_all(C.CT_ACQUISITION)):
            events.append(_ct_event(ev, i, sop=str(ds.get("SOPInstanceUID", ""))))

    # --- study datetime
    study_dt = (
        parse_da_tm(_s(ds, "StudyDate"), _s(ds, "StudyTime"))
        or parse_dt(root.text(C.START_OF_IRRADIATION))
        or min((e.datetime_started for e in events if e.datetime_started), default=None)
        or parse_da_tm(_s(ds, "ContentDate"), _s(ds, "ContentTime"))
    )
    if study_dt is None:
        warnings.append("No study date found; using time of receipt")
        study_dt = datetime.now().replace(microsecond=0)

    age = parse_age(_s(ds, "PatientAge"))
    if age is None and birth_date:
        age = round((study_dt.date() - birth_date).days / 365.25, 2)

    rep = ParsedReport(
        sop_instance_uid=str(ds.get("SOPInstanceUID", "")),
        sop_class_uid=sop_class,
        kind=kind,
        modality="CT" if kind == "ct" else "XA",
        patient_id=patient_id,
        issuer=_s(ds, "IssuerOfPatientID") or "",
        patient_name=_s(ds, "PatientName"),
        birth_date=birth_date,
        sex=_s(ds, "PatientSex"),
        age_years=age,
        weight_kg=_f(ds, "PatientWeight"),
        height_m=height,
        study_instance_uid=study_uid,
        accession_number=_s(ds, "AccessionNumber"),
        study_datetime=study_dt,
        study_description=_s(ds, "StudyDescription"),
        procedure_name=_procedure_name(ds),
        performing_physician=_s(ds, "PerformingPhysicianName") or _s(ds, "NameOfPhysiciansReadingStudy"),
        operator=_s(ds, "OperatorsName"),
        referring_physician=_s(ds, "ReferringPhysicianName"),
        device_key=device_key,
        manufacturer=manufacturer,
        model=model,
        serial_number=serial,
        station_name=station,
        institution=_s(ds, "InstitutionName") or root.text(C.DEVICE_OBSERVER_LOCATION),
        department=_s(ds, "InstitutionalDepartmentName"),
        events=events,
        warnings=warnings,
    )

    # v0.15: keep everything else
    meta: dict = {}
    ev_code = C.IRRADIATION_EVENT_XRAY if kind == "projection" else C.CT_ACQUISITION
    for pe, node in zip(events, root.find_all(ev_code)):
        pe.extras = collect_extras(node, meta, "event")
    rep.extras = collect_extras(root, meta, "study", skip={ev_code})
    rep.extras.update(private_header(ds, meta))
    rep.extra_meta = meta
    rep.tree = root.to_json()
    used: list[str] = []
    stack = [root]
    while stack:
        n = stack.pop()
        if n.alias_of and n.alias_of not in used:
            used.append(n.alias_of)
        stack.extend(n.children)
    rep.aliases_used = used

    if kind == "projection":
        _projection_totals(root, rep)
    else:
        acc = root.find(C.CT_ACCUMULATED)
        if acc is not None:
            rep.dlp_total_mgycm = acc.num(C.CT_DLP_TOTAL, units.to_mgycm)
            n = acc.num(C.CT_TOTAL_EVENTS)
            rep.reported_event_count = int(n) if n is not None else None
        if rep.dlp_total_mgycm is None:
            rep.dlp_total_mgycm = _sum(e.dlp_mgycm for e in events)
    return rep


def _procedure_name(ds: Dataset) -> str | None:
    seq = ds.get("ProcedureCodeSequence") or ds.get("PerformedProcedureCodeSequence")
    if seq:
        m = seq[0].get("CodeMeaning")
        if m:
            return str(m)
    return _s(ds, "PerformedProcedureStepDescription") or _s(ds, "RequestedProcedureDescription")


def _projection_event(ev: Node, idx: int, sop: str) -> ParsedEvent:
    type_code = ev.code_value(C.IRRADIATION_EVENT_TYPE)
    type_name = C.EVENT_TYPE_NAMES.get(type_code or "", ev.text(C.IRRADIATION_EVENT_TYPE))
    is_fluoro = type_code in C.FLUORO_EVENT_CODES or (type_name or "").lower().startswith("fluoro")
    uid = ev.text(C.IRRADIATION_EVENT_UID) or f"{sop}.{idx + 1}"
    return ParsedEvent(
        event_uid=uid,
        datetime_started=parse_dt(ev.text(C.DATETIME_STARTED)),
        event_type=type_name,
        is_fluoro=is_fluoro,
        protocol=ev.text(C.ACQUISITION_PROTOCOL),
        target_region=ev.text(C.TARGET_REGION),
        acquisition_plane=ev.text(C.ACQUISITION_PLANE),
        kvp=_param(ev, C.KVP),
        tube_current_ma=_param(ev, C.TUBE_CURRENT) or _param(ev, C.AVERAGE_TUBE_CURRENT),
        exposure_time_s=_param(ev, C.EXPOSURE_TIME, lambda v, u: units.to_seconds(v, u or "ms")),
        dap_gycm2=ev.num(C.EVENT_DAP, units.to_gycm2),
        rp_dose_gy=ev.num(C.EVENT_RP_DOSE, units.to_gy),
        primary_angle_deg=ev.num(C.PRIMARY_ANGLE),
        secondary_angle_deg=ev.num(C.SECONDARY_ANGLE),
        pulse_rate=_param(ev, C.PULSE_RATE),
        number_of_pulses=_param(ev, C.NUMBER_OF_PULSES),
        irradiation_duration_s=ev.num(C.IRRADIATION_DURATION, units.to_seconds),
        source_detector_mm=_param(ev, C.SOURCE_DETECTOR, units.to_mm),
        source_isocenter_mm=_param(ev, C.SOURCE_ISOCENTER, units.to_mm),
        source_rp_mm=_param(ev, C.SOURCE_RP, units.to_mm),
        table_longitudinal_mm=_param(ev, C.TABLE_LONGITUDINAL, units.to_mm),
        table_lateral_mm=_param(ev, C.TABLE_LATERAL, units.to_mm),
        table_height_mm=_param(ev, C.TABLE_HEIGHT, units.to_mm),
        field_area_cm2=_param(ev, C.FIELD_AREA, units.to_cm2),
        field_height_mm=_param(ev, C.FIELD_HEIGHT, units.to_mm),
        field_width_mm=_param(ev, C.FIELD_WIDTH, units.to_mm),
    )


def _param(ev: Node, code: str, conv=None) -> float | None:
    """Look for a parameter directly on the event or in a nested source/detector container."""
    v = ev.num(code, conv)
    if v is not None:
        return v
    for child in ev.children:
        if child.vt == "CONTAINER" and child.children:
            v = child.num(code, conv)
            if v is not None:
                return v
    return None


def _projection_totals(root: Node, rep: ParsedReport) -> None:
    accs = root.find_all(C.ACCUMULATED_XRAY_DOSE)
    planes = []
    for acc in accs:
        # TID 10004 values are normally direct children; some vendors nest them one level deeper
        src = acc
        if acc.find(C.DAP_TOTAL) is None and acc.find(C.RP_DOSE_TOTAL) is None:
            for ch in acc.children:
                if ch.vt == "CONTAINER" and (ch.find(C.DAP_TOTAL) or ch.find(C.RP_DOSE_TOTAL)):
                    src = ch
                    break
        planes.append(
            {
                "plane": acc.text(C.ACQUISITION_PLANE),
                "rpdef": acc.text(C.REFERENCE_POINT_DEFINITION) or src.text(C.REFERENCE_POINT_DEFINITION),
                "dap": src.num(C.DAP_TOTAL, units.to_gycm2),
                "rp": src.num(C.RP_DOSE_TOTAL, units.to_gy),
                "fdap": src.num(C.FLUORO_DAP_TOTAL, units.to_gycm2),
                "frp": src.num(C.FLUORO_RP_DOSE_TOTAL, units.to_gy),
                "adap": src.num(C.ACQ_DAP_TOTAL, units.to_gycm2),
                "arp": src.num(C.ACQ_RP_DOSE_TOTAL, units.to_gy),
                "ft": src.num(C.TOTAL_FLUORO_TIME, units.to_seconds),
                "at": src.num(C.TOTAL_ACQ_TIME, units.to_seconds),
                "fr": src.num(C.TOTAL_FRAMES),
            }
        )
    rep.plane_count = len(planes) or None
    rep.reference_point_definition = next((p["rpdef"] for p in planes if p["rpdef"]), None)
    rep.dap_total_gycm2 = _sum(p["dap"] for p in planes)
    rep.rp_dose_total_gy = _sum(p["rp"] for p in planes)
    rep.rp_dose_max_plane_gy = max((p["rp"] for p in planes if p["rp"] is not None), default=None)
    rep.fluoro_dap_gycm2 = _sum(p["fdap"] for p in planes)
    rep.fluoro_rp_dose_gy = _sum(p["frp"] for p in planes)
    rep.acq_dap_gycm2 = _sum(p["adap"] for p in planes)
    rep.acq_rp_dose_gy = _sum(p["arp"] for p in planes)
    # Fluoro time: planes run concurrently in biplane; report the longest plane (conservative and common practice)
    rep.fluoro_time_s = max((p["ft"] for p in planes if p["ft"] is not None), default=None)
    rep.acq_time_s = max((p["at"] for p in planes if p["at"] is not None), default=None)
    fr = _sum(p["fr"] for p in planes)
    rep.frames_total = int(fr) if fr is not None else None

    # Fall back to event sums where the accumulated container is missing values
    ev = rep.events
    if rep.dap_total_gycm2 is None:
        rep.dap_total_gycm2 = _sum(e.dap_gycm2 for e in ev)
    if rep.rp_dose_total_gy is None:
        rep.rp_dose_total_gy = _sum(e.rp_dose_gy for e in ev)
        if rep.rp_dose_total_gy is not None:
            rep.warnings.append("Dose (RP) Total missing; summed from irradiation events")
    if rep.rp_dose_max_plane_gy is None:
        rep.rp_dose_max_plane_gy = rep.rp_dose_total_gy

    # DX vs fluoroscopy: projection RDSRs without any fluoroscopy are radiography
    has_fluoro = any(e.is_fluoro for e in ev) or (rep.fluoro_time_s or 0) > 0
    if not has_fluoro and ev and all((e.event_type or "").startswith("Stationary") for e in ev) and len(ev) <= 10:
        rep.modality = "DX"


def _ct_event(ev: Node, idx: int, sop: str) -> ParsedEvent:
    params = ev.find(C.CT_ACQUISITION_PARAMETERS)
    dose = ev.find(C.CT_DOSE)
    src = params.find(C.CT_SOURCE_PARAMETERS) if params is not None else None
    phantom = None
    if dose is not None:
        pc = dose.code_value(C.CT_PHANTOM_TYPE)
        pm = (dose.text(C.CT_PHANTOM_TYPE) or "").lower()
        if pc in C.PHANTOM_HEAD or "head" in pm or "16" in pm:
            phantom = "head"
        elif pc in C.PHANTOM_BODY or "body" in pm or "32" in pm:
            phantom = "body"
    uid = ev.text(C.IRRADIATION_EVENT_UID) or f"{sop}.{idx + 1}"
    wed, wed_kind = None, None
    if dose is not None:
        wnode = dose.find(C.CT_WED)
        w = None
        if wnode is not None:
            w = wnode.value if wnode.vt == "NUM" else None
            if w is not None:
                w = units.to_cm(float(w), wnode.unit)
            else:
                w = wnode.deep_num(C.CT_WED_REPRESENTATIVE, units.to_cm)
        if w is None:
            w = dose.deep_num(C.CT_WED, units.to_cm)
        if w is not None and w > 0:
            wed, wed_kind = w, "wed"
        else:
            e = dose.deep_num(C.CT_EFFECTIVE_DIAMETER, units.to_cm)
            if e is None:
                lat = dose.deep_num(C.CT_LATERAL_DIM, units.to_cm)
                ap = dose.deep_num(C.CT_AP_DIM, units.to_cm)
                if lat and ap:
                    e = (lat * ap) ** 0.5
            if e is not None and e > 0:
                wed, wed_kind = e, "effective"
    return ParsedEvent(
        event_uid=uid,
        wed_cm=wed,
        wed_kind=wed_kind,
        event_type=ev.text(C.CT_ACQUISITION_TYPE),
        ct_acquisition_type=ev.text(C.CT_ACQUISITION_TYPE),
        protocol=ev.text(C.ACQUISITION_PROTOCOL),
        target_region=ev.text(C.TARGET_REGION),
        datetime_started=parse_dt(ev.text(C.DATETIME_STARTED)),
        exposure_time_s=params.num(C.EXPOSURE_TIME, units.to_seconds) if params is not None else None,
        scanning_length_mm=params.num(C.CT_SCANNING_LENGTH, units.to_mm) if params is not None else None,
        total_collimation_mm=params.num(C.CT_TOTAL_COLLIMATION, units.to_mm) if params is not None else None,
        z_top_mm=_z(params, C.CT_TOP_Z_SCAN, C.CT_TOP_Z_RECON),
        z_bottom_mm=_z(params, C.CT_BOTTOM_Z_SCAN, C.CT_BOTTOM_Z_RECON),
        pitch=params.num(C.CT_PITCH) if params is not None else None,
        kvp=src.num(C.KVP) if src is not None else None,
        tube_current_ma=(src.num(C.TUBE_CURRENT) or src.num(C.CT_MAX_TUBE_CURRENT)) if src is not None else None,
        ctdivol_mgy=dose.num(C.CT_MEAN_CTDIVOL, units.to_mgy) if dose is not None else None,
        dlp_mgycm=dose.num(C.CT_DLP, units.to_mgycm) if dose is not None else None,
        ssde_mgy=dose.num(C.CT_SSDE, units.to_mgy) if dose is not None else None,
        phantom=phantom,
    )
