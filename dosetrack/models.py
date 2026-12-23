"""Database schema.

Units stored (canonical):
  * Reference point air kerma (Ka,r / "Dose (RP)"): Gy
  * Kerma-area product (KAP / DAP): Gy*cm^2
  * Times: seconds
  * CTDIvol / SSDE: mGy
  * DLP: mGy*cm
  * Effective dose estimate: mSv
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


class Patient(Base):
    __tablename__ = "patients"
    __table_args__ = (UniqueConstraint("patient_id", "issuer", name="uq_patient_id_issuer"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[str] = mapped_column(String(64), index=True)
    issuer: Mapped[str] = mapped_column(String(64), default="")
    name: Mapped[str | None] = mapped_column(String(200))
    birth_date: Mapped[date | None] = mapped_column(Date)
    sex: Mapped[str | None] = mapped_column(String(4))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    studies: Mapped[list[Study]] = relationship(back_populates="patient", order_by="Study.study_datetime")


class Device(Base):
    __tablename__ = "devices"
    __table_args__ = (UniqueConstraint("device_key", name="uq_device_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # Stable key: Device Observer UID if present, else manufacturer|model|serial|station
    device_key: Mapped[str] = mapped_column(String(255))
    display_name: Mapped[str | None] = mapped_column(String(128))
    manufacturer: Mapped[str | None] = mapped_column(String(128))
    model: Mapped[str | None] = mapped_column(String(128))
    serial_number: Mapped[str | None] = mapped_column(String(64))
    station_name: Mapped[str | None] = mapped_column(String(64))
    institution: Mapped[str | None] = mapped_column(String(128))
    department: Mapped[str | None] = mapped_column(String(128))
    # CT | XA (fluoroscopy / interventional) | DX — editable override
    category: Mapped[str] = mapped_column(String(8))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    # Fluoroscopy dosimeter calibration (AAPM TG-190 / TG-357): measured / displayed, from the physicist's annual
    # test. IEC 60601-2-43 allows the displayed Ka,r and KAP to be off by up to +/-35 %, so skin dose estimates
    # use these. Alert thresholds keep using the displayed values, as NCRP 168 defines them.
    kar_correction: Mapped[float | None] = mapped_column(Float)
    kap_correction: Mapped[float | None] = mapped_column(Float)
    calibration_date: Mapped[date | None] = mapped_column(Date)

    @property
    def label(self) -> str:
        return self.display_name or self.station_name or f"{self.manufacturer or ''} {self.model or ''}".strip() or self.device_key


class Study(Base):
    __tablename__ = "studies"
    __table_args__ = (UniqueConstraint("study_instance_uid", "device_id", name="uq_study_device"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id"), index=True)
    study_instance_uid: Mapped[str] = mapped_column(String(64), index=True)
    accession_number: Mapped[str | None] = mapped_column(String(64), index=True)
    study_datetime: Mapped[datetime] = mapped_column(DateTime, index=True)
    study_description: Mapped[str | None] = mapped_column(String(255))
    procedure_name: Mapped[str | None] = mapped_column(String(255))
    modality: Mapped[str] = mapped_column(String(8), index=True)  # CT | XA | DX
    patient_age_years: Mapped[float | None] = mapped_column(Float)
    patient_weight_kg: Mapped[float | None] = mapped_column(Float)
    patient_height_m: Mapped[float | None] = mapped_column(Float)
    height_source: Mapped[str | None] = mapped_column(String(16))  # dicom | manual
    # v0.8 anatomy: localizer outline and landmarks, scan-range mapping, patient centring (see anatomy.py)
    localizer: Mapped[dict | None] = mapped_column(JSON)
    anatomy: Mapped[dict | None] = mapped_column(JSON)  # vertex_z_mm, method, confidence, notes, log, image_z
    centering: Mapped[dict | None] = mapped_column(JSON)  # dx_cm, dy_cm, n, origin
    performing_physician: Mapped[str | None] = mapped_column(String(200))
    operator: Mapped[str | None] = mapped_column(String(200))
    referring_physician: Mapped[str | None] = mapped_column(String(200))
    reference_point_definition: Mapped[str | None] = mapped_column(String(128))

    # Projection X-ray accumulated (summed across planes for biplane)
    plane_count: Mapped[int | None] = mapped_column(Integer)
    dap_total_gycm2: Mapped[float | None] = mapped_column(Float)
    rp_dose_total_gy: Mapped[float | None] = mapped_column(Float)
    rp_dose_max_plane_gy: Mapped[float | None] = mapped_column(Float)
    fluoro_dap_gycm2: Mapped[float | None] = mapped_column(Float)
    fluoro_rp_dose_gy: Mapped[float | None] = mapped_column(Float)
    acq_dap_gycm2: Mapped[float | None] = mapped_column(Float)
    acq_rp_dose_gy: Mapped[float | None] = mapped_column(Float)
    fluoro_time_s: Mapped[float | None] = mapped_column(Float)
    acq_time_s: Mapped[float | None] = mapped_column(Float)
    frames_total: Mapped[int | None] = mapped_column(Integer)

    # CT accumulated
    dlp_total_mgycm: Mapped[float | None] = mapped_column(Float)
    ctdivol_sum_mgy: Mapped[float | None] = mapped_column(Float)
    ctdivol_max_mgy: Mapped[float | None] = mapped_column(Float)
    effective_dose_msv: Mapped[float | None] = mapped_column(Float)  # estimate from DLP*k
    # Patient size for CT (water-equivalent or effective diameter, cm) and where it came from
    wed_cm: Mapped[float | None] = mapped_column(Float)
    wed_source: Mapped[str | None] = mapped_column(String(32))  # rdsr | rdsr-effective | image | manual
    ssde_max_mgy: Mapped[float | None] = mapped_column(Float)
    # CT organ doses (mGy) and ICRP 103 effective dose from reference-phantom coefficients (see organdose.py)
    organ_doses: Mapped[dict | None] = mapped_column(JSON)
    organ_dose_method: Mapped[str | None] = mapped_column(String(16))  # per-study override of the default method
    effective_dose_icrp103_msv: Mapped[float | None] = mapped_column(Float)
    # Physicist patient-size corrections for CT and the automatic values they replaced
    size_overrides: Mapped[dict | None] = mapped_column(JSON)
    size_original: Mapped[dict | None] = mapped_column(JSON)
    size_adjusted_by: Mapped[str | None] = mapped_column(String(64))
    size_adjusted_at: Mapped[datetime | None] = mapped_column(DateTime)
    size_adjust_reason: Mapped[str | None] = mapped_column(Text)

    # CT image quality: global noise (HU, normalised to 3 mm, best series) measured on retrieved images
    global_noise_hu: Mapped[float | None] = mapped_column(Float)
    noise_series: Mapped[dict | None] = mapped_column(JSON)  # per series: desc, images, mean noise, slice mm
    effective_diameter_cm: Mapped[float | None] = mapped_column(Float)  # body/head effective diameter
    effective_diameter_source: Mapped[str | None] = mapped_column(String(32))
    # CMS1074 (Excessive Radiation Dose or Inadequate Image Quality for Diagnostic CT in Adults)
    cms_category: Mapped[str | None] = mapped_column(String(16))  # LOINC answer code, e.g. LA31753-9
    cms_category_source: Mapped[str | None] = mapped_column(String(16))  # protocol | manual
    cms_size_adjusted_dlp: Mapped[float | None] = mapped_column(Float)
    cms_status: Mapped[str | None] = mapped_column(String(16))  # pass | fail | excluded | incomplete
    cms_detail: Mapped[str | None] = mapped_column(Text)
    # CTDIvol of bolus-tracking / monitoring series, kept out of the summed CTDIvol
    monitoring_ctdivol_mgy: Mapped[float | None] = mapped_column(Float)

    # Fluoroscopy peak skin dose estimate (Gy) from the skin dose map
    psd_gy: Mapped[float | None] = mapped_column(Float)

    event_count: Mapped[int] = mapped_column(Integer, default=0)
    protocol_mapping_id: Mapped[int | None] = mapped_column(ForeignKey("protocol_mappings.id", ondelete="SET NULL"),
                                                            index=True)
    source_sop_instance_uids: Mapped[list] = mapped_column(JSON, default=list)
    # v0.15: report values not read into named columns ({"SCHEME:CODE": value}, private header items "PRIV:...")
    extras: Mapped[dict | None] = mapped_column(JSON)
    # v0.15: plausibility and unit problems found while reading the reports [{field, value, msg, kind, event_uid}]
    data_issues: Mapped[list | None] = mapped_column(JSON)
    # v0.16: where the dose values came from: None/"rdsr" (dose report), "images" (CT image headers, DLP estimated),
    # "ocr" (dose screen read with a physicist's template). OCR values stay unconfirmed until a physicist checks them.
    dose_source: Mapped[str | None] = mapped_column(String(8))
    dose_confirmed_by: Mapped[str | None] = mapped_column(String(64))
    dose_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    patient: Mapped[Patient] = relationship(back_populates="studies")
    device: Mapped[Device] = relationship()
    events: Mapped[list[IrradiationEvent]] = relationship(
        back_populates="study", cascade="all, delete-orphan", order_by="IrradiationEvent.datetime_started"
    )
    alerts: Mapped[list[Alert]] = relationship(back_populates="study", cascade="all, delete-orphan")
    localizer_images: Mapped[list[LocalizerImage]] = relationship(
        back_populates="study", cascade="all, delete-orphan", order_by="LocalizerImage.view")
    protocol_mapping: Mapped[ProtocolMapping | None] = relationship()

    @property
    def standard_protocol(self) -> StandardProtocol | None:
        m = self.protocol_mapping
        return m.standard_protocol if m is not None and m.status in ("approved", "auto") else None


class IrradiationEvent(Base):
    __tablename__ = "irradiation_events"
    __table_args__ = (UniqueConstraint("study_id", "event_uid", name="uq_event_uid"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    study_id: Mapped[int] = mapped_column(ForeignKey("studies.id", ondelete="CASCADE"), index=True)
    event_uid: Mapped[str] = mapped_column(String(64))
    datetime_started: Mapped[datetime | None] = mapped_column(DateTime)
    event_type: Mapped[str | None] = mapped_column(String(64))
    protocol: Mapped[str | None] = mapped_column(String(255))
    target_region: Mapped[str | None] = mapped_column(String(128))
    acquisition_plane: Mapped[str | None] = mapped_column(String(32))
    kvp: Mapped[float | None] = mapped_column(Float)
    tube_current_ma: Mapped[float | None] = mapped_column(Float)
    exposure_time_s: Mapped[float | None] = mapped_column(Float)

    # Projection X-ray
    dap_gycm2: Mapped[float | None] = mapped_column(Float)
    rp_dose_gy: Mapped[float | None] = mapped_column(Float)
    primary_angle_deg: Mapped[float | None] = mapped_column(Float)
    secondary_angle_deg: Mapped[float | None] = mapped_column(Float)
    pulse_rate: Mapped[float | None] = mapped_column(Float)
    number_of_pulses: Mapped[float | None] = mapped_column(Float)
    irradiation_duration_s: Mapped[float | None] = mapped_column(Float)
    source_detector_mm: Mapped[float | None] = mapped_column(Float)
    source_isocenter_mm: Mapped[float | None] = mapped_column(Float)
    source_rp_mm: Mapped[float | None] = mapped_column(Float)
    table_longitudinal_mm: Mapped[float | None] = mapped_column(Float)
    table_lateral_mm: Mapped[float | None] = mapped_column(Float)
    table_height_mm: Mapped[float | None] = mapped_column(Float)
    field_area_cm2: Mapped[float | None] = mapped_column(Float)
    field_height_mm: Mapped[float | None] = mapped_column(Float)
    field_width_mm: Mapped[float | None] = mapped_column(Float)

    # CT
    ct_acquisition_type: Mapped[str | None] = mapped_column(String(64))
    ctdivol_mgy: Mapped[float | None] = mapped_column(Float)
    dlp_mgycm: Mapped[float | None] = mapped_column(Float)
    phantom: Mapped[str | None] = mapped_column(String(8))  # head | body
    ssde_mgy: Mapped[float | None] = mapped_column(Float)
    scanning_length_mm: Mapped[float | None] = mapped_column(Float)
    pitch: Mapped[float | None] = mapped_column(Float)
    total_collimation_mm: Mapped[float | None] = mapped_column(Float)
    # v0.8 scan range: RDSR z positions (patient frame, mm, +z toward the head) and the range on the patient's
    # anatomy in cm below the top of the head, automatic (range_*_auto) and physicist-adjusted (range_*)
    z_top_mm: Mapped[float | None] = mapped_column(Float)
    z_bottom_mm: Mapped[float | None] = mapped_column(Float)
    range_start_cm: Mapped[float | None] = mapped_column(Float)
    range_end_cm: Mapped[float | None] = mapped_column(Float)
    range_start_auto_cm: Mapped[float | None] = mapped_column(Float)
    range_end_auto_cm: Mapped[float | None] = mapped_column(Float)
    wed_cm: Mapped[float | None] = mapped_column(Float)  # water-equivalent / effective diameter used for SSDE
    ssde_source: Mapped[str | None] = mapped_column(String(16))  # rdsr | calculated
    # bolus-tracking / contrast monitoring / test-bolus series (stationary low-dose scans at one table position)
    is_monitoring: Mapped[bool | None] = mapped_column(Boolean)
    # v0.15: values in this event that the parser does not read into a named column
    extras: Mapped[dict | None] = mapped_column(JSON)

    study: Mapped[Study] = relationship(back_populates="events")


class AlertRule(Base):
    __tablename__ = "alert_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    modality: Mapped[str] = mapped_column(String(8))  # CT | XA
    # study  : a study-level accumulated metric
    # event  : any single irradiation event exceeds
    # cumulative : patient total over trailing window_days (inclusive of this study)
    scope: Mapped[str] = mapped_column(String(16))
    metric: Mapped[str] = mapped_column(String(32))
    threshold: Mapped[float] = mapped_column(Float)
    window_days: Mapped[int | None] = mapped_column(Integer)
    severity: Mapped[str] = mapped_column(String(16), default="warning")  # notice | warning | critical
    # Filters (all optional)
    phantom: Mapped[str | None] = mapped_column(String(8))  # head | body
    age_min: Mapped[float | None] = mapped_column(Float)  # inclusive
    age_max: Mapped[float | None] = mapped_column(Float)  # exclusive
    region: Mapped[str | None] = mapped_column(String(16))  # head | nonhead
    protocol_include: Mapped[str | None] = mapped_column(String(255))  # regex, case-insensitive
    protocol_exclude: Mapped[str | None] = mapped_column(String(255))  # regex, case-insensitive
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id"))
    standard_protocol_id: Mapped[int | None] = mapped_column(ForeignKey("standard_protocols.id",
                                                                        ondelete="SET NULL"))
    requires_followup: Mapped[bool] = mapped_column(Boolean, default=False)
    reference: Mapped[str | None] = mapped_column(String(255))  # guideline citation
    # CT false-alert controls
    size_adjusted: Mapped[bool | None] = mapped_column(Boolean)  # scale CTDIvol threshold by patient size
    reference_diameter_cm: Mapped[float | None] = mapped_column(Float)  # size the threshold was set for
    size_min_cm: Mapped[float | None] = mapped_column(Float)  # only patients at least this size (inclusive)
    size_max_cm: Mapped[float | None] = mapped_column(Float)  # only patients smaller than this
    include_monitoring: Mapped[bool | None] = mapped_column(Boolean)  # also check bolus-tracking series
    # Alert hygiene (v0.13): how the alert reaches people, and who it is for
    delivery: Mapped[str | None] = mapped_column(String(16))  # immediate | digest | inapp (None = by severity)
    route_to: Mapped[str | None] = mapped_column(String(64))  # comma-separated roles (None = by metric)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Alert(Base):
    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(primary_key=True)
    rule_id: Mapped[int | None] = mapped_column(ForeignKey("alert_rules.id", ondelete="SET NULL"), index=True)
    study_id: Mapped[int] = mapped_column(ForeignKey("studies.id", ondelete="CASCADE"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    event_id: Mapped[int | None] = mapped_column(ForeignKey("irradiation_events.id", ondelete="SET NULL"))
    severity: Mapped[str] = mapped_column(String(16), index=True)
    title: Mapped[str] = mapped_column(String(255))
    message: Mapped[str] = mapped_column(Text)
    metric: Mapped[str] = mapped_column(String(32))
    value: Mapped[float] = mapped_column(Float)
    threshold: Mapped[float] = mapped_column(Float)
    requires_followup: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)  # open | acknowledged | resolved
    acknowledged_by: Mapped[str | None] = mapped_column(String(64))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolved_by: Mapped[str | None] = mapped_column(String(64))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    notes: Mapped[str | None] = mapped_column(Text)
    followup_completed: Mapped[bool] = mapped_column(Boolean, default=False)
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    # reason given by the technologist who did the exam (v0.7), so the physicist can triage without chasing it
    reason_code: Mapped[str | None] = mapped_column(String(32), index=True)
    reason_text: Mapped[str | None] = mapped_column(Text)
    reason_by: Mapped[str | None] = mapped_column(String(64))
    reason_at: Mapped[datetime | None] = mapped_column(DateTime)
    # Alert hygiene (v0.13)
    group_id: Mapped[int | None] = mapped_column(Integer, index=True)  # first alert of the same episode (None = leader)
    outcome: Mapped[str | None] = mapped_column(String(16), index=True)  # appropriate | action | false_alarm
    routed_to: Mapped[str | None] = mapped_column(String(64))  # roles this alert is for
    delivery: Mapped[str | None] = mapped_column(String(16))  # immediate | digest | inapp
    digested_at: Mapped[datetime | None] = mapped_column(DateTime)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    snooze_reason: Mapped[str | None] = mapped_column(Text)
    snoozed_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)

    rule: Mapped[AlertRule | None] = relationship()
    study: Mapped[Study] = relationship(back_populates="alerts")
    patient: Mapped[Patient] = relationship()


class AlertSnooze(Base):
    """A time-limited pause of one rule (optionally on one scanner or protocol), e.g. 'known protocol change,
    review in 4 weeks'. Alerts are still recorded and counted, but not delivered until the snooze ends.
    Critical alerts are never snoozed by a rule snooze."""

    __tablename__ = "alert_snoozes"

    id: Mapped[int] = mapped_column(primary_key=True)
    rule_id: Mapped[int | None] = mapped_column(ForeignKey("alert_rules.id", ondelete="CASCADE"), index=True)
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"))
    standard_protocol_id: Mapped[int | None] = mapped_column(ForeignKey("standard_protocols.id", ondelete="CASCADE"))
    until: Mapped[datetime] = mapped_column(DateTime, index=True)
    reason: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(64))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    rule: Mapped[AlertRule | None] = relationship()


class ReceivedObject(Base):
    """Every DICOM object received, whatever the outcome — the ingest audit trail."""

    __tablename__ = "received_objects"

    id: Mapped[int] = mapped_column(primary_key=True)
    sop_instance_uid: Mapped[str | None] = mapped_column(String(64), index=True)
    sop_class_uid: Mapped[str | None] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(64))  # scp:<AE> | upload:<user> | import
    path: Mapped[str | None] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(String(16))  # stored | duplicate | merged | ignored | error
    detail: Mapped[str | None] = mapped_column(Text)
    study_id: Mapped[int | None] = mapped_column(ForeignKey("studies.id", ondelete="SET NULL"))
    received_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    full_name: Mapped[str | None] = mapped_column(String(128))
    email: Mapped[str | None] = mapped_column(String(255))
    password_hash: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(16), default="viewer")  # admin | consultant | physicist | technologist | viewer
    # technologist home page: the scanners this user works on (device ids); empty = all
    home_device_ids: Mapped[list | None] = mapped_column(JSON)
    # v0.14 scorecard: the names this person appears under in dose reports (Operator / Person Observer), if they
    # differ from full_name or username, e.g. ["SMITH^JANE", "JSMITH"]
    operator_names: Mapped[list | None] = mapped_column(JSON)
    api_key_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    auth_source: Mapped[str] = mapped_column(String(8), default="local")  # local | ldap
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime)
    last_login: Mapped[datetime | None] = mapped_column(DateTime)
    # v0.17: the account stops working after this time (set for outside consultants; None = no end date)
    access_expires: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)
    username: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[str | None] = mapped_column(String(128))
    detail: Mapped[str | None] = mapped_column(Text)


class PacsQuery(Base):
    """One run of the PACS query/retrieve job."""

    __tablename__ = "pacs_queries"

    id: Mapped[int] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    trigger: Mapped[str] = mapped_column(String(32))  # schedule | manual:<user> | cli
    date_from: Mapped[date | None] = mapped_column(Date)
    date_to: Mapped[date | None] = mapped_column(Date)
    studies_found: Mapped[int] = mapped_column(Integer, default=0)
    objects_found: Mapped[int] = mapped_column(Integer, default=0)
    objects_retrieved: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="running")  # running | ok | error
    detail: Mapped[str | None] = mapped_column(Text)


class StandardProtocol(Base):
    """A standard exam name that scanner-specific protocol/study names are grouped under."""

    __tablename__ = "standard_protocols"
    __table_args__ = (UniqueConstraint("modality", "name", name="uq_std_protocol"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    modality: Mapped[str] = mapped_column(String(8), index=True)  # CT | XA
    name: Mapped[str] = mapped_column(String(128))
    code: Mapped[str | None] = mapped_column(String(32))  # e.g. RadLex Playbook RPID, ACR DIR exam code
    regions: Mapped[list] = mapped_column(JSON, default=list)  # body-region features used for matching
    contrast: Mapped[str | None] = mapped_column(String(16))  # without | with | with_without | None
    tags: Mapped[list] = mapped_column(JSON, default=list)  # exam-type features (CTA, PERFUSION, PCI, ...)
    synonyms: Mapped[list] = mapped_column(JSON, default=list)  # extra names that always map here
    # Reference levels to compare the 75th percentile against (local DRL, ACR, national)
    drl_ctdivol_mgy: Mapped[float | None] = mapped_column(Float)
    drl_dlp_mgycm: Mapped[float | None] = mapped_column(Float)
    drl_kar_gy: Mapped[float | None] = mapped_column(Float)
    drl_kap_gycm2: Mapped[float | None] = mapped_column(Float)
    drl_source: Mapped[str | None] = mapped_column(String(255))
    # Registry exam grouping: Leapfrog / NQF 2820 pediatric CT ("head" | "abdomen_pelvis") and RadLex Playbook ID
    registry_group: Mapped[str | None] = mapped_column(String(32))
    radlex_rpid: Mapped[str | None] = mapped_column(String(16))
    # CMS1074 CT category (LOINC answer code) and the image-noise reference level for this exam
    cms_category: Mapped[str | None] = mapped_column(String(16))
    noise_ref_hu: Mapped[float | None] = mapped_column(Float)
    # Expected-high exams (v0.13: perfusion, cardiac CTA, TIPS, ...): generic technique alerts compare against
    # expected_factor x this protocol's own reference level instead of the generic limit
    expected_high: Mapped[bool | None] = mapped_column(Boolean)
    expected_factor: Mapped[float | None] = mapped_column(Float)
    noise_ref_source: Mapped[str | None] = mapped_column(String(255))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class ProtocolMapping(Base):
    """One normalised scanner protocol / study name and the standard protocol it belongs to."""

    __tablename__ = "protocol_mappings"
    __table_args__ = (UniqueConstraint("modality", "normalized", name="uq_protocol_mapping"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    modality: Mapped[str] = mapped_column(String(8), index=True)
    normalized: Mapped[str] = mapped_column(String(255))  # key: spelling variants collapse to one row
    variants: Mapped[list] = mapped_column(JSON, default=list)  # raw spellings seen, e.g. "ABD/PEL W/O"
    devices: Mapped[list] = mapped_column(JSON, default=list)  # scanners that used it
    standard_protocol_id: Mapped[int | None] = mapped_column(ForeignKey("standard_protocols.id",
                                                                        ondelete="SET NULL"), index=True)
    # unmapped: no good match | suggested: needs review | auto: high-confidence match, in use
    # approved: confirmed by a person | ignored: not a patient exam (QA, phantom, test) - left out of stats
    status: Mapped[str] = mapped_column(String(12), default="unmapped", index=True)
    confidence: Mapped[float | None] = mapped_column(Float)
    study_count: Mapped[int] = mapped_column(Integer, default=0)
    first_seen: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_seen: Mapped[datetime | None] = mapped_column(DateTime)
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)

    standard_protocol: Mapped[StandardProtocol | None] = relationship()


class SkinDoseMap(Base):
    """Estimated skin dose distribution for one fluoroscopy study on an elliptical-cylinder phantom."""

    __tablename__ = "skin_dose_maps"

    id: Mapped[int] = mapped_column(primary_key=True)
    study_id: Mapped[int] = mapped_column(ForeignKey("studies.id", ondelete="CASCADE"), unique=True)
    psd_gy: Mapped[float | None] = mapped_column(Float)
    # grid[row][col] in mGy; rows run head -> feet, columns run around the trunk starting at the anterior midline
    grid: Mapped[list] = mapped_column(JSON, default=list)
    z_top_cm: Mapped[float] = mapped_column(Float, default=0)
    dz_cm: Mapped[float] = mapped_column(Float, default=1)
    dtheta_deg: Mapped[float] = mapped_column(Float, default=2.5)
    phantom: Mapped[dict] = mapped_column(JSON, default=dict)  # semi-axes, scaling
    peak_location: Mapped[str | None] = mapped_column(String(64))
    events_used: Mapped[int] = mapped_column(Integer, default=0)
    events_skipped: Mapped[int] = mapped_column(Integer, default=0)
    geometry_complete: Mapped[float | None] = mapped_column(Float)  # share of events with full geometry
    notes: Mapped[list] = mapped_column(JSON, default=list)
    method_version: Mapped[str] = mapped_column(String(16), default="1")
    # Physicist corrections (patient size, position, isocenter offsets, attenuation) and the automatic estimate
    overrides: Mapped[dict | None] = mapped_column(JSON)
    original: Mapped[dict | None] = mapped_column(JSON)
    adjusted_by: Mapped[str | None] = mapped_column(String(64))
    adjusted_at: Mapped[datetime | None] = mapped_column(DateTime)
    adjust_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    study: Mapped[Study] = relationship()


class LetterTemplate(Base):
    """Editable document template (sandboxed Jinja) for dose reports and notification letters."""

    __tablename__ = "letter_templates"
    __table_args__ = (UniqueConstraint("name", name="uq_letter_template"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    audience: Mapped[str] = mapped_column(String(16), default="patient")  # patient | physician | physicist
    description: Mapped[str | None] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class GeneratedDocument(Base):
    """A dose report or letter produced from a template; kept for the record (contains PHI)."""

    __tablename__ = "generated_documents"

    id: Mapped[int] = mapped_column(primary_key=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    study_id: Mapped[int | None] = mapped_column(ForeignKey("studies.id", ondelete="SET NULL"), index=True)
    alert_id: Mapped[int | None] = mapped_column(ForeignKey("alerts.id", ondelete="SET NULL"), index=True)
    template_id: Mapped[int | None] = mapped_column(ForeignKey("letter_templates.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(255))
    audience: Mapped[str] = mapped_column(String(16))
    html: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | final | sent
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    finalized_by: Mapped[str | None] = mapped_column(String(64))
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    notes: Mapped[str | None] = mapped_column(Text)

    patient: Mapped[Patient] = relationship()
    study: Mapped[Study | None] = relationship()
    template: Mapped[LetterTemplate | None] = relationship()


class RegistryBenchmark(Base):
    """Benchmark value from a registry or quality program (e.g. Leapfrog / NQF 2820 75th-percentile DLP)."""

    __tablename__ = "registry_benchmarks"
    __table_args__ = (UniqueConstraint("program", "exam", "age_group", "metric", name="uq_benchmark"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    program: Mapped[str] = mapped_column(String(32))  # leapfrog
    exam: Mapped[str] = mapped_column(String(32))  # head | abdomen_pelvis
    age_group: Mapped[str] = mapped_column(String(16))  # <1 | 1-4 | 5-9 | 10-14 | 15-17
    metric: Mapped[str] = mapped_column(String(16), default="dlp_p75")
    value: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str | None] = mapped_column(String(255))
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class CmsCategoryParam(Base):
    """Size-adjustment parameters for one CMS1074 CT category (editable by a physicist)."""

    __tablename__ = "cms_category_params"

    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    beta_per_mm: Mapped[float] = mapped_column(Float)
    expected_diameter_cm: Mapped[float] = mapped_column(Float)
    source: Mapped[str | None] = mapped_column(String(255))
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class ScannerProtocol(Base):
    """One protocol / exam name as used on one scanner (built from received dose reports)."""

    __tablename__ = "scanner_protocols"
    __table_args__ = (UniqueConstraint("device_id", "name", name="uq_scanner_protocol"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    standard_protocol_id: Mapped[int | None] = mapped_column(ForeignKey("standard_protocols.id",
                                                                        ondelete="SET NULL"), index=True)
    first_seen: Mapped[datetime | None] = mapped_column(DateTime)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime)
    n_studies: Mapped[int] = mapped_column(Integer, default=0)
    n_recent: Mapped[int] = mapped_column(Integer, default=0)  # studies in the last 90 days
    median_ctdivol_mgy: Mapped[float | None] = mapped_column(Float)
    median_dlp_mgycm: Mapped[float | None] = mapped_column(Float)
    median_ssde_mgy: Mapped[float | None] = mapped_column(Float)
    median_noise_hu: Mapped[float | None] = mapped_column(Float)
    kvp_values: Mapped[list | None] = mapped_column(JSON)
    pitch_values: Mapped[list | None] = mapped_column(JSON)
    # active | review | retire (asked to be removed from the scanner) | retired (confirmed removed)
    status: Mapped[str] = mapped_column(String(16), default="active")
    notes: Mapped[str | None] = mapped_column(Text)
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)

    device: Mapped[Device] = relationship()
    standard_protocol: Mapped["StandardProtocol | None"] = relationship()


class ProtocolChange(Base):
    """Corrective-action / change log for CT protocols (shown as markers on the drift charts)."""

    __tablename__ = "protocol_changes"

    id: Mapped[int] = mapped_column(primary_key=True)
    changed_on: Mapped[date] = mapped_column(Date, index=True)
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"), index=True)
    standard_protocol_id: Mapped[int | None] = mapped_column(ForeignKey("standard_protocols.id",
                                                                        ondelete="SET NULL"), index=True)
    scanner_protocol_id: Mapped[int | None] = mapped_column(ForeignKey("scanner_protocols.id",
                                                                       ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(24))  # parameter change | new protocol | retired | service | other
    description: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    expected_effect: Mapped[str | None] = mapped_column(String(255))
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("fleet_signals.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(16), default="done")  # planned | done | verified
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    device: Mapped[Device | None] = relationship()
    standard_protocol: Mapped["StandardProtocol | None"] = relationship()


class FleetSignal(Base):
    """A drift / anomaly found by the statistical process control check for one scanner and protocol."""

    __tablename__ = "fleet_signals"
    __table_args__ = (UniqueConstraint("device_id", "standard_protocol_id", "metric", "rule", "week_start",
                                       name="uq_fleet_signal"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    standard_protocol_id: Mapped[int] = mapped_column(ForeignKey("standard_protocols.id", ondelete="CASCADE"))
    metric: Mapped[str] = mapped_column(String(32))
    rule: Mapped[str] = mapped_column(String(32))  # beyond_3sigma | shift_8 | two_of_three_2sigma
    week_start: Mapped[date] = mapped_column(Date)
    value: Mapped[float] = mapped_column(Float)
    center: Mapped[float] = mapped_column(Float)
    sigma: Mapped[float] = mapped_column(Float)
    direction: Mapped[str] = mapped_column(String(8))  # up | down
    status: Mapped[str] = mapped_column(String(16), default="open")  # open | acknowledged | resolved
    note: Mapped[str | None] = mapped_column(Text)
    handled_by: Mapped[str | None] = mapped_column(String(64))
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    device: Mapped[Device] = relationship()
    standard_protocol: Mapped["StandardProtocol"] = relationship()


class HealthState(Base):
    """Latest result of each health check; a change of status is what triggers a local alert."""

    __tablename__ = "health_states"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(8))  # ok | warn | fail | off
    detail: Mapped[str | None] = mapped_column(Text)
    since: Mapped[datetime] = mapped_column(DateTime)
    checked_at: Mapped[datetime] = mapped_column(DateTime)
    notified: Mapped[bool] = mapped_column(Boolean, default=False)


class SelfTestRun(Base):
    """A run of the built-in self-test (synthetic dose reports through the whole pipeline)."""

    __tablename__ = "selftest_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    version: Mapped[str] = mapped_column(String(32))
    trigger: Mapped[str] = mapped_column(String(64))  # startup-new-version | manual:<user> | cli | update
    passed: Mapped[bool] = mapped_column(Boolean)
    results: Mapped[list] = mapped_column(JSON, default=list)  # [{name, ok, detail}]
    started_at: Mapped[datetime] = mapped_column(DateTime)
    duration_s: Mapped[float | None] = mapped_column(Float)


class AppSetting(Base):
    """Settings a physicist changes in the app (not in the environment), e.g. the default organ dose method."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class Dashboard(Base):
    """A user's dashboard tab (v0.11): ordered widget specs plus dashboard-wide filters.

    user_id set: a personal dashboard. shared: other users can view and copy it.
    role_default: a role name when this dashboard is the starting dashboard for new users of that role.
    """

    __tablename__ = "dashboards"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(60))
    position: Mapped[int] = mapped_column(Integer, default=0)
    widgets: Mapped[list] = mapped_column(JSON, default=list)
    filters: Mapped[dict | None] = mapped_column(JSON)
    shared: Mapped[bool] = mapped_column(Boolean, default=False)
    role_default: Mapped[str | None] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    user: Mapped[User | None] = relationship()


