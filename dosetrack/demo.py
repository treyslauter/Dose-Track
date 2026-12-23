"""Synthetic RDSR generator: builds standards-shaped X-Ray Radiation Dose SR objects for testing and demos.

All patients are fictional. The objects follow TID 10001 (projection) and TID 10011 (CT) closely enough to
exercise the real parser end to end.
"""

from __future__ import annotations

import math
import random
from datetime import datetime, timedelta

from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

RDSR_CLASS = "1.2.840.10008.5.1.4.1.1.88.67"


def _code(value, scheme, meaning) -> Dataset:
    c = Dataset()
    c.CodeValue, c.CodingSchemeDesignator, c.CodeMeaning = value, scheme, meaning
    return c


def _item(vt, code, meaning, rel="CONTAINS", scheme="DCM") -> Dataset:
    it = Dataset()
    it.RelationshipType = rel
    it.ValueType = vt
    it.ConceptNameCodeSequence = Sequence([_code(code, scheme, meaning)])
    return it


def num(code, meaning, value, unit, unit_meaning=None) -> Dataset:
    it = _item("NUM", code, meaning)
    mv = Dataset()
    mv.NumericValue = f"{value:.6g}"
    mv.MeasurementUnitsCodeSequence = Sequence([_code(unit, "UCUM", unit_meaning or unit)])
    it.MeasuredValueSequence = Sequence([mv])
    return it


def code_item(code, meaning, vcode, vscheme, vmeaning, rel="CONTAINS") -> Dataset:
    it = _item("CODE", code, meaning, rel)
    it.ConceptCodeSequence = Sequence([_code(vcode, vscheme, vmeaning)])
    return it


def text(code, meaning, value, rel="CONTAINS") -> Dataset:
    it = _item("TEXT", code, meaning, rel)
    it.TextValue = value
    return it


def uidref(code, meaning, value, rel="CONTAINS") -> Dataset:
    it = _item("UIDREF", code, meaning, rel)
    it.UID = value
    return it


def dt_item(code, meaning, value: datetime) -> Dataset:
    it = _item("DATETIME", code, meaning)
    it.DateTime = value.strftime("%Y%m%d%H%M%S")
    return it


def container(code, meaning, children, rel="CONTAINS") -> Dataset:
    it = _item("CONTAINER", code, meaning, rel)
    it.ContinuityOfContent = "SEPARATE"
    it.ContentSequence = Sequence(children)
    return it


def _base(patient: dict, study_dt: datetime, device: dict, study_uid: str, accession: str, desc: str) -> Dataset:
    ds = Dataset()
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = RDSR_CLASS
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.file_meta = meta
    ds.SOPClassUID = RDSR_CLASS
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.Modality = "SR"
    ds.PatientID = patient["id"]
    ds.PatientName = patient["name"]
    ds.PatientBirthDate = patient["dob"].strftime("%Y%m%d")
    ds.PatientSex = patient["sex"]
    age = int((study_dt.date() - patient["dob"]).days / 365.25)
    ds.PatientAge = f"{age:03d}Y"
    ds.PatientWeight = str(patient.get("weight", 75))
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = generate_uid()
    ds.StudyDate = study_dt.strftime("%Y%m%d")
    ds.StudyTime = study_dt.strftime("%H%M%S")
    ds.ContentDate, ds.ContentTime = ds.StudyDate, ds.StudyTime
    ds.AccessionNumber = accession
    ds.StudyDescription = desc
    ds.Manufacturer = device["manufacturer"]
    ds.ManufacturerModelName = device["model"]
    ds.DeviceSerialNumber = device["serial"]
    ds.StationName = device["station"]
    ds.InstitutionName = "Demo General Hospital"
    ds.ValueType = "CONTAINER"
    ds.ConceptNameCodeSequence = Sequence([_code("113701", "DCM", "X-Ray Radiation Dose Report")])
    ds.ContinuityOfContent = "SEPARATE"
    ds.CompletionFlag = "COMPLETE"
    ds.VerificationFlag = "UNVERIFIED"
    return ds


def _observer(device):
    return [
        code_item("121005", "Observer Type", "121007", "DCM", "Device", rel="HAS OBS CONTEXT"),
        uidref("121012", "Device Observer UID", device["uid"], rel="HAS OBS CONTEXT"),
        text("121013", "Device Observer Name", device["station"], rel="HAS OBS CONTEXT"),
        text("121014", "Device Observer Manufacturer", device["manufacturer"], rel="HAS OBS CONTEXT"),
        text("121015", "Device Observer Model Name", device["model"], rel="HAS OBS CONTEXT"),
        text("121016", "Device Observer Serial Number", device["serial"], rel="HAS OBS CONTEXT"),
    ]


