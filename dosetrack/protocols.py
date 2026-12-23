"""Protocol standardisation: group each scanner's protocol / study names under standard exam names.

How a raw name such as "Abdomen^AbdPel_WO (Adult)" or "CT ABD/PEL W/O" is handled:
  1. normalise: upper-case, split on punctuation, expand abbreviations (ABD -> ABDOMEN, W/O -> WITHOUT),
     drop noise words (ROUTINE, ADULT, HELICAL, ...). Spelling variants collapse to one key, so every
     scanner that writes "ABD PEL WO" in any form shares one mapping row.
  2. extract features: body regions, contrast phase, exam-type tags (CTA, PERFUSION, PCI, ERCP, ...).
  3. score against every standard protocol on features plus text similarity.
  4. >= auto threshold: used immediately (status "auto", shown for review); >= suggest threshold: proposed
     for a person to approve; otherwise queued as "unmapped". Approved / ignored rows are never overwritten.
"""

from __future__ import annotations

import difflib
import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import ProtocolMapping, StandardProtocol, Study

AUTO_THRESHOLD = 0.85
SUGGEST_THRESHOLD = 0.5

# --------------------------------------------------------------------------- normalisation

# Multi-word phrases first (applied on the space-joined string)
_PHRASES = [
    (r"\bW\s*/\s*O\b|\bW\s*O\b(?!\s*W)", " WITHOUT "),
    (r"\bW\s*/?\s*\+?\s*W\s*/?\s*O\b|\bWITH\s+(AND\s+)?WITHOUT\b|\bPRE\s*(AND|&|/)?\s*POST\b|\bW\s*WO\b|\bWWO\b",
     " WITH_WITHOUT "),
    (r"\bNON\s*-?\s*CON(TRAST)?\b|\bNON\s*-?\s*ENHANCED\b|\bNO\s+CONTRAST\b|\bUNENHANCED\b|\bPLAIN\b", " WITHOUT "),
    (r"\bC\s*\+", " WITH "),
    (r"\bA\s*/\s*P\b", " ABDOMEN PELVIS "),
    (r"\b(C|CERVICAL)\s*-?\s*SPINE\b", " CSPINE "), (r"\b(T|THORACIC)\s*-?\s*SPINE\b", " TSPINE "),
    (r"\b(L|LUMBAR)\s*-?\s*SPINE\b", " LSPINE "),
    (r"\bC\s*-(?=\s|$)", " WITHOUT "),
    (r"\bCHEST\s*/?\s*ABD(OMEN)?\s*/?\s*PEL(VIS)?\b", " CHEST ABDOMEN PELVIS "),
    (r"\bLOW\s*DOSE\s*(LUNG|CHEST)?\s*(CA|CANCER)?\s*SCREEN(ING)?\b|\bLDCT\b|\bLUNG\s*SCREEN(ING)?\b", " LUNGSCREEN "),
    (r"\bCA(LCIUM)?\s*SCOR(E|ING)\b|\bCAC\b", " CALCIUMSCORE "),
    (r"\bPULMONARY\s*EMBOL(US|ISM)?\b|\bPE\s*PROTOCOL\b|\bCTPA\b", " PE "),
    (r"\bUPPER\s*GI\b", " UGI "),
    (r"\bBARIUM\s*SWALLOW\b|\bESOPHAGRAM\b|\bSWALLOW\b", " SWALLOW "),
]

