"""CT protocol change workflow (v0.14): propose → predict → approve → implement → compare automatically.

1. Propose: pick the scanner and standard exam, describe the change, and set the simulator inputs (kVp, mAs,
   modulation strength, scan length). The baseline is the exam's recent practice on that scanner: medians of the
   last 90 days (CTDIvol of the main series, patient diameter, kVp, noise), or typical values if there are none.
2. Predict: the simulator (approximate model, see simulator.py) gives the expected change in CTDIvol, DLP, SSDE,
   effective dose and noise.
3. Approve: a physicist or admin approves or rejects with a comment. Approving your own proposal is allowed for
   one-physicist sites but is recorded as a self-approval. A radiologist's agreement can be recorded by name.
4. Implement: give the date the change went live on the scanner. This adds an entry to the protocol change log,
   which shows as a marker on the drift and trend charts.
5. Compare: DoseTrack compares the exams in the window before and after that date (default 28 days each, size-
   normalised CTDIvol, CTDIvol, DLP, SSDE and noise: medians, % change and a Mann-Whitney U test) and sets the
   proposal to verified once the after-window is complete with at least the minimum number of exams.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import asdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from . import simulator as SIM
from .models import ProtocolChange, ProtocolMapping, ProtocolProposal, StandardProtocol, Study

STATUSES = ("draft", "submitted", "approved", "rejected", "implemented", "verified", "withdrawn")
STATUS_LABELS = {"draft": "Draft", "submitted": "Waiting for approval", "approved": "Approved, not yet live",
                 "rejected": "Rejected", "implemented": "Live, collecting exams", "verified": "Verified",
                 "withdrawn": "Withdrawn"}
COMPARE = [  # key, label, unit, getter
    ("ctdivol_norm", "CTDIvol at reference size", "mGy", None),
    ("ctdivol", "CTDIvol (highest series)", "mGy", lambda s: s.ctdivol_max_mgy),
    ("dlp", "DLP", "mGy·cm", lambda s: s.dlp_total_mgycm),
    ("ssde", "SSDE (highest series)", "mGy", lambda s: s.ssde_max_mgy),
    ("noise", "Global noise", "HU", lambda s: s.global_noise_hu),
]
PRED_KEY = {"ctdivol": "ctdivol_mgy", "ctdivol_norm": "ctdivol_mgy", "dlp": "dlp_mgycm", "ssde": "ssde_mgy",
            "noise": "noise_hu"}


def _log(p: ProtocolProposal, who: str, what: str) -> None:
    p.log = list(p.log or []) + [{"at": datetime.now().strftime("%Y-%m-%d %H:%M"), "by": who, "what": what}]


def region_for(sp: StandardProtocol | None) -> str:
    regs = {r.upper() for r in ((sp.regions if sp else None) or [])}
    if regs & {"HEAD", "SINUS", "FACE", "ORBIT", "TEMPORAL", "BRAIN"}:
        return "head"
    chest, abd = "CHEST" in regs, bool(regs & {"ABDOMEN", "PELVIS"})
    if chest and abd:
        return "cap"
    if chest:
        return "chest"
    return "abdpel"


def _studies(db: Session, device_id: int | None, sp_id: int | None, t0: datetime, t1: datetime) -> list[Study]:
    q = (select(Study).options(joinedload(Study.events),
                               joinedload(Study.protocol_mapping).joinedload(ProtocolMapping.standard_protocol))
         .where(Study.modality == "CT", Study.study_datetime >= t0, Study.study_datetime < t1))
    if device_id:
        q = q.where(Study.device_id == device_id)
    if sp_id:
        q = q.where(Study.protocol_mapping_id.in_(select(ProtocolMapping.id).where(
            ProtocolMapping.standard_protocol_id == sp_id, ProtocolMapping.status.in_(("approved", "auto")))))
    return list(db.scalars(q).unique())


def baseline_for(db: Session, device_id: int | None, sp_id: int | None, days: int = 90) -> SIM.Baseline:
    sp = db.get(StandardProtocol, sp_id) if sp_id else None
    region = region_for(sp)
    now = datetime.now()
    ss = [s for s in _studies(db, device_id, sp_id, now - timedelta(days=days), now) if (s.patient_age_years or 30) >= 18]
    base = SIM.typical(region)
    if sp and sp.cms_category:
        base.cms_category = sp.cms_category
    mains = []
    for s in ss:
        b = SIM.from_study(s)
        if b:
            mains.append(b)
    if len(mains) >= 3:
        med = statistics.median
        base = SIM.Baseline(region=region, ctdivol_mgy=round(med(b.ctdivol_mgy for b in mains), 2),
                            kvp=round(med(b.kvp for b in mains)), length_cm=round(med(b.length_cm for b in mains), 1),
                            diameter_cm=round(med(b.diameter_cm for b in mains), 1),
                            noise_hu=(round(med(x), 1) if (x := [b.noise_hu for b in mains if b.noise_hu]) else None),
                            age=round(med(b.age for b in mains)), sex="F",
                            cms_category=(sp.cms_category if sp and sp.cms_category else base.cms_category),
                            source=f"median of {len(mains)} adult exams in the last {days} days",
                            notes=[] if len(mains) >= 10 else ["Fewer than 10 recent exams: baseline is uncertain."])
    return base


def predict(base: SIM.Baseline, sc: SIM.Scenario) -> dict:
    r = SIM.evaluate(base, sc)
    keep = ("ctdivol_mgy", "dlp_mgycm", "ssde_mgy", "e_dlp_msv", "e_icrp103_msv", "noise_hu", "cms_status")
    return {"before": {k: r["baseline"].get(k) for k in keep}, "after": {k: r["scenario"].get(k) for k in keep},
            "change_pct": r["changes"]}


def create_or_update(db: Session, p: ProtocolProposal | None, form, username: str) -> ProtocolProposal:
    title = (form.get("title") or "").strip()[:200]
    if not title:
        raise ValueError("Give the proposal a short title")
    dev = int(form["device_id"]) if str(form.get("device_id") or "").isdigit() else None
    sp = int(form["standard_protocol_id"]) if str(form.get("standard_protocol_id") or "").isdigit() else None
    if not sp:
        raise ValueError("Choose the standard exam the change is for")
    if p is None:
        p = ProtocolProposal(proposed_by=username, status="draft", log=[], approvals=[])
        db.add(p)
        _log(p, username, "created")
    elif p.status not in ("draft", "rejected"):
        raise ValueError("Only a draft or rejected proposal can be edited")
    p.title, p.device_id, p.standard_protocol_id = title, dev, sp
    p.rationale = (form.get("rationale") or "").strip()[:4000] or None
    p.change_text = (form.get("change_text") or "").strip()[:4000] or None
    try:
        p.window_days = min(max(int(form.get("window_days") or 28), 7), 180)
        p.min_after = min(max(int(form.get("min_after") or 10), 3), 500)
    except ValueError:
        raise ValueError("Window and minimum exams must be whole numbers")
    base = baseline_for(db, dev, sp)
    sc = SIM.parse(form, base)
    sc.region = base.region  # a protocol change stays within its exam
    p.baseline, p.scenario = asdict(base), asdict(sc)
    p.predicted = predict(base, sc)
    if p.status == "rejected":
        p.status = "draft"
    _log(p, username, "saved")
    db.flush()
    return p


def submit(p: ProtocolProposal, username: str) -> None:
    if p.status != "draft":
        raise ValueError("Only a draft can be sent for approval")
    p.status = "submitted"
    _log(p, username, "sent for approval")


def decide(p: ProtocolProposal, username: str, role: str, decision: str, comment: str,
           radiologist: str = "") -> None:
    if p.status != "submitted":
        raise ValueError("This proposal is not waiting for approval")
    if decision not in ("approve", "reject"):
        raise ValueError("Unknown decision")
    if decision == "reject" and not comment.strip():
        raise ValueError("Say why the proposal is rejected")
    entry = {"by": username, "role": role, "at": datetime.now().strftime("%Y-%m-%d %H:%M"), "decision": decision,
             "comment": comment.strip()[:2000], "self": username == p.proposed_by,
             "radiologist": radiologist.strip()[:200] or None}
    p.approvals = list(p.approvals or []) + [entry]
    p.status = "approved" if decision == "approve" else "rejected"
    _log(p, username, ("approved" + (" (self-approval)" if entry["self"] else "")) if decision == "approve"
         else "rejected")


def implement(db: Session, p: ProtocolProposal, username: str, on: date) -> ProtocolChange:
    if p.status != "approved":
        raise ValueError("Only an approved proposal can be marked live")
    if on > date.today():
        raise ValueError("The go-live date can't be in the future")
    ch = ProtocolChange(changed_on=on, device_id=p.device_id, standard_protocol_id=p.standard_protocol_id,
                        kind="parameter change", description=f"{p.title}: {p.change_text or ''}".strip(": "),
                        reason=p.rationale, status="done", created_by=username,
                        expected_effect=_expected_text(p))
    db.add(ch)
    db.flush()
    p.change_id, p.implemented_on, p.implemented_by, p.status = ch.id, on, username, "implemented"
    _log(p, username, f"marked live on {on:%Y-%m-%d}")
    compare(db, p)
    return ch


def _expected_text(p: ProtocolProposal) -> str:
    c = (p.predicted or {}).get("change_pct", {})
    bits = [f"CTDIvol {c['ctdivol_mgy']:+d} %" if c.get("ctdivol_mgy") is not None else None,
            f"noise {c['noise_hu']:+d} %" if c.get("noise_hu") is not None else None]
    return ("Predicted " + ", ".join(b for b in bits if b))[:255] if any(bits) else "Predicted change not available"


# ----------------------------------------------------------------------------- statistics


def mann_whitney_p(a: list[float], b: list[float]) -> float | None:
    """Two-sided p-value of the Mann-Whitney U test, normal approximation with tie correction."""
    n1, n2 = len(a), len(b)
    if n1 < 3 or n2 < 3:
        return None
    allv = sorted([(v, 0) for v in a] + [(v, 1) for v in b])
    ranks = [0.0] * len(allv)
    i, ties = 0, 0.0
    while i < len(allv):
        j = i
        while j + 1 < len(allv) and allv[j + 1][0] == allv[i][0]:
            j += 1
        r = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[k] = r
        t = j - i + 1
        ties += t ** 3 - t
        i = j + 1
    r1 = sum(r for r, (_, g) in zip(ranks, allv) if g == 0)
    u1 = r1 - n1 * (n1 + 1) / 2
    n = n1 + n2
    mu = n1 * n2 / 2
    var = n1 * n2 / 12 * ((n + 1) - ties / (n * (n - 1)))
    if var <= 0:
        return 1.0
    z = (abs(u1 - mu) - 0.5) / math.sqrt(var)
    return max(0.0, min(1.0, math.erfc(z / math.sqrt(2))))


def compare(db: Session, p: ProtocolProposal, today: date | None = None) -> dict | None:
    if not p.implemented_on:
        return None
    from .fleet import _ctdi_norm

    today = today or date.today()
    on = datetime.combine(p.implemented_on, datetime.min.time())
    w = timedelta(days=p.window_days or 28)
    before = [s for s in _studies(db, p.device_id, p.standard_protocol_id, on - w, on) if (s.patient_age_years or 30) >= 18]
    after = [s for s in _studies(db, p.device_id, p.standard_protocol_id, on, min(on + w, datetime.now() + timedelta(days=1)))
             if (s.patient_age_years or 30) >= 18]
    rows = []
    pred = (p.predicted or {}).get("change_pct", {})
    for key, label, unit, get in COMPARE:
        g = _ctdi_norm if key == "ctdivol_norm" else get
        pa = [(s, v) for s in before if (v := g(s)) is not None]
        pb = [(s, v) for s in after if (v := g(s)) is not None]
        a, b = [v for _, v in pa], [v for _, v in pb]
        pts = [[round((s.study_datetime - on).total_seconds() / 86400, 2), round(v, 2), s.id] for s, v in pa + pb]
        ma = statistics.median(a) if a else None
        mb = statistics.median(b) if b else None
        ch = round((mb / ma - 1) * 100, 1) if (ma and mb is not None) else None
        pr = pred.get(PRED_KEY[key])
        verdict = None
        if ch is not None and pr is not None:
            if abs(ch - pr) <= 10:
                verdict = "as predicted"
            elif ch * pr < 0 and abs(ch) > 5:
                verdict = "opposite to predicted"
            else:
                verdict = "larger than predicted" if abs(ch) > abs(pr) else "smaller than predicted"
        rows.append({"key": key, "label": label, "unit": unit, "n_before": len(a), "n_after": len(b),
                     "median_before": round(ma, 2) if ma is not None else None,
                     "median_after": round(mb, 2) if mb is not None else None, "change_pct": ch,
                     "predicted_pct": pr, "p": (round(pv, 4) if (pv := mann_whitney_p(a, b)) is not None else None),
                     "verdict": verdict, "points": pts[:1000]})
    complete = today >= p.implemented_on + w
    res = {"rows": rows, "n_before": len(before), "n_after": len(after), "window_days": p.window_days,
           "complete": complete, "enough": len(after) >= (p.min_after or 10),
           "after_until": min(p.implemented_on + w, today).isoformat()}
    p.comparison, p.compared_at = res, datetime.now().replace(microsecond=0)
    if p.status == "implemented" and complete and res["enough"]:
        p.status = "verified"
        _log(p, "DoseTrack", f"verified automatically ({len(before)} exams before, {len(after)} after)")
        if p.change_id:
            ch = db.get(ProtocolChange, p.change_id)
            if ch:
                ch.status = "verified"
    return res


def refresh_all(db: Session) -> int:
    n = 0
    for p in db.scalars(select(ProtocolProposal).where(ProtocolProposal.status == "implemented")):
        compare(db, p)
        n += 1
    return n