def make_fluoro_rdsr(patient, study_dt, device, *, target_kar_gy: float, fluoro_min: float, desc: str,
                     n_events: int = 12, rng: random.Random | None = None, study_uid: str | None = None,
                     accession: str | None = None) -> Dataset:
    rng = rng or random.Random()
    study_uid = study_uid or generate_uid()
    accession = accession or f"A{rng.randint(10**6, 10**7 - 1)}"
    ds = _base(patient, study_dt, device, study_uid, accession, desc)
    n_fl = max(1, int(n_events * 0.7))
    weights = [rng.uniform(0.3, 1.7) for _ in range(n_events)]
    acq_share = rng.uniform(0.35, 0.6)
    fl_w, aq_w = sum(weights[:n_fl]), sum(weights[n_fl:]) or 1
    events, t = [], study_dt
    tot = dict(fdap=0.0, frp=0.0, adap=0.0, arp=0.0, ft=0.0, at=0.0, frames=0)
    fl_time_each = fluoro_min * 60 / n_fl
    # a procedure uses a few working views; table pans a little between them
    views = [(rng.uniform(-45, 45), rng.uniform(-30, 30)) for _ in range(rng.randint(2, 4))]
    table0 = (rng.uniform(800, 1100), rng.uniform(-30, 30), rng.uniform(900, 1000))
    for i, w in enumerate(weights):
        fluoro = i < n_fl
        share = (1 - acq_share) * w / fl_w if fluoro else acq_share * w / aq_w
        rp = target_kar_gy * share
        vi = rng.randrange(len(views))
        view = views[vi]
        field_cm2 = rng.uniform(80, 160)
        dap_gym2 = rp * field_cm2 * rng.uniform(0.5, 0.8) / 1e4  # KAP ~ Ka,r x field area (at RP)
        dur = fl_time_each * rng.uniform(0.7, 1.3) if fluoro else rng.uniform(3, 12)
        t = t + timedelta(seconds=dur + rng.uniform(20, 240))
        etype = code_item("113721", "Irradiation Event Type", *(("P5-06000", "SRT", "Fluoroscopy") if fluoro else
                                                                 ("113611", "DCM", "Stationary Acquisition")))
        children = [
            code_item("113764", "Acquisition Plane", "113622", "DCM", "Single Plane"),
            dt_item("111526", "DateTime Started", t),
            etype,
            text("125203", "Acquisition Protocol", "Fluoro 7.5 p/s" if fluoro else "DSA 3 f/s"),
            uidref("113769", "Irradiation Event UID", generate_uid()),
            num("122130", "Dose Area Product", dap_gym2, "Gy.m2"),
            num("113738", "Dose (RP)", rp, "Gy"),
            num("112011", "Positioner Primary Angle", view[0] + rng.uniform(-4, 4), "deg"),
            num("112012", "Positioner Secondary Angle", view[1] + rng.uniform(-3, 3), "deg"),
            container("113854", "Irradiation Event X-Ray Source Data", [
                num("113748", "Distance Source to Isocenter", 765, "mm"),
                num("113737", "Distance Source to Reference Point", 615, "mm"),
                num("113750", "Distance Source to Detector", rng.uniform(950, 1150), "mm"),
            ]),
            num("113751", "Table Longitudinal Position", table0[0] + vi * rng.uniform(20, 60), "mm"),
            num("113752", "Table Lateral Position", table0[1] + rng.uniform(-10, 10), "mm"),
            num("113753", "Table Height Position", table0[2] + rng.uniform(-5, 5), "mm"),
            num("113733", "KVP", rng.uniform(70, 105), "kV"),
            num("113734", "X-Ray Tube Current", rng.uniform(10, 400), "mA"),
            num("113742", "Irradiation Duration", dur, "s"),
        ]
        if fluoro:
            children.append(num("113791", "Pulse Rate", 7.5, "{pulse}/s"))
            tot["fdap"] += dap_gym2; tot["frp"] += rp; tot["ft"] += dur  # noqa: E702
        else:
            tot["adap"] += dap_gym2; tot["arp"] += rp; tot["at"] += dur  # noqa: E702
            tot["frames"] += int(dur * 3)
        events.append(container("113706", "Irradiation Event X-Ray Data", children))
    acc = container("113702", "Accumulated X-Ray Dose Data", [
        code_item("113764", "Acquisition Plane", "113622", "DCM", "Single Plane"),
        text("113780", "Reference Point Definition", "15cm from Isocenter toward Source"),
        num("113722", "Dose Area Product Total", tot["fdap"] + tot["adap"], "Gy.m2"),
        num("113725", "Dose (RP) Total", tot["frp"] + tot["arp"], "Gy"),
        num("113726", "Fluoro Dose Area Product Total", tot["fdap"], "Gy.m2"),
        num("113728", "Fluoro Dose (RP) Total", tot["frp"], "Gy"),
        num("113730", "Total Fluoro Time", tot["ft"], "s"),
        num("113727", "Acquisition Dose Area Product Total", tot["adap"], "Gy.m2"),
        num("113729", "Acquisition Dose (RP) Total", tot["arp"], "Gy"),
        num("113855", "Total Acquisition Time", tot["at"], "s"),
        num("113731", "Total Number of Radiographic Frames", tot["frames"], "1"),
    ])
    ds.ContentSequence = Sequence([
        code_item("121058", "Procedure reported", "113704", "DCM", "Projection X-Ray", rel="HAS CONCEPT MOD"),
        *_observer(device),
        code_item("113705", "Scope of Accumulation", "113014", "DCM", "Study", rel="HAS OBS CONTEXT"),
        acc,
        *events,
    ])
    return ds


