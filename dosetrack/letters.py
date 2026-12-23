"""Patient dose reports and notification letters from editable templates.

Templates are Jinja2 rendered in a sandbox with autoescaping, so staff can edit wording in the UI without
being able to run code. Each generated document is stored (it is part of the patient's follow-up record)
and every generation, finalisation and print is written to the audit log.

The default wording is a starting point. Clinical, physics and risk-management staff must review and adapt
it to local policy before patient use.
"""

from __future__ import annotations

import re
from datetime import date, datetime

from jinja2.sandbox import SandboxedEnvironment
from markupsafe import Markup, escape
from sqlalchemy import select
from sqlalchemy.orm import Session

from .alerts import fmt
from .organdose import sorted_organs as _sorted_organs
from .config import get_settings
from .models import Alert, GeneratedDocument, LetterTemplate, Patient, SkinDoseMap, Study

# Expected skin effects by peak skin dose band, adapted from Balter et al., Radiology 2010;254:326-341
# (single-procedure doses, typical patient; individual sensitivity varies).
SKIN_BANDS = [
    (0.0, 2.0, "Below 2 Gy",
     "No skin effects are expected.",
     "No skin effects are expected."),
    (2.0, 5.0, "2–5 Gy",
     "Transient erythema possible within hours to 2 weeks; temporary epilation at about 3 weeks; full recovery expected.",
     "You might notice some reddening of the skin, like a mild sunburn, or some temporary hair loss in the "
     "area where the X-ray beam entered your body. This usually goes away on its own."),
    (5.0, 10.0, "5–10 Gy",
     "Erythema and temporary epilation likely; prolonged epilation and dry desquamation possible; recovery from most effects expected.",
     "You may notice reddening, dryness or itching of the skin, or hair loss where the X-ray beam entered your "
     "body. These changes usually heal, but some can last for several months."),
    (10.0, 15.0, "10–15 Gy",
     "Erythema, moist desquamation and permanent epilation possible; late skin atrophy or induration may develop.",
     "You may develop reddening, peeling or blistering of the skin, or lasting hair loss where the X-ray beam "
     "entered your body. Skin changes can appear weeks to months later and may need treatment."),
    (15.0, 1e9, "Above 15 Gy",
     "Moist desquamation, ulceration and dermal necrosis possible; surgical intervention may be required. Reviewable sentinel event (TJC).",
     "Serious skin injury is possible where the X-ray beam entered your body, and it may need treatment by a "
     "skin or wound specialist. It is important that we check your skin regularly over the coming months."),
]


def skin_band(psd_gy: float | None):
    if psd_gy is None:
        return None
    for lo, hi, label, clinical, plain in SKIN_BANDS:
        if lo <= psd_gy < hi:
            return {"label": label, "clinical": clinical, "plain": plain, "low": lo, "high": hi}
    return None


# ----------------------------------------------------------------------------- default templates

_BASE_STYLE = ""

