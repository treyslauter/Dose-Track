"""Skin dose follow-up template (v0.14).

For a fluoroscopy alert that needs follow-up, DoseTrack pre-fills a follow-up record from the exam: peak skin dose,
Ka,r, the skin area of the peak, the expected effects for that dose band and a dated plan. The physicist logs
contact attempts and findings and closes it. Closing it marks the alert's follow-up as completed.

The plan follows the SIR/NCI-style practice used in the default letters (Balter et al. 2010; Stecker et al. 2009):
  * all: tell the patient and the operating physician (within 1 day), phone check for skin changes at 2–4 weeks
  * peak skin dose 5 Gy or more: second phone check at about 3 months
  * 10 Gy or more: physician skin exam at 2–4 weeks and a late check at 10–12 months
  * 15 Gy or more: physicist dose reconstruction within 2 days and a report to risk management as a possible
    sentinel event (The Joint Commission: more than 15 Gy to a single field)
The plan items are suggestions and can be ticked off or noted as not needed.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .letters import skin_band
from .models import Alert, SkinDoseMap, SkinFollowup

FINDINGS = {"none": "No skin changes", "erythema": "Erythema", "epilation": "Hair loss (epilation)",
            "desquamation": "Desquamation", "ulceration": "Ulceration / necrosis", "unreachable": "Could not reach patient"}
METHODS = ("phone", "clinic visit", "letter", "patient portal", "physician report")


def plan_for(psd: float | None, kar: float | None, start: date) -> list[dict]:
    d = psd if psd is not None else (kar * 0.6 if kar else 0)  # no map: rough PSD from Ka,r (typical ratio)
    items = [(1, "Tell the patient and the operating physician about the dose and what to look for"),
             (28, "Phone the patient: any skin changes where the beam entered? (2–4 weeks)")]
    if d >= 5:
        items.append((90, "Second phone check for late or slow-healing changes (about 3 months)"))
    if d >= 10:
        items.append((28, "Physician skin exam of the irradiated area (2–4 weeks)"))
        items.append((330, "Late check for skin atrophy or induration (10–12 months)"))
    if d >= 15:
        items.insert(0, (2, "Physicist dose reconstruction and review of the skin dose map"))
        items.insert(1, (1, "Report to risk management as a possible sentinel event (TJC: > 15 Gy, single field)"))
    return sorted(({"due": (start + timedelta(days=n)).isoformat(), "what": w, "done": None} for n, w in items),
                  key=lambda x: x["due"])


def start(session: Session, a: Alert, username: str) -> SkinFollowup:
    f = session.scalars(select(SkinFollowup).where(SkinFollowup.alert_id == a.id)).first()
    if f:
        return f
    st = a.study
    m = session.scalars(select(SkinDoseMap).where(SkinDoseMap.study_id == st.id)).first()
    band = skin_band(st.psd_gy)
    f = SkinFollowup(alert_id=a.id, study_id=st.id, patient_id=st.patient_id, psd_gy=st.psd_gy,
                     kar_gy=st.rp_dose_total_gy, site=(m.peak_location if m else None),
                     band=band["label"] if band else None, physician_notified=st.performing_physician,
                     plan=plan_for(st.psd_gy, st.rp_dose_total_gy, st.study_datetime.date()), contacts=[],
                     created_by=username)
    session.add(f)
    session.flush()
    return f


def next_due(f: SkinFollowup) -> date | None:
    due = [date.fromisoformat(p["due"]) for p in (f.plan or []) if not p.get("done")]
    return min(due) if due else None


def update(f: SkinFollowup, form, username: str) -> str | None:
    """Apply the follow-up form. Returns an error message, or None."""
    now = datetime.now().replace(microsecond=0)
    plan = [dict(p) for p in (f.plan or [])]
    for i, p in enumerate(plan):
        want = form.get(f"done_{i}")
        if want and not p.get("done"):
            p["done"] = f"{now:%Y-%m-%d} {username}" + (" (not needed)" if want == "na" else "")
        elif not want and p.get("done"):
            p["done"] = None
    f.plan = plan
    method = (form.get("contact_method") or "").strip()
    if method:
        if method not in METHODS:
            return "Unknown contact method"
        f.contacts = list(f.contacts or []) + [{"at": f"{now:%Y-%m-%d %H:%M}", "by": username, "method": method,
                                                "result": (form.get("contact_result") or "").strip()[:200],
                                                "note": (form.get("contact_note") or "").strip()[:1000]}]
    finding = form.get("finding") or ""
    if finding:
        if finding not in FINDINGS:
            return "Unknown finding"
        f.finding = finding
    if form.get("physician_notified") is not None:
        f.physician_notified = (form.get("physician_notified") or "").strip()[:200] or None
    if form.get("notes") is not None:
        f.notes = (form.get("notes") or "").strip()[:4000] or None
    if form.get("complete"):
        open_items = [p for p in plan if not p.get("done")]
        if open_items:
            return "Tick or mark 'not needed' for every plan item before completing the follow-up"
        if not f.finding:
            return "Record the finding before completing the follow-up"
        f.status, f.completed_by, f.completed_at = "complete", username, now
        f.alert.followup_completed = True
    elif form.get("reopen"):
        f.status, f.completed_by, f.completed_at = "open", None, None
        f.alert.followup_completed = False
    return None