CT_PROTOCOLS = {
    "head": ("CT Head w/o contrast", "Brain", "T-A0100", "head", (45, 68), (12, 16)),
    "chest": ("CT Chest w/ contrast", "Chest", "T-D3000", "body", (6, 14), (30, 38)),
    "abdpel": ("CT Abdomen Pelvis w/ contrast", "Abdomen and Pelvis", "T-D0010", "body", (8, 18), (40, 50)),
    "cap": ("CT Chest Abdomen Pelvis", "Chest, Abdomen and Pelvis", "T-D0010", "body", (8, 16), (60, 70)),
    "perfusion": ("CT Brain Perfusion", "Brain", "T-A0100", "head", (180, 320), (3, 4)),
}


# How each demo scanner spells the same exam (real sites look like this)
CT_NAME_STYLES = {
    "CT-ED-1": {"head": "CT HEAD W/O", "chest": "CT CHEST W CONTRAST", "abdpel": "CT ABD/PEL W/",
                "cap": "CT CHEST/ABD/PELVIS W", "perfusion": "CT PERFUSION BRAIN"},
    "CT-MAIN-2": {"head": "Head^HeadRoutine_NonCon (Adult)", "chest": "Thorax^Chest_C+ (Adult)",
                  "abdpel": "Abdomen^AbdPel_C (Adult)", "cap": "Thorax^TAP_IV (Adult)",
                  "perfusion": "Neuro^Brain_Perfusion (Adult)"},
}