PHYSICIST_REPORT = """<h1>Radiation dose report</h1>
<p class="meta">{{ facility.name }} · {{ facility.department }} · Prepared {{ today }}{% if user %} by {{ user }}{% endif %}</p>

<h2>Patient and procedure</h2>
<table class="kv">
<tr><th>Patient</th><td>{{ patient.name or "—" }} (MRN {{ patient.patient_id }})</td></tr>
<tr><th>Date of birth / sex</th><td>{{ patient.birth_date or "—" }} / {{ patient.sex or "—" }}</td></tr>
<tr><th>Procedure</th><td>{{ study.procedure_name or study.study_description or "—" }}{% if standard_protocol %} (grouped as {{ standard_protocol }}){% endif %}</td></tr>
<tr><th>Date</th><td>{{ study.study_datetime.strftime("%Y-%m-%d %H:%M") }}</td></tr>
<tr><th>Accession</th><td>{{ study.accession_number or "—" }}</td></tr>
<tr><th>Equipment</th><td>{{ device }}</td></tr>
<tr><th>Performing physician</th><td>{{ study.performing_physician or "—" }}</td></tr>
</table>

{% if study.modality == "CT" %}
<h2>CT dose indices</h2>
<table class="kv">
<tr><th>Total DLP</th><td>{{ fmt(study.dlp_total_mgycm) }} mGy·cm</td></tr>
<tr><th>Highest CTDIvol</th><td>{{ fmt(study.ctdivol_max_mgy) }} mGy</td></tr>
<tr><th>Summed CTDIvol (all series)</th><td>{{ fmt(study.ctdivol_sum_mgy) }} mGy</td></tr>
<tr><th>Highest SSDE</th><td>{{ fmt(study.ssde_max_mgy) }} mGy{% if study.wed_cm %} (patient diameter {{ study.wed_cm }} cm, {{ study.wed_source }}){% endif %}</td></tr>
<tr><th>Estimated effective dose</th><td>{{ fmt(study.effective_dose_msv) }} mSv (DLP × AAPM Report 96 k-factor)</td></tr>
</table>
<table class="grid"><tr><th>Series</th><th>Type</th><th>CTDIvol (mGy)</th><th>Phantom</th><th>SSDE (mGy)</th><th>DLP (mGy·cm)</th></tr>
{% for e in events %}<tr><td>{{ e.protocol or "—" }}</td><td>{{ e.ct_acquisition_type or "" }}</td><td>{{ fmt(e.ctdivol_mgy) }}</td><td>{{ e.phantom or "" }}</td><td>{{ fmt(e.ssde_mgy) }}</td><td>{{ fmt(e.dlp_mgycm) }}</td></tr>
{% endfor %}</table>
{% if organ_doses %}
<h2>Estimated organ doses</h2>
<table class="grid"><tr><th>Organ</th><th>Dose (mGy)</th></tr>
{% for o in organ_doses[:12] %}<tr><td>{{ o.label }}</td><td>{{ fmt(o.mgy) }}</td></tr>
{% endfor %}</table>
<p class="small">ICRP 103 effective dose {{ fmt(study.effective_dose_icrp103_msv) }} mSv. Uncertainty about ±{{ study.organ_doses.uncertainty_pct }}%.
Reference-phantom coefficients (Lee et al., Med Phys 2011) scaled by SSDE; not a patient-specific Monte Carlo calculation.{% if study.size_overrides %} Patient size corrected by {{ study.size_adjusted_by }}.{% endif %}</p>
{% endif %}
{% else %}
<h2>Fluoroscopy dose indices</h2>
<table class="kv">
<tr><th>Reference point air kerma (Ka,r)</th><td>{{ fmt(study.rp_dose_total_gy) }} Gy</td></tr>
<tr><th>Kerma-area product</th><td>{{ fmt(study.dap_total_gycm2) }} Gy·cm²</td></tr>
<tr><th>Fluoroscopy time</th><td>{{ fmt((study.fluoro_time_s or 0) / 60) }} min</td></tr>
<tr><th>Irradiation events</th><td>{{ study.event_count }}</td></tr>
<tr><th>Estimated peak skin dose</th><td><strong>{{ fmt(psd) }} Gy</strong>{% if skin_map and skin_map.peak_location %}, {{ skin_map.peak_location }}{% endif %}</td></tr>
</table>
{% if skin_map_svg %}<div class="map">{{ skin_map_svg }}</div>{% endif %}
{% if skin_map %}<p class="small">Skin dose map: elliptical-cylinder phantom {{ skin_map.phantom.a_cm * 2 }} × {{ skin_map.phantom.b_cm * 2 }} cm,
backscatter {{ skin_map.phantom.bsf }}, tissue/air {{ skin_map.phantom.f }}, table transmission {{ skin_map.phantom.table }}.
Geometry complete for {{ ((skin_map.geometry_complete or 0) * 100) | round | int }}% of events.
{% for n in skin_map.notes %}{{ n }} {% endfor %}</p>{% endif %}
{% if band %}<h2>Expected tissue reactions</h2><p><strong>{{ band.label }}:</strong> {{ band.clinical }}</p>{% endif %}
{% endif %}

{% if prior %}
<h2>Prior procedures in the last 12 months</h2>
<table class="grid"><tr><th>Date</th><th>Procedure</th><th>Ka,r (Gy)</th><th>Est. PSD (Gy)</th><th>DLP (mGy·cm)</th></tr>
{% for p in prior %}<tr><td>{{ p.study_datetime.strftime("%Y-%m-%d") }}</td><td>{{ p.procedure_name or p.study_description or "" }}</td><td>{{ fmt(p.rp_dose_total_gy) }}</td><td>{{ fmt(p.psd_gy) }}</td><td>{{ fmt(p.dlp_total_mgycm) }}</td></tr>
{% endfor %}</table>
{% endif %}

{% if alert %}
<h2>Alert</h2>
<p>{{ alert.title }}: {{ alert.message }}</p>
{% endif %}

<h2>Physicist assessment</h2>
<p class="fill">[Assessment, overlap of prior fields, recommended follow-up]</p>
<p class="sig">Qualified medical physicist: ______________________ Date: ____________</p>
<p class="small">Dose values are estimates derived from the scanner's DICOM Radiation Dose Structured Report. Peak skin dose
and effective dose are not measured patient doses.</p>
"""