_ABBREV = {
    "ABD": "ABDOMEN", "ABDO": "ABDOMEN", "ABDOM": "ABDOMEN", "ABDOMINAL": "ABDOMEN", "ABDOMEN": "ABDOMEN",
    "PEL": "PELVIS", "PELV": "PELVIS", "PELVIC": "PELVIS",
    "AP": "ABDOMEN PELVIS", "ABDPEL": "ABDOMEN PELVIS", "ABDPELV": "ABDOMEN PELVIS",
    "CAP": "CHEST ABDOMEN PELVIS", "TAP": "CHEST ABDOMEN PELVIS", "CTAP": "CHEST ABDOMEN PELVIS",
    "THORAX": "CHEST", "THOR": "CHEST", "THX": "CHEST", "LUNG": "CHEST", "LUNGS": "CHEST", "HRCT": "CHEST HRCT",
    "BRAIN": "HEAD", "CRANIAL": "HEAD", "SKULL": "HEAD", "NEURO": "HEAD",
    "SINUSES": "SINUS", "PNS": "SINUS", "MAXFACE": "FACE", "FACIAL": "FACE", "MAXILLOFACIAL": "FACE",
    "ORBITS": "ORBIT", "IACS": "TEMPORAL", "IAC": "TEMPORAL",
    "CSPINE": "CSPINE", "TSPINE": "TSPINE", "LSPINE": "LSPINE",
    "WO": "WITHOUT", "NC": "WITHOUT", "NONCON": "WITHOUT", "WITHOUT": "WITHOUT",
    "W": "WITH", "WC": "WITH", "CE": "CONTRAST", "IV": "CONTRAST", "CONTRAST": "CONTRAST", "ENHANCED": "CONTRAST",
    "POST": "CONTRAST", "LUMBAR": "LSPINE",
    "WITH": "WITH",
    "ANGIO": "CTA", "ANGIOGRAM": "CTA", "ANGIOGRAPHY": "ANGIOGRAPHY", "CTA": "CTA",
    "PERF": "PERFUSION", "PERFUSION": "PERFUSION",
    "CARDIAC": "CARDIAC", "HEART": "CARDIAC", "CORONARY": "CORONARY", "CORONARIES": "CORONARY", "CCTA": "CTA CORONARY",
    "COR": "CORONARY", "CATH": "CORONARY",
    "STONE": "STONE", "KUB": "STONE", "RENALSTONE": "STONE", "UROGRAM": "UROGRAM", "UROGRAPHY": "UROGRAM",
    "COLONOGRAPHY": "COLONOGRAPHY", "COLONOSCOPY": "COLONOGRAPHY",
    "ENTEROGRAPHY": "ENTEROGRAPHY", "TRAUMA": "TRAUMA", "PANSCAN": "TRAUMA",
    "PCI": "PCI", "PTCA": "PCI", "STENT": "STENT", "ANGIOPLASTY": "ANGIOPLASTY", "CTO": "PCI CTO",
    "TAVR": "TAVR", "TAVI": "TAVR", "ABLATION": "ABLATION", "EP": "ABLATION",
    "PACEMAKER": "PACEMAKER", "ICD": "PACEMAKER", "PPM": "PACEMAKER",
    "CEREBRAL": "HEAD", "EMBOLIZATION": "EMBOLIZATION", "EMBOLISATION": "EMBOLIZATION", "EMBO": "EMBOLIZATION",
    "COILING": "EMBOLIZATION", "THROMBECTOMY": "THROMBECTOMY", "TIPS": "TIPS", "TIPSS": "TIPS",
    "CHEMOEMBOLIZATION": "CHEMOEMBOLIZATION EMBOLIZATION LIVER", "TACE": "CHEMOEMBOLIZATION EMBOLIZATION LIVER",
    "Y90": "RADIOEMBOLIZATION EMBOLIZATION LIVER", "HEPATIC": "LIVER", "LIVER": "LIVER",
    "UFE": "UFE EMBOLIZATION", "UTERINE": "UFE", "FIBROID": "UFE",
    "EVAR": "EVAR", "TEVAR": "EVAR", "AORTA": "AORTA", "AORTIC": "AORTA",
    "PERIPHERAL": "PERIPHERAL", "RUNOFF": "PERIPHERAL", "FEMORAL": "PERIPHERAL", "SFA": "PERIPHERAL",
    "VERTEBROPLASTY": "VERTEBROPLASTY", "KYPHOPLASTY": "VERTEBROPLASTY",
    "ERCP": "ERCP", "UGI": "UGI", "SWALLOW": "SWALLOW", "NEPHROSTOMY": "NEPHROSTOMY", "PCN": "NEPHROSTOMY",
    "BILIARY": "BILIARY", "PTC": "BILIARY", "PORT": "PORT", "PICC": "PORT", "IVC": "IVCFILTER", "FILTER": "IVCFILTER",
    "KNEE": "LOWEREXT", "ANKLE": "LOWEREXT", "FOOT": "LOWEREXT", "LEG": "LOWEREXT", "TIBIA": "LOWEREXT",
    "FEMUR": "LOWEREXT", "HIP": "LOWEREXT", "WRIST": "UPPEREXT", "ELBOW": "UPPEREXT", "SHOULDER": "UPPEREXT",
    "HAND": "UPPEREXT", "HUMERUS": "UPPEREXT", "ARM": "UPPEREXT",
}