# ----------------------------------------------------------------------------- v0.14 physicist workflow


class PhysicsReport(Base):
    """A monthly (radiation safety committee) or annual report built from the database, ready to sign.

    data holds the numbers; html is the frozen report. Signing stores a SHA-256 of the html so a signed report can
    be shown to be unchanged. A signed report is never rebuilt: a new draft is made instead."""

    __tablename__ = "physics_reports"
    __table_args__ = (UniqueConstraint("kind", "period", "site", "revision", name="uq_physics_report"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # monthly | annual
    period: Mapped[str] = mapped_column(String(16))  # 2026-11 | 2026
    site: Mapped[str] = mapped_column(String(128), default="")  # institution ("" = all)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    html: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | signed | superseded
    generated_by: Mapped[str] = mapped_column(String(64), default="scheduler")
    generated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    comments: Mapped[str | None] = mapped_column(Text)  # physicist's comments, part of the signed report
    signed_by: Mapped[str | None] = mapped_column(String(128))
    signed_at: Mapped[datetime | None] = mapped_column(DateTime)
    sha256: Mapped[str | None] = mapped_column(String(64))


class SkinFollowup(Base):
    """Skin dose follow-up for one high-dose fluoroscopy alert: plan, contact attempts and findings."""

    __tablename__ = "skin_followups"

    id: Mapped[int] = mapped_column(primary_key=True)
    alert_id: Mapped[int] = mapped_column(ForeignKey("alerts.id", ondelete="CASCADE"), unique=True)
    study_id: Mapped[int] = mapped_column(ForeignKey("studies.id", ondelete="CASCADE"), index=True)
    patient_id: Mapped[int] = mapped_column(ForeignKey("patients.id", ondelete="CASCADE"), index=True)
    psd_gy: Mapped[float | None] = mapped_column(Float)
    kar_gy: Mapped[float | None] = mapped_column(Float)
    site: Mapped[str | None] = mapped_column(String(128))  # skin area of the peak dose
    band: Mapped[str | None] = mapped_column(String(32))
    plan: Mapped[list] = mapped_column(JSON, default=list)  # [{due, what, done}]
    contacts: Mapped[list] = mapped_column(JSON, default=list)  # [{at, by, method, result, note}]
    finding: Mapped[str | None] = mapped_column(String(32))  # none | erythema | epilation | desquamation | ulceration
    physician_notified: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="open")  # open | complete
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    completed_by: Mapped[str | None] = mapped_column(String(64))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)

    alert: Mapped[Alert] = relationship()
    study: Mapped[Study] = relationship()
    patient: Mapped[Patient] = relationship()