PATIENT_LETTER = """<p class="meta">{{ facility.name }}<br>{{ facility.department }}</p>
<p>{{ today_long }}</p>
<p>{{ patient.name_display }}<br>[Address]</p>

<p>Dear {{ patient.name_display }},</p>

<p>On {{ study.study_datetime.strftime("%B %d, %Y") }} you had a procedure, {{ study.procedure_name or study.study_description or "an X-ray guided procedure" }},
that used X-rays to guide your doctor. The procedure was necessary for your care, and the radiation used was what was needed to
complete it safely.</p>

<p>Because the procedure was long or complex, the area of skin where the X-ray beam entered your body
(most likely {{ body_area }}) received a higher radiation dose than usual. We are writing so that you know what to look for.</p>

{% if band %}<p><strong>What you might notice.</strong> {{ band.plain }}</p>{% endif %}

<p><strong>What to do.</strong></p>
<ul>
<li>Look at the skin on {{ body_area }} once a week for the next 3 months, or ask someone to check it for you.
Changes may not appear for 2 to 4 weeks after the procedure, and sometimes later.</li>
<li>If you notice redness, a rash, itching, blistering, sores or hair loss in that area, please contact {{ facility.followup_contact }}.
Tell them you had an X-ray guided procedure on {{ study.study_datetime.strftime("%B %d, %Y") }}.</li>
<li>Avoid strong sun exposure, heat pads and harsh soaps on that area while it heals.</li>
<li>Show this letter to any doctor who plans another X-ray guided procedure for you in the next year.</li>
</ul>

<p>A member of our team will contact you to arrange a skin check. If you have questions, please call {{ facility.physics_contact }}.</p>

<p>Sincerely,</p>
<p class="sig">______________________<br>{{ study.performing_physician or "[Physician name]" }}</p>
"""