def make_ct_rdsr(patient, study_dt, device, *, exam: str, scale: float = 1.0, repeats: int = 1,
                 rng: random.Random | None = None, desc: str | None = None, wed_cm: float | None = None) -> Dataset:
    rng = rng or random.Random()
    std_desc, region, region_code, phantom, ctdi_rng, len_rng = CT_PROTOCOLS[exam]
    desc = desc or CT_NAME_STYLES.get(device["station"], {}).get(exam, std_desc)
    ds = _base(patient, study_dt, device, generate_uid(), f"C{rng.randint(10**6, 10**7 - 1)}", desc)
    ph_code = ("113690", "IEC Head Dosimetry Phantom") if phantom == "head" else ("113691", "IEC Body Dosimetry Phantom")
    series = [("Topogram", "113805", "Constant Angle Acquisition", 0.1, 50)]
    if exam in ("chest", "abdpel", "cap") and rng.random() < 0.7:
        # contrast bolus tracking: repeated low-dose scans at one table position before the main series
        name = {"CT-ED-1": "SmartPrep", "CT-MAIN-2": "Monitoring"}.get(device["station"], "Bolus Tracking")
        series.append((name, "113611", "Stationary Acquisition", rng.uniform(8, 45), 10))
    for r in range(repeats):
        series.append((f"{std_desc.replace('CT ', '')}{' ' + str(r + 1) if repeats > 1 else ''}", "116152004",
                       "Spiral Acquisition", rng.uniform(*ctdi_rng) * scale, rng.uniform(*len_rng) * 10))
    events, dlp_tot = [], 0.0
    t_ev = study_dt
    for name, tcode, tmeaning, ctdi, length_mm in series:
        dlp = ctdi * (length_mm / 10 + 2)
        dlp_tot += dlp
        t_ev += timedelta(minutes=rng.uniform(1.0, 3.5))
        events.append(container("113819", "CT Acquisition", [
            text("125203", "Acquisition Protocol", name),
            dt_item("111526", "DateTime Started", t_ev),
            code_item("123014", "Target Region", region_code, "SRT", region),
            code_item("113820", "CT Acquisition Type", tcode, "DCM" if tcode.startswith("113") else "SCT", tmeaning),
            uidref("113769", "Irradiation Event UID", generate_uid()),
            container("113822", "CT Acquisition Parameters", [
                num("113824", "Exposure Time", rng.uniform(2, 12), "s"),
                num("113825", "Scanning Length", length_mm, "mm"),
                num("113827", "Nominal Total Collimation Width", 40, "mm"),
                num("113828", "Pitch Factor", 0.984, "{ratio}"),
                container("113831", "CT X-Ray Source Parameters", [
                    text("113832", "Identification of the X-Ray Source", "A"),
                    num("113733", "KVP", 120, "kV"),
                    num("113734", "X-Ray Tube Current", rng.uniform(150, 450), "mA"),
                ]),
            ]),
            container("113829", "CT Dose", [
                num("113830", "Mean CTDIvol", ctdi, "mGy"),
                code_item("113835", "CTDIw Phantom Type", ph_code[0], "DCM", ph_code[1]),
                num("113838", "DLP", dlp, "mGy.cm"),
                *([num("113980", "Water Equivalent Diameter", wed_cm, "cm")] if wed_cm and tcode != "113805" else []),
            ]),
        ]))
    ds.ContentSequence = Sequence([
        code_item("121058", "Procedure reported", "P5-08000", "SRT", "Computed Tomography X-Ray",
                  rel="HAS CONCEPT MOD"),
        *_observer(device),
        code_item("113705", "Scope of Accumulation", "113014", "DCM", "Study", rel="HAS OBS CONTEXT"),
        container("113811", "CT Accumulated Dose Data", [
            num("113812", "Total Number of Irradiation Events", len(events), "{events}"),
            num("113813", "CT Dose Length Product Total", dlp_tot, "mGy.cm"),
        ]),
        *events,
    ])
    return ds


# ----------------------------------------------------------------------------- demo population

DEVICES = [
    dict(uid="1.2.826.0.1.3680043.10.999.1", manufacturer="Acme Medical", model="Angio X9", serial="AX9-001",
         station="IR-SUITE-1"),
    dict(uid="1.2.826.0.1.3680043.10.999.2", manufacturer="Acme Medical", model="Cath C7 Biplane", serial="CC7-014",
         station="CATH-LAB-2"),
    dict(uid="1.2.826.0.1.3680043.10.999.3", manufacturer="Acme Medical", model="FluoroRoom F2", serial="FR2-220",
         station="GI-FLUORO-1"),
    dict(uid="1.2.826.0.1.3680043.10.999.4", manufacturer="Example CT", model="Scanner 128", serial="S128-7",
         station="CT-ED-1"),
    dict(uid="1.2.826.0.1.3680043.10.999.5", manufacturer="Example CT", model="Scanner 256", serial="S256-3",
         station="CT-MAIN-2"),
]
# Third CT, outpatient imaging centre: used only by the fleet demo (fleet_population)
CT_OUTPATIENT = dict(uid="1.2.826.0.1.3680043.10.999.6", manufacturer="Example CT", model="Scanner 64",
                     serial="S64-12", station="CT-OP-3")

FIRST = ["Alex", "Jordan", "Sam", "Taylor", "Morgan", "Casey", "Riley", "Jamie", "Avery", "Quinn", "Drew", "Rowan",
         "Emery", "Parker", "Reese", "Skyler", "Hayden", "Cameron", "Dakota", "Finley"]
LAST = ["Testpatient", "Sample", "Demo", "Example", "Phantom", "Fictional", "Placeholder", "Mockup"]

FLUORO_PROCS = [
    ("Coronary angiography", 0.6, 6), ("PCI", 2.2, 22), ("CTO PCI", 4.5, 55), ("TIPS", 2.8, 40),
    ("Uterine fibroid embolization", 2.0, 30), ("Hepatic chemoembolization", 1.8, 25),
    ("Neuro embolization", 3.5, 60), ("Barium swallow", 0.05, 2.5), ("ERCP", 0.15, 6), ("EVAR", 1.6, 25),
]


