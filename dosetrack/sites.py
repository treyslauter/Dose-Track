"""Multiple sites (v0.14).

Two kinds of "site", both kept inside the network:

1. Hospitals served by this DoseTrack server. Each scanner's Institution Name (from its dose reports, editable on
   the Devices page) is its site. The site switcher in the header narrows the review queue, alerts, studies,
   scorecards and reports to one hospital, or shows all.

2. Other DoseTrack servers (a consulting physicist's other hospitals). They are never connected to this one.
   Each site exports its de-identified monthly summary (System → Health, or `dosetrack summary-export`): aggregate
   numbers only, small counts shown as "<11". The physicist carries the file over and imports it here. The
   roll-up page compares the sites month by month. Nothing patient-level is imported, and nothing is sent.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import Device, SiteSummary

MAX_IMPORT_BYTES = 5 * 1024 * 1024


def institutions(db: Session) -> list[str]:
    return sorted({(d.institution or "").strip() for d in db.scalars(select(Device)) if (d.institution or "").strip()})


def device_ids(db: Session, site: str | None) -> list[int] | None:
    """Device ids for a site, or None for all sites."""
    if not site:
        return None
    return [d.id for d in db.scalars(select(Device)) if (d.institution or "").strip() == site]


# ----------------------------------------------------------------------------- roll-up of other sites


class ImportError_(ValueError):
    pass


def _num(v):
    return v if isinstance(v, (int, float)) else None


def parse_summary_zip(data: bytes) -> tuple[dict, str]:
    """Check a summary zip from `dosetrack summary-export` and return (summary, sha256 of summary.json)."""
    if len(data) > MAX_IMPORT_BYTES:
        raise ImportError_("File too large for a monthly summary")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ImportError_("Not a zip file. Choose the dosetrack-summary-YYYY-MM.zip that the other site exported.")
    names = z.namelist()
    man_n = next((n for n in names if n.endswith("/MANIFEST.json")), None)
    sum_n = next((n for n in names if n.endswith("/summary.json")), None)
    if not man_n or not sum_n:
        raise ImportError_("This zip is not a DoseTrack monthly summary (MANIFEST.json and summary.json missing)")
    manifest = json.loads(z.read(man_n))
    raw = z.read(sum_n)
    digest = hashlib.sha256(raw).hexdigest()
    entry = next((f for f in manifest.get("files", []) if f.get("name") == "summary.json"), None)
    if not entry or entry.get("sha256") != digest:
        raise ImportError_("summary.json does not match its checksum in MANIFEST.json: the file was changed")
    summary = json.loads(raw)
    if summary.get("product") != "DoseTrack" or not re.fullmatch(r"\d{4}-\d{2}", str(summary.get("month", ""))):
        raise ImportError_("Not a DoseTrack monthly summary")
    # belt and braces: a summary never carries patient-level fields
    text = raw.decode("utf-8", "replace").lower()
    for bad in ('"patient_id"', '"patient_name"', '"accession', '"study_instance_uid"', '"birth'):
        if bad in text:
            raise ImportError_("The file contains patient-level fields and was not imported")
    return summary, digest


def import_summary(db: Session, data: bytes, site_label: str, username: str) -> SiteSummary:
    label = re.sub(r"[^\w .&'()-]", "", (site_label or "").strip())[:64]
    if not label:
        raise ImportError_("Give the site a name, e.g. 'Hospital B'")
    summary, digest = parse_summary_zip(data)
    row = db.scalars(select(SiteSummary).where(SiteSummary.site_label == label,
                                               SiteSummary.month == summary["month"])).first()
    if row is None:
        row = SiteSummary(site_label=label, month=summary["month"], summary=summary, sha256=digest)
        db.add(row)
    row.summary, row.sha256, row.source_version, row.imported_by = summary, digest, summary.get("version"), username
    db.flush()
    return row


def _exams_total(s: dict) -> int | None:
    tot, approx = 0, False
    for r in s.get("exams_by_scanner", []):
        for k, v in r.items():
            if k == "scanner":
                continue
            if isinstance(v, (int, float)):
                tot += v
            else:
                approx = True
    return tot if (tot or not approx) else None


def _alerts_total(s: dict) -> int | None:
    vals = [r.get("raised") for r in s.get("alerts", [])]
    if any(not isinstance(v, (int, float)) for v in vals):
        known = sum(v for v in vals if isinstance(v, (int, float)))
        return known or None  # lower bound when some cells are suppressed
    return sum(vals)


def site_row(s: dict) -> dict:
    ex = s["exams_total"] if isinstance(s.get("exams_total"), int) else _exams_total(s)
    al = s["alerts_total"] if isinstance(s.get("alerts_total"), int) else _alerts_total(s)
    ct = s.get("ct_protocols", [])
    ratios = [r["p75_over_drl"] for r in ct if _num(r.get("p75_over_drl"))]
    fl = s.get("fluoro_protocols", [])
    srdl = sum(v for v in (r.get("kar_over_5gy") for r in fl) if isinstance(v, (int, float)))
    srdl_supp = any(isinstance(r.get("kar_over_5gy"), str) for r in fl)
    cms = s.get("cms1074_estimate") or {}
    return {"exams": ex, "alerts": al,
            "alerts_per_100": round(100 * al / ex, 2) if (ex and al is not None and ex >= 11) else None,
            "ct_protocols_over_drl": sum(r > 1 for r in ratios), "ct_protocols_compared": len(ratios),
            "worst_p75_over_drl": max(ratios) if ratios else None,
            "srdl": srdl, "srdl_suppressed": srdl_supp, "cms_rate": cms.get("rate_pct"),
            "drift": len(s.get("drift_signals", [])), "version": s.get("version")}


def rollup(db: Session) -> dict:
    rows = list(db.scalars(select(SiteSummary).order_by(SiteSummary.site_label, SiteSummary.month)))
    sites = sorted({r.site_label for r in rows})
    months = sorted({r.month for r in rows})
    grid = {(r.site_label, r.month): site_row(r.summary) for r in rows}
    latest = {}
    for r in rows:
        latest[r.site_label] = r
    # CT protocols compared across sites (latest month of each site): p75 CTDIvol / DRL
    proto = defaultdict(dict)
    for site, r in latest.items():
        for p in r.summary.get("ct_protocols", []):
            if _num(p.get("ctdivol_p75")):
                proto[p["protocol"]][site] = {"p75": p["ctdivol_p75"], "ratio": p.get("p75_over_drl"),
                                              "drl": p.get("drl_ctdivol"), "exams": p.get("exams")}
    common = sorted(proto.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:25]
    return {"sites": sites, "months": months, "grid": grid, "latest": latest, "protocols": common, "rows": rows}
