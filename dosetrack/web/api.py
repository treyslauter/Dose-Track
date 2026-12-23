"""JSON REST API (/api/v1). Authenticate with a session cookie or 'Authorization: Bearer <api key>'."""

from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import __version__
from ..alerts import METRICS
from ..auth import audit
from ..ingest import ingest_bytes
from ..models import Alert, AlertRule, IrradiationEvent, Patient, Study, User
from ..queries import dashboard_stats, patient_history, study_query
from .deps import api_user, get_db, require_api

router = APIRouter(prefix="/api/v1", tags=["api"])


class EventOut(BaseModel):
    model_config = {"from_attributes": True}
    event_uid: str
    datetime_started: datetime | None
    event_type: str | None
    protocol: str | None
    target_region: str | None
    acquisition_plane: str | None
    kvp: float | None
    tube_current_ma: float | None
    dap_gycm2: float | None
    rp_dose_gy: float | None
    primary_angle_deg: float | None
    secondary_angle_deg: float | None
    pulse_rate: float | None
    irradiation_duration_s: float | None
    ctdivol_mgy: float | None
    dlp_mgycm: float | None
    phantom: str | None
    ssde_mgy: float | None
    scanning_length_mm: float | None
    pitch: float | None


class StudyOut(BaseModel):
    model_config = {"from_attributes": True}
    id: int
    study_instance_uid: str
    accession_number: str | None
    study_datetime: datetime
    study_description: str | None
    modality: str
    patient_id: str
    patient_name: str | None
    patient_age_years: float | None
    device: str
    rp_dose_total_gy: float | None
    dap_total_gycm2: float | None
    fluoro_time_s: float | None
    plane_count: int | None
    dlp_total_mgycm: float | None
    ctdivol_max_mgy: float | None
    ctdivol_sum_mgy: float | None
    effective_dose_msv: float | None
    ssde_max_mgy: float | None = None
    wed_cm: float | None = None
    wed_source: str | None = None
    psd_gy: float | None = None
    effective_dose_icrp103_msv: float | None = None
    event_count: int
    alert_count: int


class StudyDetailOut(StudyOut):
    events: list[EventOut]
    organ_doses: dict | None = None


class AlertOut(BaseModel):
    id: int
    created_at: datetime
    severity: str
    status: str
    title: str
    message: str
    metric: str
    value: float
    threshold: float
    requires_followup: bool
    followup_completed: bool
    study_id: int
    accession_number: str | None
    patient_id: str
    acknowledged_by: str | None
    notes: str | None


def _study_out(s: Study) -> dict:
    return dict(
        id=s.id, study_instance_uid=s.study_instance_uid, accession_number=s.accession_number,
        study_datetime=s.study_datetime, study_description=s.study_description, modality=s.modality,
        patient_id=s.patient.patient_id, patient_name=s.patient.name, patient_age_years=s.patient_age_years,
        device=s.device.label, rp_dose_total_gy=s.rp_dose_total_gy, dap_total_gycm2=s.dap_total_gycm2,
        fluoro_time_s=s.fluoro_time_s, plane_count=s.plane_count, dlp_total_mgycm=s.dlp_total_mgycm,
        ctdivol_max_mgy=s.ctdivol_max_mgy, ctdivol_sum_mgy=s.ctdivol_sum_mgy,
        effective_dose_msv=s.effective_dose_msv, event_count=s.event_count, alert_count=len(s.alerts),
        ssde_max_mgy=s.ssde_max_mgy, wed_cm=s.wed_cm, wed_source=s.wed_source, psd_gy=s.psd_gy,
        effective_dose_icrp103_msv=s.effective_dose_icrp103_msv,
    )


def _alert_out(a: Alert) -> dict:
    return dict(id=a.id, created_at=a.created_at, severity=a.severity, status=a.status, title=a.title,
                message=a.message, metric=a.metric, value=a.value, threshold=a.threshold,
                requires_followup=a.requires_followup, followup_completed=a.followup_completed,
                study_id=a.study_id, accession_number=a.study.accession_number,
                patient_id=a.patient.patient_id, acknowledged_by=a.acknowledged_by, notes=a.notes)


@router.get("/health")
def health(db: Session = Depends(get_db)):
    db.execute(select(1))
    return {"status": "ok", "version": __version__}