_NOISE = {"CT", "ROUTINE", "ADULT", "PEDS", "STD", "STANDARD", "PROTOCOL", "SPIRAL", "HELICAL", "SEQ", "SEQUENTIAL",
          "AXIAL", "SCAN", "EXAM", "STUDY", "AND", "OF", "THE", "TO", "FOR", "DE", "SERIES", "XR", "XA", "RF", "DX",
          "FLUORO", "FLUOROSCOPY", "PROCEDURE", "DIAGNOSTIC", "DIAG", "LEFT", "RIGHT", "LT", "RT", "BILATERAL", "BI",
          "STAGED", "MRN", "PHASE", "ONLY"}

REGION_WORDS = {"HEAD", "NECK", "CHEST", "ABDOMEN", "PELVIS", "SINUS", "FACE", "ORBIT", "TEMPORAL", "CSPINE",
                "TSPINE", "LSPINE", "LOWEREXT", "UPPEREXT", "LIVER", "AORTA", "CARDIAC"}
CONTRAST_WORDS = {"WITHOUT": "without", "WITH": "with", "WITH_WITHOUT": "with_without"}
TAG_WORDS = {"CTA", "PERFUSION", "CORONARY", "CALCIUMSCORE", "LUNGSCREEN", "PE", "HRCT", "STONE", "UROGRAM",
             "COLONOGRAPHY", "ENTEROGRAPHY", "TRAUMA", "PCI", "CTO", "STENT", "ANGIOPLASTY", "TAVR", "ABLATION",
             "PACEMAKER", "EMBOLIZATION", "CHEMOEMBOLIZATION", "RADIOEMBOLIZATION", "THROMBECTOMY", "TIPS", "UFE",
             "EVAR", "PERIPHERAL", "VERTEBROPLASTY", "ERCP", "UGI", "SWALLOW", "NEPHROSTOMY", "BILIARY", "PORT",
             "IVCFILTER", "ANGIOGRAPHY"}


# Exam types that imply anatomy or a broader exam type (so "PCI" alone still lands on the coronary group)
IMPLIES = {
    "PCI": {"CORONARY"}, "CTO": {"PCI", "CORONARY"}, "CORONARY": {"CARDIAC"}, "TAVR": {"CARDIAC"},
    "ABLATION": {"CARDIAC"}, "PACEMAKER": {"CARDIAC"}, "TIPS": {"LIVER"},
    "CHEMOEMBOLIZATION": {"LIVER", "EMBOLIZATION"}, "RADIOEMBOLIZATION": {"LIVER", "EMBOLIZATION"},
    "UFE": {"PELVIS", "EMBOLIZATION"}, "EVAR": {"AORTA"}, "ERCP": {"ABDOMEN"}, "UGI": {"ABDOMEN"},
    "NEPHROSTOMY": {"ABDOMEN"}, "BILIARY": {"LIVER"}, "PORT": {"CHEST"}, "IVCFILTER": {"ABDOMEN"},
    "SWALLOW": {"NECK", "CHEST"}, "PERIPHERAL": {"LOWEREXT"}, "THROMBECTOMY": {"HEAD"}, "PE": {"CHEST"},
    "LUNGSCREEN": {"CHEST"}, "CALCIUMSCORE": {"CARDIAC"}, "HRCT": {"CHEST"}, "STONE": {"ABDOMEN", "PELVIS"},
    "UROGRAM": {"ABDOMEN", "PELVIS"}, "COLONOGRAPHY": {"ABDOMEN", "PELVIS"}, "ENTEROGRAPHY": {"ABDOMEN", "PELVIS"},
    "PERFUSION": {"HEAD"},
}