FLUORO_NAME_STYLES = {
    "CATH-LAB-2": {"Coronary angiography": "LEFT HEART CATH", "PCI": "PTCA/STENT", "CTO PCI": "CTO PCI"},
    "IR-SUITE-1": {"Hepatic chemoembolization": "TACE LIVER", "Uterine fibroid embolization": "UFE",
                   "TIPS": "TIPS CREATION", "EVAR": "EVAR", "Neuro embolization": "CEREBRAL ANEURYSM COILING"},
    "GI-FLUORO-1": {"Barium swallow": "ESOPHAGRAM", "ERCP": "ERCP"},
}


def _demo_wed(rng: random.Random, exam: str, years: float, weight: float) -> float:
    if exam in ("head", "perfusion"):
        return round(min(17.5, 11 + 5 * min(years, 12) / 12) * rng.uniform(0.95, 1.05), 1)
    return round(max(10.0, min(42.0, 8 + 2.9 * weight ** 0.5 * rng.uniform(0.9, 1.1))), 1)


def generate_population(n_patients: int = 60, days: int = 180, seed: int = 7, end: datetime | None = None,
                        n_peds: int = 90):
    """Yield synthetic RDSR datasets for a demo population, including deliberate high-dose cases."""
    rng = random.Random(seed)
    end = end or datetime.now().replace(microsecond=0)
    for p in range(n_patients):
        dob = (end - timedelta(days=rng.uniform(1, 90) * 365.25)).date()
        if p % 15 == 3:  # a few children
            dob = (end - timedelta(days=rng.uniform(1, 9) * 365.25)).date()
        pt = dict(id=f"DEMO{p:05d}", name=f"{rng.choice(LAST)}^{rng.choice(FIRST)}", dob=dob,
                  sex=rng.choice("MF"), weight=rng.randint(15 if (end.date() - dob).days < 3650 else 50, 110))
        n_studies = rng.choice([1, 1, 1, 2, 2, 3, 4])
        is_ped = (end.date() - dob).days < 18 * 365
        for _ in range(n_studies):
            when = end - timedelta(days=rng.uniform(0, days), hours=rng.uniform(0, 10))
            when = when.replace(hour=rng.randint(7, 19), microsecond=0)
            if not is_ped and rng.random() < 0.45:
                proc, kar, fmin = rng.choice(FLUORO_PROCS)
                kar *= rng.lognormvariate(0, 0.35)
                fmin *= rng.lognormvariate(0, 0.4)
                dev = DEVICES[1] if proc in ("Coronary angiography", "PCI", "CTO PCI") else (
                    DEVICES[2] if proc in ("Barium swallow", "ERCP") else DEVICES[0])
                name = FLUORO_NAME_STYLES.get(dev["station"], {}).get(proc, proc)
                yield make_fluoro_rdsr(pt, when, dev, target_kar_gy=kar, fluoro_min=fmin, desc=name, rng=rng,
                                       n_events=rng.randint(6, 25))
            else:
                exam = rng.choice(["head", "chest", "abdpel", "abdpel", "cap", "head"])
                dev = rng.choice(DEVICES[3:])
                yield make_ct_rdsr(pt, when, dev, exam=exam, rng=rng,
                                   scale=(0.4 if is_ped else 1.0) * rng.lognormvariate(0, 0.25),
                                   wed_cm=_demo_wed(rng, exam, (when.date() - dob).days / 365.25, pt["weight"])
                                   if dev["station"] == "CT-MAIN-2" else None)

    # Pediatric head and abdomen/pelvis CT across the Leapfrog age strata
    for p in range(n_peds):
        years = rng.choice([0.5, 2, 3, 6, 8, 11, 13, 16, 17]) * rng.uniform(0.8, 1.15)
        years = min(years, 17.8)
        dob = (end - timedelta(days=years * 365.25)).date()
        wt = int(max(4, min(80, 3.5 + 2.6 * years * (1.1 if years > 10 else 1.0) + rng.uniform(-2, 4))))
        ped = dict(id=f"DEMOP{p:04d}", name=f"{rng.choice(LAST)}^{rng.choice(FIRST)}", dob=dob,
                   sex=rng.choice("MF"), weight=wt)
        when = end - timedelta(days=rng.uniform(0, days))
        when = when.replace(hour=rng.randint(7, 22), microsecond=0)
        exam = rng.choice(["head", "abdpel"])
        dev = rng.choice(DEVICES[3:])
        size = 0.35 + 0.6 * min(years, 16) / 16
        yield make_ct_rdsr(ped, when, dev, exam=exam, rng=rng, scale=size * rng.lognormvariate(0, 0.3),
                           wed_cm=_demo_wed(rng, exam, years, wt) if dev["station"] == "CT-MAIN-2" else None)

    # Deliberate scenarios so every alert type has an example
    def pt(i, name, years):
        return dict(id=f"DEMOX{i}", name=name, dob=(end - timedelta(days=years * 365.25)).date(), sex="M", weight=95)

    big = pt(1, "Highdose^Riley", 67)
    yield make_fluoro_rdsr(big, end - timedelta(days=40), DEVICES[1], target_kar_gy=3.4, fluoro_min=48, desc="CTO PCI", rng=rng, n_events=30)
    yield make_fluoro_rdsr(big, end - timedelta(days=12), DEVICES[1], target_kar_gy=2.6, fluoro_min=35, desc="CTO PCI (staged)", rng=rng, n_events=24)
    srdl = pt(2, "Embolization^Casey", 54)
    yield make_fluoro_rdsr(srdl, end - timedelta(days=3), DEVICES[0], target_kar_gy=6.3, fluoro_min=72, desc="Neuro embolization", rng=rng, n_events=40)
    perf = pt(3, "Strokecode^Jamie", 71)
    yield make_ct_rdsr(perf, end - timedelta(days=1), DEVICES[4], exam="perfusion", repeats=2, scale=3.2, rng=rng)
    yield make_ct_rdsr(perf, end - timedelta(days=1, hours=-1), DEVICES[4], exam="head", scale=1.5, rng=rng)
    kid = pt(4, "Pediatric^Avery", 4)
    yield make_ct_rdsr(kid, end - timedelta(days=6), DEVICES[3], exam="abdpel", scale=1.1, rng=rng)
    freq = pt(5, "Frequent^Morgan", 48)
    for k in range(6):
        yield make_ct_rdsr(freq, end - timedelta(days=20 + k * 45), DEVICES[3 + k % 2], exam="cap", scale=1.6, rng=rng)