PHYSICIAN_NOTE = """<h1>High radiation dose: follow-up note</h1>
<p class="meta">{{ facility.name }} · {{ today }}</p>
<p><strong>To:</strong> {{ study.performing_physician or "[Performing physician]" }}{% if study.referring_physician %}; cc {{ study.referring_physician }}{% endif %}</p>
<p>Your patient {{ patient.name or "—" }} (MRN {{ patient.patient_id }}) had {{ study.procedure_name or study.study_description or "a procedure" }}
on {{ study.study_datetime.strftime("%Y-%m-%d") }} on {{ device }}.</p>
<table class="kv">
{% if study.modality == "CT" %}
<tr><th>Total DLP</th><td>{{ fmt(study.dlp_total_mgycm) }} mGy·cm</td></tr>
<tr><th>Highest CTDIvol / SSDE</th><td>{{ fmt(study.ctdivol_max_mgy) }} / {{ fmt(study.ssde_max_mgy) }} mGy</td></tr>
{% else %}
<tr><th>Ka,r</th><td>{{ fmt(study.rp_dose_total_gy) }} Gy</td></tr>
<tr><th>KAP</th><td>{{ fmt(study.dap_total_gycm2) }} Gy·cm²</td></tr>
<tr><th>Fluoroscopy time</th><td>{{ fmt((study.fluoro_time_s or 0) / 60) }} min</td></tr>
<tr><th>Estimated peak skin dose</th><td>{{ fmt(psd) }} Gy{% if skin_map and skin_map.peak_location %} ({{ skin_map.peak_location }}){% endif %}</td></tr>
{% endif %}
</table>
{% if band %}<p><strong>Expected tissue reactions ({{ band.label }}):</strong> {{ band.clinical }}</p>{% endif %}
<p><strong>Recommended actions</strong> (per NCRP 168 / SIR guidance): document the dose in the procedure note; inform the patient
before discharge; arrange skin examination at 2–4 weeks (and at 10–12 weeks for doses above 10 Gy); consider dermatology referral
if skin changes develop; review prior and planned procedures for overlapping fields.</p>
<p>Questions: {{ facility.physics_contact }}.</p>
"""

DEFAULT_TEMPLATES = [
    dict(name="Physicist dose report", audience="physicist",
         description="Full dose summary with skin dose map, prior procedures and a physicist sign-off block.",
         body=PHYSICIST_REPORT),
    dict(name="Patient skin dose notification letter", audience="patient",
         description="Plain-language letter for fluoroscopy patients above the skin follow-up level.",
         body=PATIENT_LETTER),
    dict(name="Physician follow-up note", audience="physician",
         description="Note to the performing/referring physician with dose indices and recommended follow-up.",
         body=PHYSICIAN_NOTE),
]


def seed_templates(session: Session) -> int:
    existing = {t.name for t in session.scalars(select(LetterTemplate))}
    n = 0
    for spec in DEFAULT_TEMPLATES:
        if spec["name"] not in existing:
            session.add(LetterTemplate(**spec))
            n += 1
    session.flush()
    return n


# ----------------------------------------------------------------------------- rendering

_env = SandboxedEnvironment(autoescape=True, trim_blocks=False, lstrip_blocks=False)


class TemplateError(Exception):
    pass


def _body_area(skin_map: SkinDoseMap | None, study: Study) -> str:
    """Plain-language skin area for patient letters, e.g. 'your back', 'the left side of your head'."""
    loc = ((skin_map.peak_location or "") if skin_map else "").split(",")[0]
    head = "Head procedure" in " ".join((skin_map.notes or []) if skin_map else [])
    if not loc:
        return "the skin near where the procedure was done"
    side = "left" if loc.startswith("left") else ("right" if loc.startswith("right") else "")
    if head:
        if "posterior" in loc and "lateral" not in loc:
            return "the back of your head"
        if "lateral" in loc:
            return f"the {side} side of your head" if side else "the side of your head"
        return "your forehead or face"
    if "posterior-lateral" in loc:
        return f"the {side} side of your back"
    if "posterior" in loc:
        return "your back"
    if "anterior-lateral" in loc:
        return f"the {side} side of your chest or abdomen"
    if "lateral" in loc:
        return f"your {side} side"
    return "your chest or abdomen"


def _name_display(name: str | None) -> str:
    if not name:
        return "[Patient name]"
    parts = name.split("^")
    if len(parts) >= 2:
        return f"{parts[1].strip().title()} {parts[0].strip().title()}".strip()
    return name.title()