def normalize(raw: str | None) -> str:
    if not raw:
        return ""
    s = raw.upper()
    s = re.sub(r"\(.*?\)", " ", s)  # "(Adult)", "(1.0)"
    s = s.replace("^", " ").replace("_", " ")
    s = re.sub(r"[\\,;:.\[\]{}|#*\"']", " ", s)
    for pat, rep in _PHRASES:
        s = re.sub(pat, rep, s)
    s = s.replace("/", " ").replace("-", " ").replace("+", " ").replace("&", " ")
    words: list[str] = []
    for w in s.split():
        if re.fullmatch(r"\d+(\.\d+)?(MM|CM|KV|MAS)?", w) or w in _NOISE:
            continue
        expanded = _ABBREV.get(w, w)
        for e in expanded.split():
            if e not in words:
                words.append(e)
    # "CONTRAST" on its own means with contrast; next to WITH/WITHOUT it's just a word
    if "CONTRAST" in words:
        words.remove("CONTRAST")
        if not {"WITH", "WITHOUT", "WITH_WITHOUT"} & set(words):
            words.append("WITH")
    # WITH + WITHOUT anywhere => with and without
    if "WITH" in words and "WITHOUT" in words:
        words = [w for w in words if w not in ("WITH", "WITHOUT")] + ["WITH_WITHOUT"]
    # Word order carries no meaning ("PERFUSION BRAIN" == "BRAIN PERFUSION"): sort so variants share one key
    return " ".join(sorted(words))


def features(norm: str) -> tuple[set[str], str | None, set[str]]:
    words = set(norm.split())
    for _ in range(2):  # apply implications (two levels: CTO -> PCI -> CORONARY -> CARDIAC)
        for w in list(words):
            words |= IMPLIES.get(w, set())
    regions = words & REGION_WORDS
    tags = words & TAG_WORDS
    contrast = None
    for w, c in CONTRAST_WORDS.items():
        if w in words:
            contrast = c
    if "CTA" in tags and contrast is None:
        contrast = "with"
    return regions, contrast, tags


def _jaccard(a: set, b: set) -> float:
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b) if (a | b) else 0.0


def score(norm: str, std: StandardProtocol) -> float:
    if not norm:
        return 0.0
    if norm in {normalize(x) for x in (std.synonyms or [])} or norm == normalize(std.name):
        return 1.0
    r, c, t = features(norm)
    sr, sc, st = set(std.regions or []), std.contrast, set(std.tags or [])
    region_s = 0.4 if (sr and not r) else _jaccard(r, sr)
    tag_s = (2 * len(t & st) / (len(t) + len(st))) if (t or st) else 1.0
    if sc is None:
        contrast_s, wc = 1.0, 0.0
    else:
        contrast_s, wc = (0.5 if c is None else (1.0 if c == sc else 0.0)), 0.2
    # Exam-type tags define fluoro procedures and special CT exams; regions + contrast define routine CT
    wt = 0.45 if (st or t) else 0.0
    wr = 1.0 - wt - wc
    feat = (wr * region_s + wt * tag_s + wc * contrast_s)
    text = difflib.SequenceMatcher(None, norm, normalize(std.name)).ratio()
    result = round(0.9 * feat + 0.1 * text, 3)
    if sc is not None and c is None:
        # Contrast not stated in the name: never auto-assign a contrast-specific group; ask a person
        result = min(result, AUTO_THRESHOLD - 0.01)
    return result