TECHS = ["Tech^Avery", "Tech^Blake", "Tech^Corey", "Tech^Devon", "Tech^Ellis", "Tech^Frankie", "Tech^Gray",
         "Tech^Harper"]


def fleet_population(weeks: int = 52, seed: int = 21, end: datetime | None = None):
    """DEMO ONLY: a year of routine adult head and abdomen/pelvis CT on both demo scanners, with
    * a sustained dose rise on CT-ED-1 abdomen/pelvis in the last 7 weeks (an unexplained drift to find),
    * CT-ED-1 heads running about 20 % above CT-MAIN-2 (a fleet harmonisation target),
    * a step down on CT-MAIN-2 heads 30 weeks ago (a logged protocol change),
    * a second head protocol on CT-MAIN-2 (duplicate) and an old protocol not used for months (retire candidate),
    and realistic hours / shifts / technologists for the utilization page."""
    rng = random.Random(seed)
    end = end or datetime.now().replace(microsecond=0)
    start = end - timedelta(weeks=weeks)
    hours = [7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 13, 14, 14, 15, 16, 16, 17, 18, 19, 20, 21, 22, 23, 0, 2, 4]
    for w in range(weeks):
        wk = start + timedelta(weeks=w)
        for dev in DEVICES[3:] + [CT_OUTPATIENT]:
            for exam in ("head", "abdpel"):
                for _ in range(rng.randint(4, 7)):
                    when = wk + timedelta(days=rng.randint(0, 6))
                    when = when.replace(hour=rng.choice(hours), minute=rng.randint(0, 59), second=0, microsecond=0)
                    if when > end:
                        continue
                    scale = rng.lognormvariate(0, 0.12)
                    desc = None
                    if exam == "head" and dev["station"] == "CT-ED-1":
                        scale *= 1.3
                    if exam == "head" and dev["station"] == "CT-MAIN-2":
                        scale *= 1.0 if w >= weeks - 30 else 1.12
                        if rng.random() < 0.3:
                            desc = "Head^Head_Seq (Adult)"
                    if exam == "abdpel" and dev["station"] == "CT-ED-1":
                        if w >= weeks - 7:
                            scale *= 1.35
                        if w < 12 and rng.random() < 0.25:
                            desc = "CT ABD/PEL W/ (OLD)"
                    years = rng.uniform(25, 85)
                    pt = dict(id=f"DEMOF{w:02d}{rng.randint(0, 10**6):06d}", name=f"{rng.choice(LAST)}^{rng.choice(FIRST)}",
                              dob=(when - timedelta(days=years * 365.25)).date(), sex=rng.choice("MF"),
                              weight=rng.randint(55, 110))
                    ds = make_ct_rdsr(pt, when, dev, exam=exam, rng=rng, scale=scale, desc=desc,
                                     wed_cm=_demo_wed(rng, exam, years, pt["weight"]))
                    shift = 0 if 7 <= when.hour < 15 else (1 if 15 <= when.hour < 23 else 2)
                    ds.OperatorsName = rng.choice(TECHS[shift * 3: shift * 3 + 3] or TECHS[-2:])
                    yield ds