class ProtocolProposal(Base):
    """A proposed CT protocol change: simulator prediction, approval, implementation and automatic before/after
    comparison of the exams actually done."""

    __tablename__ = "protocol_proposals"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"), index=True)
    standard_protocol_id: Mapped[int | None] = mapped_column(ForeignKey("standard_protocols.id", ondelete="SET NULL"),
                                                             index=True)
    scanner_protocol_id: Mapped[int | None] = mapped_column(ForeignKey("scanner_protocols.id", ondelete="SET NULL"))
    rationale: Mapped[str | None] = mapped_column(Text)
    change_text: Mapped[str | None] = mapped_column(Text)  # what will be changed on the scanner
    baseline: Mapped[dict | None] = mapped_column(JSON)  # simulator Baseline as dict
    scenario: Mapped[dict | None] = mapped_column(JSON)  # simulator Scenario as dict
    predicted: Mapped[dict | None] = mapped_column(JSON)  # {before: {...}, after: {...}, change_pct: {...}}
    # draft | submitted | approved | rejected | implemented | verified | withdrawn
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)
    proposed_by: Mapped[str] = mapped_column(String(64))
    proposed_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    approvals: Mapped[list] = mapped_column(JSON, default=list)  # [{by, role, at, decision, comment, self}]
    implemented_on: Mapped[date | None] = mapped_column(Date)
    implemented_by: Mapped[str | None] = mapped_column(String(64))
    change_id: Mapped[int | None] = mapped_column(ForeignKey("protocol_changes.id", ondelete="SET NULL"))
    window_days: Mapped[int] = mapped_column(Integer, default=28)
    min_after: Mapped[int] = mapped_column(Integer, default=10)
    comparison: Mapped[dict | None] = mapped_column(JSON)  # latest automatic before/after result
    compared_at: Mapped[datetime | None] = mapped_column(DateTime)
    log: Mapped[list] = mapped_column(JSON, default=list)  # [{at, by, what}]

    device: Mapped[Device | None] = relationship()
    standard_protocol: Mapped["StandardProtocol | None"] = relationship()