def best_match(db: Session, modality: str, norm: str) -> tuple[StandardProtocol | None, float]:
    best, best_s = None, 0.0
    for std in db.scalars(select(StandardProtocol).where(StandardProtocol.modality == modality,
                                                          StandardProtocol.active.is_(True))):
        sc = score(norm, std)
        if sc > best_s:
            best, best_s = std, sc
    return best, best_s


# --------------------------------------------------------------------------- study assignment


def raw_name_for(study: Study) -> str | None:
    if study.study_description:
        return study.study_description
    if study.procedure_name:
        return study.procedure_name
    for e in study.events:
        p = (e.protocol or "").strip()
        if p and not re.search(r"topogram|scout|localizer|surview|scanogram|monitor", p, re.I):
            return p
    return None


def _apply_match(db: Session, m: ProtocolMapping) -> None:
    if m.status in ("approved", "ignored"):
        return
    std, sc = best_match(db, m.modality, m.normalized)
    m.confidence = sc
    if std is not None and sc >= AUTO_THRESHOLD:
        m.standard_protocol_id, m.status = std.id, "auto"
    elif std is not None and sc >= SUGGEST_THRESHOLD:
        m.standard_protocol_id, m.status = std.id, "suggested"
    else:
        m.standard_protocol_id, m.status = None, "unmapped"


def assign_protocol(db: Session, study: Study) -> ProtocolMapping | None:
    raw = raw_name_for(study)
    norm = normalize(raw)
    if not norm:
        return None
    mod = "CT" if study.modality == "CT" else "XA"
    m = db.scalar(select(ProtocolMapping).where(ProtocolMapping.modality == mod, ProtocolMapping.normalized == norm))
    if m is None:
        m = ProtocolMapping(modality=mod, normalized=norm, variants=[], devices=[], study_count=0)
        db.add(m)
        db.flush()
        _apply_match(db, m)
    if raw and raw not in (m.variants or []):
        m.variants = (list(m.variants or []) + [raw])[-25:]
    dev = study.device.label if study.device else None
    if dev and dev not in (m.devices or []):
        m.devices = list(m.devices or []) + [dev]
    if study.protocol_mapping_id != m.id:
        m.study_count = (m.study_count or 0) + 1
    m.last_seen = datetime.now().replace(microsecond=0)
    study.protocol_mapping_id = m.id
    study.protocol_mapping = m
    return m


def rematch_all(db: Session) -> int:
    """Re-score every mapping that a person hasn't approved or ignored (after adding standard protocols)."""
    n = 0
    for m in db.scalars(select(ProtocolMapping).where(ProtocolMapping.status.notin_(("approved", "ignored")))):
        before = (m.standard_protocol_id, m.status)
        _apply_match(db, m)
        n += (m.standard_protocol_id, m.status) != before
    return n


def assign_all(db: Session) -> int:
    n = 0
    for st in db.scalars(select(Study).where(Study.protocol_mapping_id.is_(None))):
        if assign_protocol(db, st):
            n += 1
    return n


# --------------------------------------------------------------------------- standard list


def _p(mod, name, regions=(), contrast=None, tags=(), synonyms=(), **drl):
    return dict(modality=mod, name=name, regions=list(regions), contrast=contrast, tags=list(tags),
                synonyms=list(synonyms), **drl)


ACR = "ACR CT Accreditation reference value (adult, CTDIvol)"