def demo_protocol_changes(session, weeks: int = 52) -> None:
    """DEMO ONLY: approve the demo scanners' protocol names (as a physicist would in the review queue) and
    log the change that explains the CT-MAIN-2 head step (fleet_population)."""
    from sqlalchemy import select

    from .models import Device, ProtocolChange, ProtocolMapping, StandardProtocol

    review = {"HEAD": "CT Head without contrast",
              "ABDOMEN C PELVIS": "CT Abdomen and pelvis with contrast"}
    for m in session.scalars(select(ProtocolMapping).where(ProtocolMapping.status.in_(("suggested", "unmapped")))):
        target = review.get(m.normalized)
        if target is None and "HEAD" in m.normalized and "SEQ" in m.normalized:
            target = "CT Head without contrast"
        if target:
            m.standard_protocol_id = session.scalar(select(StandardProtocol.id).where(StandardProtocol.name == target))
            m.status, m.reviewed_by = "approved", "demo"
    session.flush()

    dev = session.scalar(select(Device).where(Device.station_name == "CT-MAIN-2"))
    sp = session.scalar(select(StandardProtocol).where(StandardProtocol.name == "CT Head without contrast"))
    if dev and sp and not session.scalar(select(ProtocolChange.id)):
        session.add(ProtocolChange(changed_on=(datetime.now() - timedelta(weeks=30)).date(), device_id=dev.id,
                                   standard_protocol_id=sp.id, kind="parameter change",
                                   description="Routine head: reference mAs 320 → 285 (DEMO)",
                                   reason="Harmonise with ACR reference level", expected_effect="CTDIvol −10 %",
                                   status="verified", created_by="demo"))
        session.flush()


def synthetic_image_quality(session, seed: int = 11) -> int:
    """DEMO ONLY: give CT studies a synthetic global noise and effective diameter, because the demo has no
    images to measure. Noise rises with patient size and falls with dose (N proportional to 1/sqrt(CTDIvol)).
    Never used outside `dosetrack demo`."""
    import math

    from sqlalchemy import select

    from . import ecqm
    from .models import Study

    rng = random.Random(seed)
    n = 0
    prm = ecqm.params(session)
    for st in session.scalars(select(Study).where(Study.modality == "CT")):
        main = [e for e in st.events if e.ctdivol_mgy and e.ctdivol_mgy >= 0.5 and not e.is_monitoring]
        if not main or rng.random() < 0.08:  # a few exams without images, to show "not scored"
            continue
        ev = max(main, key=lambda e: e.ctdivol_mgy)
        head = ev.phantom == "head"
        d = st.wed_cm or (17.0 if head else rng.gauss(29, 4))
        st.effective_diameter_cm = round(d * rng.uniform(0.97, 1.06), 1)
        st.effective_diameter_source = "image-head" if head else "image-body"
        base, ref = (7.0, 58.0) if head else (12.5, 12.0)
        noise = base * math.sqrt(ref / ev.ctdivol_mgy) * math.exp(0.045 * (d - (17 if head else 30)))
        noise = round(max(2.0, noise * rng.lognormvariate(0, 0.12)), 1)
        st.noise_series = {"demo": {"desc": "DEMO synthetic (no images in demo)", "n": 5, "sum": noise * 5,
                                    "mean": noise, "slice_mm": 3.0, "noise_3mm": noise}}
        st.global_noise_hu = noise
        _demo_anatomy(st, ev, rng)
        ecqm.update_study(st, session, prm)
        n += 1
    session.flush()
    demo_topograms(session)
    return n


_REF_OUTLINE = [[0, 0], [1.5, 11], [6, 15.6], [13, 15.2], [19, 11], [22, 11.6], [25, 32], [29, 40], [45, 34],
                [58, 31], [75, 35], [88, 34], [95, 26], [130, 14]]


DEMO_TOPOGRAMS = 60  # newest CT exams that get a synthetic topogram; the others show the phantom