def skin_map_svg(m: SkinDoseMap | None, width: int = 520) -> Markup | None:
    """Static SVG heat map of the unrolled skin surface for printed reports (single-hue sequential scale)."""
    if m is None or not m.grid:
        return None
    grid = m.grid
    rows, cols = len(grid), len(grid[0])
    # keep only rows with dose, plus margin
    hot = [i for i, r in enumerate(grid) if any(r)]
    if not hot:
        return None
    r0, r1 = max(0, hot[0] - 5), min(rows, hot[-1] + 6)
    peak = max(max(r) for r in grid[r0:r1]) or 1
    cw = width / cols
    ch = max(3.0, cw * (m.dz_cm / (m.dtheta_deg * 3.14159 / 180 * ((m.phantom or {}).get("a_cm", 17) + (m.phantom or {}).get("b_cm", 11)) / 2)))
    h = (r1 - r0) * ch
    ramp = ["#cce3fd", "#b6d5f8", "#9dc8f7", "#84b9f3", "#6aabf1", "#519ced", "#338ced", "#257de0",
            "#2370cd", "#1b64be", "#1757ac", "#0f4a96", "#0e3d7e"]

    def color(v):
        return ramp[min(len(ramp) - 1, int(v / peak * len(ramp)))]

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{h + 34:.0f}" role="img" '
           f'aria-label="Estimated skin dose map, peak {peak / 1000:.2f} Gy">']
    for i in range(r0, r1):
        row = grid[i]
        for j, v in enumerate(row):
            if v <= 0:
                continue
            out.append(f'<rect x="{j * cw:.1f}" y="{(i - r0) * ch:.1f}" width="{cw + 0.3:.1f}" height="{ch + 0.3:.1f}" fill="{color(v)}"/>')
    out.append(f'<rect x="0" y="0" width="{width}" height="{h:.1f}" fill="none" stroke="#999" stroke-width="0.5"/>')
    for frac, lab in ((0.0, "Anterior"), (0.25, "Left"), (0.5, "Posterior"), (0.75, "Right"), (1.0, "Anterior")):
        x = frac * width
        anchor = "start" if frac == 0 else ("end" if frac == 1 else "middle")
        out.append(f'<line x1="{x:.1f}" y1="0" x2="{x:.1f}" y2="{h:.1f}" stroke="#bbb" stroke-width="0.5" stroke-dasharray="2,2"/>')
        out.append(f'<text x="{x:.1f}" y="{h + 14:.1f}" font-size="10" text-anchor="{anchor}" fill="#444">{lab}</text>')
    out.append(f'<text x="0" y="{h + 28:.1f}" font-size="10" fill="#444">Head at top · 1 cm rows · darkest = {peak / 1000:.2f} Gy</text>')
    out.append("</svg>")
    return Markup("".join(out))


def build_context(session: Session, study: Study, alert: Alert | None = None, user: str | None = None) -> dict:
    s = get_settings()
    skin_map = session.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == study.id))
    from datetime import timedelta

    since = study.study_datetime - timedelta(days=365)
    prior = session.scalars(
        select(Study).where(Study.patient_id == study.patient_id, Study.id != study.id,
                            Study.study_datetime >= since, Study.study_datetime <= study.study_datetime)
        .order_by(Study.study_datetime)
    ).all()
    patient: Patient = study.patient
    sp = study.standard_protocol
    psd = study.psd_gy
    events = [e for e in study.events] if study.modality == "CT" else []
    return {
        "facility": {"name": s.facility_name, "department": s.facility_department,
                     "physics_contact": s.physics_contact, "followup_contact": s.skin_followup_contact},
        "patient": {"name": patient.name.replace("^", " ").strip() if patient.name else None,
                    "name_display": _name_display(patient.name), "patient_id": patient.patient_id,
                    "birth_date": patient.birth_date, "sex": patient.sex},
        "study": study,
        "events": events,
        "organ_doses": [{"key": k, "label": lbl, "mgy": v} for k, lbl, v in
                        _sorted_organs((study.organ_doses or {}).get("organs_mgy", {}))],
        "device": study.device.label,
        "standard_protocol": sp.name if sp else None,
        "alert": alert,
        "skin_map": skin_map,
        "skin_map_svg": skin_map_svg(skin_map),
        "psd": psd,
        "band": skin_band(psd),
        "prior": prior,
        "body_area": _body_area(skin_map, study),
        "today": date.today().isoformat(),
        "today_long": date.today().strftime("%B %d, %Y"),
        "user": user,
        "fmt": fmt,
    }