# Names follow common ACR Dose Index Registry / RadLex Playbook exam naming. Add codes (e.g. RPIDs) in the UI.
DEFAULT_STANDARD_PROTOCOLS = [
    _p("CT", "CT Head without contrast", ["HEAD"], "without", drl_ctdivol_mgy=75, drl_source=ACR),
    _p("CT", "CT Head with contrast", ["HEAD"], "with"),
    _p("CT", "CT Head without and with contrast", ["HEAD"], "with_without"),
    _p("CT", "CT Brain perfusion", ["HEAD"], None, ["PERFUSION"]),
    _p("CT", "CTA Head", ["HEAD"], "with", ["CTA"]),
    _p("CT", "CTA Neck", ["NECK"], "with", ["CTA"]),
    _p("CT", "CTA Head and Neck", ["HEAD", "NECK"], "with", ["CTA"]),
    _p("CT", "CT Sinuses without contrast", ["SINUS"], "without"),
    _p("CT", "CT Facial bones without contrast", ["FACE"], "without"),
    _p("CT", "CT Orbits", ["ORBIT"], None),
    _p("CT", "CT Temporal bones", ["TEMPORAL"], None),
    _p("CT", "CT Neck with contrast", ["NECK"], "with"),
    _p("CT", "CT Neck without contrast", ["NECK"], "without"),
    _p("CT", "CT Cervical spine without contrast", ["CSPINE"], "without"),
    _p("CT", "CT Thoracic spine without contrast", ["TSPINE"], "without"),
    _p("CT", "CT Lumbar spine without contrast", ["LSPINE"], "without"),
    _p("CT", "CT Chest without contrast", ["CHEST"], "without"),
    _p("CT", "CT Chest with contrast", ["CHEST"], "with"),
    _p("CT", "CT Chest high resolution (HRCT)", ["CHEST"], None, ["HRCT"]),
    _p("CT", "CT Chest low-dose lung cancer screening", ["CHEST"], None, ["LUNGSCREEN"]),
    _p("CT", "CTA Chest pulmonary embolism", ["CHEST"], "with", ["CTA", "PE"], synonyms=["PE"]),
    _p("CT", "CT Abdomen and pelvis without contrast", ["ABDOMEN", "PELVIS"], "without", drl_ctdivol_mgy=25,
       drl_source=ACR),
    _p("CT", "CT Abdomen and pelvis with contrast", ["ABDOMEN", "PELVIS"], "with", drl_ctdivol_mgy=25,
       drl_source=ACR),
    _p("CT", "CT Abdomen and pelvis without and with contrast", ["ABDOMEN", "PELVIS"], "with_without"),
    _p("CT", "CT Abdomen without contrast", ["ABDOMEN"], "without"),
    _p("CT", "CT Abdomen with contrast", ["ABDOMEN"], "with"),
    _p("CT", "CT Pelvis without contrast", ["PELVIS"], "without"),
    _p("CT", "CT Pelvis with contrast", ["PELVIS"], "with"),
    _p("CT", "CT Renal stone (abdomen and pelvis, low dose)", ["ABDOMEN", "PELVIS"], None, ["STONE"]),
    _p("CT", "CT Urogram", ["ABDOMEN", "PELVIS"], "with_without", ["UROGRAM"]),
    _p("CT", "CT Chest, abdomen and pelvis with contrast", ["CHEST", "ABDOMEN", "PELVIS"], "with"),
    _p("CT", "CT Chest, abdomen and pelvis without contrast", ["CHEST", "ABDOMEN", "PELVIS"], "without"),
    _p("CT", "CTA Chest, abdomen and pelvis (aorta)", ["CHEST", "ABDOMEN", "PELVIS", "AORTA"], "with", ["CTA"]),
    _p("CT", "CT Cardiac calcium score", ["CARDIAC"], None, ["CALCIUMSCORE"]),
    _p("CT", "CTA Coronary arteries", ["CARDIAC"], "with", ["CTA", "CORONARY"]),
    _p("CT", "CT Colonography", ["ABDOMEN", "PELVIS"], None, ["COLONOGRAPHY"]),
    _p("CT", "CT Enterography", ["ABDOMEN", "PELVIS"], "with", ["ENTEROGRAPHY"]),
    _p("CT", "CT Trauma whole body", ["HEAD", "NECK", "CHEST", "ABDOMEN", "PELVIS"], None, ["TRAUMA"]),
    _p("CT", "CT Lower extremity", ["LOWEREXT"], None),
    _p("CT", "CT Upper extremity", ["UPPEREXT"], None),
    # Fluoroscopy / interventional
    _p("XA", "Coronary angiography (diagnostic)", ["CARDIAC"], None, ["CORONARY"], ["Left heart cath"]),
    _p("XA", "Percutaneous coronary intervention (PCI)", ["CARDIAC"], None, ["CORONARY", "PCI"]),
    _p("XA", "Chronic total occlusion PCI", ["CARDIAC"], None, ["CORONARY", "PCI", "CTO"]),
    _p("XA", "Transcatheter aortic valve replacement (TAVR)", ["CARDIAC"], None, ["TAVR"]),
    _p("XA", "Electrophysiology study / ablation", ["CARDIAC"], None, ["ABLATION"]),
    _p("XA", "Pacemaker / ICD implant", ["CARDIAC"], None, ["PACEMAKER"]),
    _p("XA", "Cerebral angiography (diagnostic)", ["HEAD"], None, ["ANGIOGRAPHY"]),
    _p("XA", "Neuro embolization (aneurysm / AVM)", ["HEAD"], None, ["EMBOLIZATION"]),
    _p("XA", "Stroke thrombectomy", ["HEAD"], None, ["THROMBECTOMY"]),
    _p("XA", "TIPS creation", ["LIVER"], None, ["TIPS"]),
    _p("XA", "Hepatic chemoembolization (TACE)", ["LIVER"], None, ["CHEMOEMBOLIZATION", "EMBOLIZATION"]),
    _p("XA", "Hepatic radioembolization (Y-90)", ["LIVER"], None, ["RADIOEMBOLIZATION", "EMBOLIZATION"]),
    _p("XA", "Uterine fibroid embolization", ["PELVIS"], None, ["UFE", "EMBOLIZATION"]),
    _p("XA", "Endovascular aneurysm repair (EVAR)", ["AORTA"], None, ["EVAR"]),
    _p("XA", "Peripheral angiography / intervention", ["LOWEREXT"], None, ["PERIPHERAL"]),
    _p("XA", "Vertebroplasty / kyphoplasty", [], None, ["VERTEBROPLASTY"]),
    _p("XA", "ERCP", ["ABDOMEN"], None, ["ERCP"]),
    _p("XA", "Barium swallow / esophagram", ["NECK", "CHEST"], None, ["SWALLOW"]),
    _p("XA", "Upper GI series", ["ABDOMEN"], None, ["UGI"]),
    _p("XA", "Nephrostomy", ["ABDOMEN"], None, ["NEPHROSTOMY"]),
    _p("XA", "Biliary drainage / PTC", ["LIVER"], None, ["BILIARY"]),
    _p("XA", "Port / central line placement", ["CHEST"], None, ["PORT"]),
    _p("XA", "IVC filter placement / retrieval", ["ABDOMEN"], None, ["IVCFILTER"]),
]