@router.get("/stats/summary")
def summary(user: User = Depends(api_user), db: Session = Depends(get_db)):
    return dashboard_stats(db)


@router.get("/studies", response_model=list[StudyOut])
def list_studies(modality: str | None = None, device_id: int | None = None, date_from: date | None = None,
                 date_to: date | None = None, q: str | None = None, alerted: bool = False, limit: int = 100,
                 offset: int = 0, user: User = Depends(api_user), db: Session = Depends(get_db)):
    stmt = study_query(db, modality=modality, device_id=device_id, date_from=date_from, date_to=date_to, q=q,
                       alerted=alerted).offset(offset).limit(min(limit, 1000))
    return [_study_out(s) for s in db.scalars(stmt).unique()]


@router.get("/studies/{study_id}", response_model=StudyDetailOut)
def get_study(study_id: int, user: User = Depends(api_user), db: Session = Depends(get_db)):
    s = db.get(Study, study_id)
    if not s:
        raise HTTPException(404)
    out = _study_out(s)
    out["events"] = [EventOut.model_validate(e) for e in s.events]
    out["organ_doses"] = s.organ_doses
    return out


@router.get("/patients/{patient_id}/dose-history")
def dose_history(patient_id: str, user: User = Depends(api_user), db: Session = Depends(get_db)):
    p = db.scalar(select(Patient).where(Patient.patient_id == patient_id))
    if not p:
        raise HTTPException(404)
    audit(db, user, "api_patient_history", patient_id)
    h = patient_history(db, p)
    return {"patient_id": p.patient_id, "name": p.name, "birth_date": p.birth_date, "sex": p.sex, **h}


@router.get("/alerts", response_model=list[AlertOut])
def list_alerts(status: str | None = "open", severity: str | None = None, limit: int = 200,
                user: User = Depends(api_user), db: Session = Depends(get_db)):
    stmt = select(Alert)
    if status:
        stmt = stmt.where(Alert.status == status)
    if severity:
        stmt = stmt.where(Alert.severity == severity)
    return [_alert_out(a) for a in db.scalars(stmt.order_by(Alert.created_at.desc()).limit(min(limit, 1000)))]


class AckIn(BaseModel):
    notes: str | None = None
    resolve: bool = False
    followup_completed: bool | None = None


@router.post("/alerts/{alert_id}/acknowledge", response_model=AlertOut)
def ack_alert(alert_id: int, body: AckIn, user: User = Depends(require_api("physicist")),
              db: Session = Depends(get_db)):
    a = db.get(Alert, alert_id)
    if not a:
        raise HTTPException(404)
    now = datetime.now().replace(microsecond=0)
    if a.status == "open":
        a.status, a.acknowledged_by, a.acknowledged_at = "acknowledged", user.username, now
    if body.resolve:
        a.status, a.resolved_by, a.resolved_at = "resolved", user.username, now
    if body.followup_completed is not None:
        a.followup_completed = body.followup_completed
    if body.notes:
        stamp = f"[{now:%Y-%m-%d %H:%M} {user.username}] {body.notes}"
        a.notes = f"{a.notes}\n{stamp}" if a.notes else stamp
    audit(db, user, "api_alert_ack", str(alert_id))
    db.flush()
    return _alert_out(a)


@router.post("/rdsr")
async def upload_rdsr(files: list[UploadFile] = File(...), user: User = Depends(require_api("physicist"))):
    out = []
    for f in files:
        r = ingest_bytes(await f.read(), f"api:{user.username}")
        out.append({"filename": f.filename, "status": r.status, "detail": r.detail, "study_id": r.study_id,
                    "new_alert_ids": r.new_alert_ids or []})
    return out


@router.get("/rules")
def list_rules(user: User = Depends(api_user), db: Session = Depends(get_db)):
    return [
        {c: getattr(r, c) for c in ("id", "name", "enabled", "modality", "scope", "metric", "threshold",
                                    "window_days", "severity", "phantom", "age_min", "age_max", "region",
                                    "protocol_include", "protocol_exclude", "requires_followup", "reference")}
        | {"unit": METRICS[r.metric].unit if r.metric in METRICS else None}
        for r in db.scalars(select(AlertRule).order_by(AlertRule.id))
    ]


__all__ = ["router", "IrradiationEvent"]