class PhysicsSurvey(Base):
    """Annual (or acceptance) physics survey of one unit: displayed vs measured dose indices."""

    __tablename__ = "physics_surveys"

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), index=True)
    survey_date: Mapped[date] = mapped_column(Date, index=True)
    kind: Mapped[str] = mapped_column(String(16), default="annual")  # annual | acceptance | follow-up
    surveyor: Mapped[str | None] = mapped_column(String(128))
    # [{quantity: kar|kap|ctdivol, label, displayed, measured}] (mGy, Gy cm2 or mGy)
    measurements: Mapped[list] = mapped_column(JSON, default=list)
    result: Mapped[dict | None] = mapped_column(JSON)  # computed ratios, flags
    notes: Mapped[str | None] = mapped_column(Text)
    applied: Mapped[bool] = mapped_column(Boolean, default=False)  # used as the unit's correction factors
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    device: Mapped[Device] = relationship()


class SiteSummary(Base):
    """A de-identified monthly summary imported from another DoseTrack site (consultant roll-up).

    Only the aggregate summary.json from `dosetrack summary-export` is kept: no patient-level data ever crosses."""

    __tablename__ = "site_summaries"
    __table_args__ = (UniqueConstraint("site_label", "month", name="uq_site_month"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    site_label: Mapped[str] = mapped_column(String(64), index=True)
    month: Mapped[str] = mapped_column(String(7), index=True)
    summary: Mapped[dict] = mapped_column(JSON)
    sha256: Mapped[str] = mapped_column(String(64))
    source_version: Mapped[str | None] = mapped_column(String(32))
    imported_by: Mapped[str | None] = mapped_column(String(64))
    imported_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class ReportTree(Base):
    """v0.15: the whole SR content tree of each stored report, private and unknown items included."""

    __tablename__ = "report_trees"

    id: Mapped[int] = mapped_column(primary_key=True)
    study_id: Mapped[int | None] = mapped_column(ForeignKey("studies.id", ondelete="CASCADE"), index=True)
    sop_instance_uid: Mapped[str | None] = mapped_column(String(64), index=True)
    tree: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class ReportCode(Base):
    """v0.15: catalogue of report items DoseTrack does not read into named columns, per modality and level.

    Fed at every ingest. The System > Scanner data page lists them so a physicist can see what a new scanner sends,
    chart them in custom charts, and map a vendor code to a standard field (code alias)."""

    __tablename__ = "report_codes"
    __table_args__ = (UniqueConstraint("key", "modality", "level", name="uq_report_code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(200), index=True)  # SCHEME:CODE or PRIV:gggg:creator:ee
    modality: Mapped[str] = mapped_column(String(8))
    level: Mapped[str] = mapped_column(String(8))  # study | event
    meaning: Mapped[str | None] = mapped_column(String(200))
    unit: Mapped[str | None] = mapped_column(String(32))
    vt: Mapped[str | None] = mapped_column(String(8))
    n_reports: Mapped[int] = mapped_column(Integer, default=0)
    device_ids: Mapped[list] = mapped_column(JSON, default=list)
    example: Mapped[str | None] = mapped_column(String(64))
    first_seen: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    last_seen: Mapped[datetime | None] = mapped_column(DateTime)


class ImageSeriesDose(Base):
    """v0.16: dose values read from the headers of CT images, one row per series (pixels are never stored).

    Used only for exams whose scanner sent no dose report. Images arrive from PACS (first and last image of each
    series) or are pushed to the DICOM receiver; each updates its series row. When a study's series are complete,
    DoseTrack groups reconstructions of the same acquisition and builds the study's dose record."""

    __tablename__ = "image_series_dose"
    __table_args__ = (UniqueConstraint("series_uid", name="uq_image_series"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    study_uid: Mapped[str] = mapped_column(String(64), index=True)
    series_uid: Mapped[str] = mapped_column(String(64))
    n_images: Mapped[int] = mapped_column(Integer, default=0)
    z_min: Mapped[float | None] = mapped_column(Float)
    z_max: Mapped[float | None] = mapped_column(Float)
    values: Mapped[dict] = mapped_column(JSON, default=dict)  # ctdivol list, kvp, ma, pitch, header for the study
    status: Mapped[str] = mapped_column(String(12), default="collecting")  # collecting | used | skipped
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class ScreenTemplate(Base):
    """v0.16: where the values sit on one dose screen layout, drawn once by a physicist.

    A layout is identified by manufacturer, model, software version and image size. Regions are fractions of the
    image width/height so they survive rescaling. kind: value (one number) or column (one number per row)."""

    __tablename__ = "screen_templates"

    id: Mapped[int] = mapped_column(primary_key=True)
    layout_key: Mapped[str] = mapped_column(String(255), unique=True)
    label: Mapped[str] = mapped_column(String(128))
    modality: Mapped[str] = mapped_column(String(8))  # CT | XA
    regions: Mapped[list] = mapped_column(JSON, default=list)  # [{field, kind, unit, x, y, w, h}]
    invert: Mapped[bool | None] = mapped_column(Boolean)  # None = decide per crop
    reads: Mapped[int] = mapped_column(Integer, default=0)
    corrected: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class DoseScreen(Base):
    """v0.16: a dose screen image (secondary capture) from a unit that sends no dose report.

    The image is kept only until its values are confirmed (patient details are burned into the pixels), then the
    file is deleted. status: needs_template | needs_review | read | confirmed | rejected."""

    __tablename__ = "dose_screens"

    id: Mapped[int] = mapped_column(primary_key=True)
    sop_instance_uid: Mapped[str] = mapped_column(String(64), unique=True)
    study_uid: Mapped[str] = mapped_column(String(64), index=True)
    study_id: Mapped[int | None] = mapped_column(ForeignKey("studies.id", ondelete="SET NULL"), index=True)
    device_id: Mapped[int | None] = mapped_column(ForeignKey("devices.id", ondelete="SET NULL"), index=True)
    modality: Mapped[str] = mapped_column(String(8))
    layout_key: Mapped[str] = mapped_column(String(255), index=True)
    template_id: Mapped[int | None] = mapped_column(ForeignKey("screen_templates.id", ondelete="SET NULL"))
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    image_path: Mapped[str | None] = mapped_column(String(512))  # deleted after confirmation
    header: Mapped[dict] = mapped_column(JSON, default=dict)  # patient/study/device header for the dose record
    readings: Mapped[list | None] = mapped_column(JSON)  # [{field, kind, unit, text, values, conf, ok, msg}]
    status: Mapped[str] = mapped_column(String(16), default="needs_template")
    problems: Mapped[list | None] = mapped_column(JSON)
    received_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)


class ConsultDigest(Base):
    """v0.17: every de-identified consultant digest built, kept word for word so the hospital can see what left."""

    __tablename__ = "consult_digests"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)
    period_from: Mapped[datetime] = mapped_column(DateTime)
    period_to: Mapped[datetime] = mapped_column(DateTime)
    trigger: Mapped[str] = mapped_column(String(64))  # schedule | manual:<user>
    recipients: Mapped[str] = mapped_column(Text, default="")
    subject: Mapped[str] = mapped_column(String(255))
    body: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64))
    sent: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str | None] = mapped_column(Text)


class LocalizerImage(Base):
    """v0.18: the patient's own localizer (topogram / scout), reduced to an 8-bit picture, shown behind the scan
    range on the study page. One per view. Deleted after localizer_keep_days; the measured landmarks stay."""

    __tablename__ = "localizer_images"
    __table_args__ = (UniqueConstraint("study_id", "view", name="uq_localizer_view"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    study_id: Mapped[int] = mapped_column(ForeignKey("studies.id", ondelete="CASCADE"), index=True)
    view: Mapped[str] = mapped_column(String(8))  # frontal | lateral
    # the picture is always stored head up, patient right (frontal) or front (lateral) on the viewer's left
    z_top_mm: Mapped[float] = mapped_column(Float)  # patient z of the upper edge
    z_bottom_mm: Mapped[float] = mapped_column(Float)
    left_mm: Mapped[float] = mapped_column(Float)  # patient x (frontal) or y (lateral) of the left edge
    width_mm: Mapped[float] = mapped_column(Float)
    png: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    study: Mapped[Study] = relationship(back_populates="localizer_images")