# Leapfrog Hospital Survey / NQF 2820 pediatric CT dose measure exam groups (routine head, routine abdomen-pelvis)
REGISTRY_GROUPS = {
    "CT Head without contrast": "head",
    "CT Head with contrast": "head",
    "CT Head without and with contrast": "head",
    "CT Abdomen and pelvis without contrast": "abdomen_pelvis",
    "CT Abdomen and pelvis with contrast": "abdomen_pelvis",
    "CT Abdomen and pelvis without and with contrast": "abdomen_pelvis",
}
for _spec in DEFAULT_STANDARD_PROTOCOLS:
    if _spec["name"] in REGISTRY_GROUPS:
        _spec["registry_group"] = REGISTRY_GROUPS[_spec["name"]]


def seed_standard_protocols(db: Session) -> int:
    existing = {(p.modality, p.name): p for p in db.scalars(select(StandardProtocol))}
    n = 0
    for spec in DEFAULT_STANDARD_PROTOCOLS:
        if (spec["modality"], spec["name"]) in existing:
            sp = existing[(spec["modality"], spec["name"])]
            if sp.registry_group is None and spec.get("registry_group"):
                sp.registry_group = spec["registry_group"]  # upgrade of a pre-v0.3 database
            continue
        db.add(StandardProtocol(**spec))
        n += 1
    db.flush()
    return n