def demo_topograms(session, seed: int = 5) -> int:
    """DEMO ONLY: a synthetic topogram for the newest CT exams, made from the phantom pictures (no patient)."""
    import numpy as np
    from sqlalchemy import select

    from . import phantom
    from .models import LocalizerImage, Study
    from .screenocr import png_bytes, read_png

    rng = np.random.default_rng(seed)
    n = 0
    for st in session.scalars(select(Study).where(Study.modality == "CT").order_by(Study.study_datetime.desc())):
        main = [e for e in st.events if e.z_top_mm is not None and e.z_bottom_mm is not None and not e.is_monitoring]
        if not main or not st.patient_height_m or st.localizer_images:
            continue
        sex = "F" if st.patient and st.patient.sex == "F" else "M"
        hs = st.patient_height_m * 100 / (163.0 if sex == "F" else 176.0)
        a = max(-3.0, -max(e.z_top_mm for e in main) / 10 - rng.uniform(3, 6))  # cm below the vertex
        b = -min(e.z_bottom_mm for e in main) / 10 + rng.uniform(3, 6)
        for view, meta in phantom.for_display(sex).items():
            src = read_png((phantom.DIR / meta["url"].rsplit("/", 1)[1]).read_bytes()).astype(np.float32)
            px = 0.15  # cm
            wide = np.sqrt(hs) * rng.uniform(0.94, 1.06)
            y = np.arange(a, b, px)
            x = np.arange(-25, 25, px)
            r = np.round(y / hs * src.shape[0] / meta["length"]).astype(int)
            shift = (st.centering or {}).get("lateral_cm" if view == "frontal" else "vertical_cm") or 0.0
            c = np.round(((x - shift) / wide - meta["left"]) * src.shape[1] / meta["width"]).astype(int)
            ok = np.outer((r >= 0) & (r < src.shape[0]), (c >= 0) & (c < src.shape[1]))
            pic = src[np.clip(r, 0, src.shape[0] - 1)][:, np.clip(c, 0, src.shape[1] - 1)] * ok
            pic = np.clip(pic * rng.uniform(0.9, 1.0) + rng.normal(0, 5, pic.shape), 0, 255).astype(np.uint8)
            st.localizer_images.append(LocalizerImage(
                view=view, z_top_mm=round(-a * 10, 1), z_bottom_mm=round(-(a + len(y) * px) * 10, 1), left_mm=-250.0,
                width_mm=round(len(x) * px * 10, 1), png=png_bytes(pic)))
        n += 1
        if n >= DEMO_TOPOGRAMS:
            break
    session.flush()
    return n


def _demo_anatomy(st, ev, rng) -> None:
    """Synthetic localizer outline, scan positions, height and centring for demo CT studies (no images)."""
    from . import anatomy, organdose

    sex = (st.patient.sex or "M").upper()[:1] if st.patient else "M"
    ref_h = anatomy.ref_height(sex)
    h = max(150.0, min(200.0, rng.gauss(ref_h, 7)))
    st.patient_height_m, st.height_source = round(h / 100, 2), "dicom"
    hs = h / ref_h
    w = math.sqrt(hs) * (st.wed_cm or 29) / 29
    st.localizer = {"view": "frontal", "vertex_z_mm": 0.0, "shoulder_z_mm": round(-260 * hs, 1),
                    "z_top_mm": 30.0, "z_bottom_mm": round(-1000 * hs, 1), "frame_uid": None, "position": "HFS",
                    "profile": [[round(-y * hs * 10, 1), round(wd * w, 1)] for y, wd in _REF_OUTLINE if y * hs <= 100]}
    regs, _ = organdose.event_regions(ev, st.study_description or "")
    if regs:
        region = "cap" if regs == ["chest", "abdpel"] else regs[0]
        length = (ev.scanning_length_mm or 300) / 10
        a, b = organdose.region_range_cm(region, sex, hs)
        start = (a + b) / 2 - length / 2 + rng.gauss(0, 2.5)
        ev.z_top_mm, ev.z_bottom_mm = round(-max(start, 0) * 10, 1), round(-(max(start, 0) + length) * 10, 1)
    worse = st.device is not None and st.device.station_name == "CT-ED-1"
    v = rng.gauss(3.2 if worse else 1.2, 1.2)
    x = rng.gauss(0, 0.6)
    st.centering = {"n": 3, "sum_lateral": x * 3, "sum_vertical": v * 3, "lateral_cm": round(x, 1),
                    "vertical_cm": round(v, 1), "radial_cm": round(math.hypot(x, v), 1),
                    "origin": "demo (synthetic)"}
    organdose.update_study(st)