TEMPLATE_FIELDS = [
    ("facility.name / .department / .physics_contact / .followup_contact", "From DOSETRACK_FACILITY_* settings"),
    ("patient.name, patient.name_display, patient.patient_id, patient.birth_date, patient.sex", "Patient"),
    ("study.study_datetime, study.procedure_name, study.study_description, study.accession_number, "
     "study.performing_physician, study.referring_physician, study.modality", "Study"),
    ("study.rp_dose_total_gy, study.dap_total_gycm2, study.fluoro_time_s, study.event_count", "Fluoroscopy dose"),
    ("study.dlp_total_mgycm, study.ctdivol_max_mgy, study.ctdivol_sum_mgy, study.ssde_max_mgy, study.wed_cm, "
     "study.effective_dose_msv, events", "CT dose"),
    ("organ_doses (list of label, mgy), study.effective_dose_icrp103_msv, study.organ_doses.uncertainty_pct",
     "CT organ dose"),
    ("psd, skin_map.peak_location, skin_map_svg, band.label, band.clinical, band.plain, body_area",
     "Skin dose (fluoroscopy)"),
    ("prior (list of studies in the previous 12 months), alert.title, alert.message", "History and alert"),
    ("device, standard_protocol, today, today_long, user, fmt(value)", "Other"),
]

_FORBIDDEN = re.compile(r"<\s*(script|iframe|object|embed|link|meta|base|form)\b|javascript:|\bon[a-z]+\s*=",
                        re.IGNORECASE)


def check_template(body: str) -> str | None:
    """Templates may contain HTML for layout, but nothing that runs code in the browser."""
    m = _FORBIDDEN.search(body or "")
    if m:
        return f"Not allowed in a template: '{m.group(0)}'. Use plain HTML for layout only."
    if len(body or "") > 100_000:
        return "Template is too long."
    return None


def render(body: str, context: dict) -> str:
    try:
        return _env.from_string(body).render(**context)
    except Exception as e:  # syntax errors, sandbox violations, undefined attributes
        raise TemplateError(f"{type(e).__name__}: {e}") from e


def generate(session: Session, template: LetterTemplate, study: Study, alert: Alert | None, user: str) -> GeneratedDocument:
    html = render(template.body, build_context(session, study, alert, user))
    doc = GeneratedDocument(
        patient_id=study.patient_id, study_id=study.id, alert_id=alert.id if alert else None,
        template_id=template.id, title=f"{template.name}: {study.study_datetime:%Y-%m-%d}",
        audience=template.audience, html=html, created_by=user, status="draft",
    )
    session.add(doc)
    session.flush()
    return doc


def preview_sample(session: Session, body: str) -> str:
    """Render a template against the most recent high-dose study (or any study) for the editor preview."""
    st = session.scalar(select(Study).where(Study.psd_gy.is_not(None)).order_by(Study.psd_gy.desc()).limit(1))
    st = st or session.scalar(select(Study).order_by(Study.id.desc()).limit(1))
    if st is None:
        return "<p>No studies yet to preview with.</p>"
    return render(body, build_context(session, st, None, "preview"))


__all__ = ["seed_templates", "generate", "render", "build_context", "skin_band", "skin_map_svg", "TemplateError",
           "preview_sample", "escape", "datetime"]
