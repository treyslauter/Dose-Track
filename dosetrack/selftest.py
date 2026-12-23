"""Built-in self-test: synthetic dose reports through the whole pipeline, in a throw-away database.

Runs automatically the first time a new version starts, after `dosetrack update install`, and on demand
(System → Health, or `dosetrack selftest`). It never touches the live database or the RDSR archive, makes no
network connection and uses no patient data.
"""

from __future__ import annotations

import logging
import math
import random
import tempfile
import time
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from . import __version__

log = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent


def _step(results, name, fn):
    t = time.perf_counter()
    try:
        detail = fn()
        ok = True
    except AssertionError as e:
        ok, detail = False, f"check failed: {e}"
    except Exception as e:
        log.exception("Self-test step %s", name)
        ok, detail = False, f"{type(e).__name__}: {e}"
    results.append({"name": name, "ok": ok, "detail": str(detail or ""), "ms": round((time.perf_counter() - t) * 1000)})
    return ok


def run_selftest() -> list[dict]:
    from pydicom import dcmread

    from . import db as dbmod
    from .demo import DEVICES, make_ct_rdsr, make_fluoro_rdsr
    from .ingest import ingest_dataset
    from .models import Alert, SkinDoseMap, Study
    from .rdsr.parser import parse_dataset
    from .seed import seed_all

    results: list[dict] = []
    tmp = tempfile.TemporaryDirectory(prefix="dosetrack-selftest-")
    eng = dbmod._make_engine(f"sqlite:///{tmp.name}/selftest.db")
    S = sessionmaker(bind=eng, expire_on_commit=False, future=True)
    rng = random.Random(1234)
    now = datetime.now().replace(microsecond=0) - timedelta(hours=1)
    pt_ct = dict(id="SELFTEST-CT", name="SELFTEST^CT", dob=date(1970, 1, 1), sex="M", weight=80)
    pt_xa = dict(id="SELFTEST-XA", name="SELFTEST^XA", dob=date(1960, 6, 1), sex="F", weight=70)
    ctx: dict = {}

    def schema():
        from .models import Base  # noqa: F401

        dbmod.Base.metadata.create_all(eng)
        dbmod.add_missing_columns(eng)
        with S() as s:
            added = seed_all(s)
            s.commit()
        return "tables created; seeded " + ", ".join(f"{v} {k}" for k, v in added.items())

    def reference_values():
        from .dosimetry import k_factor
        from .ssde import conversion_factor

        # AAPM Report 96 adult k-factors and AAPM Report 204/220/293 conversion factors, computed independently
        checks = [(k_factor("chest", 40), 0.014), (k_factor("head", 40), 0.0021),
                  (conversion_factor(30, "body", False), 3.704369 * math.exp(-0.03671937 * 30)),
                  (conversion_factor(16, "head", True), 1.9852 * math.exp(-0.0486 * 16))]
        for got, want in checks:
            assert got is not None and abs(got - want) <= 1e-4 * max(1, want), f"{got} != {want}"
        return "AAPM 96 k-factors, AAPM 204/220/293 size conversion factors"

    def parse_ct():
        ds = make_ct_rdsr(pt_ct, now, DEVICES[3], exam="abdpel", rng=rng, wed_cm=30.0)
        buf = BytesIO()
        ds.save_as(buf, enforce_file_format=True) if _pydicom3() else ds.save_as(buf, write_like_original=False)
        ds = dcmread(BytesIO(buf.getvalue()))
        rep = parse_dataset(ds)
        assert rep.kind == "ct", rep.kind
        total = sum(e.dlp_mgycm or 0 for e in rep.events)
        assert rep.dlp_total_mgycm and abs(total - rep.dlp_total_mgycm) / rep.dlp_total_mgycm < 0.02, \
            f"sum of series DLP {total:.1f} vs reported total {rep.dlp_total_mgycm}"
        ctx["ct"] = ds
        return f"{len(rep.events)} series, DLP {rep.dlp_total_mgycm:.0f} mGy·cm"

    def ingest_ct():
        with S() as s:
            res = ingest_dataset(ctx["ct"], "selftest", session=s, archive=False)
            s.commit()
            assert res.status == "stored", res.detail
            st = s.get(Study, res.study_id)
            assert st.ctdivol_max_mgy and st.dlp_total_mgycm, "no CTDIvol / DLP"
            assert st.effective_dose_msv and 0.1 < st.effective_dose_msv < 50, f"E = {st.effective_dose_msv}"
            assert st.ssde_max_mgy and st.ssde_max_mgy > st.ctdivol_max_mgy * 0.9, f"SSDE {st.ssde_max_mgy}"
            assert st.organ_doses, "no organ doses"
            again = ingest_dataset(ctx["ct"], "selftest", session=s, archive=False)
            assert again.status == "duplicate", f"re-sent report was {again.status}"
            return (f"CTDIvol {st.ctdivol_max_mgy:.1f} mGy, SSDE {st.ssde_max_mgy:.1f} mGy, "
                    f"E {st.effective_dose_msv:.1f} mSv, organ doses calculated; re-sent report detected as duplicate")

    def ct_alert():
        ds = make_ct_rdsr(pt_ct, now + timedelta(minutes=30), DEVICES[3], exam="head", scale=4.0, rng=rng)
        with S() as s:
            res = ingest_dataset(ds, "selftest", session=s, archive=False)
            s.commit()
            st = s.get(Study, res.study_id)
            n = len(res.new_alert_ids or [])
            assert n >= 1, f"head CTDIvol {st.ctdivol_max_mgy:.0f} mGy raised no alert"
            titles = [s.get(Alert, a).title for a in res.new_alert_ids]
            return f"head CTDIvol {st.ctdivol_max_mgy:.0f} mGy raised {n} alert(s): {titles[0]}"

    def fluoro():
        ds = make_fluoro_rdsr(pt_xa, now, DEVICES[0], target_kar_gy=6.0, fluoro_min=40, desc="Embolization",
                              rng=rng)
        with S() as s:
            res = ingest_dataset(ds, "selftest", session=s, archive=False)
            s.commit()
            assert res.status == "stored", res.detail
            st = s.get(Study, res.study_id)
            assert st.rp_dose_total_gy and st.rp_dose_total_gy > 5, f"Ka,r {st.rp_dose_total_gy}"
            m = s.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == st.id))
            assert m is not None and st.psd_gy, "no skin dose map / peak skin dose"
            n = len(res.new_alert_ids or [])
            assert n >= 1, "Ka,r above 5 Gy raised no alert (NCRP 168)"
            return f"Ka,r {st.rp_dose_total_gy:.1f} Gy, PSD {st.psd_gy:.1f} Gy, {n} alert(s)"

    def deidentify():
        from .deid import Scrubber, deidentify_dataset

        ds = ctx["ct"].copy() if hasattr(ctx["ct"], "copy") else dcmread(BytesIO(_bytes(ctx["ct"])))
        sc = Scrubber(key=b"k" * 32)
        before = parse_dataset(ds).dlp_total_mgycm
        deidentify_dataset(ds, sc)
        raw = _bytes(ds)
        for bad in (b"SELFTEST^CT", b"SELFTEST-CT", b"19700101"):
            assert bad not in raw, f"{bad!r} still present"
        after = parse_dataset(dcmread(BytesIO(raw))).dlp_total_mgycm
        assert abs(after - before) < 1e-6, "dose values changed"
        return "PS3.15 profile removed name, ID, birth date; dose values unchanged"

    def web_assets():
        from .web.app import templates

        static = HERE / "web" / "static"
        for f in ("chart.umd.min.js", "style.css", "charts.js", "skinmap.js"):
            assert (static / f).stat().st_size > 0, f"missing {f}"
        env = templates.env
        names = env.list_templates(extensions=["html"])
        for n in names:
            env.get_template(n)
        ext = []
        for p in list((HERE / "web" / "templates").glob("*.html")) + list(static.glob("*.css")):
            txt = p.read_text(encoding="utf-8", errors="ignore")
            for tag in ('<script src="http', "<link rel=\"stylesheet\" href=\"http", "@import url(http"):
                if tag in txt:
                    ext.append(p.name)
        assert not ext, "external assets referenced in " + ", ".join(ext)
        return f"{len(names)} templates compile; every script and stylesheet is served locally"

    def airgap():
        import socket

        from . import egress
        from .config import get_settings

        if not get_settings().airgap:
            return "air-gapped mode is off (DOSETRACK_AIRGAP=false): skipped"
        egress.install()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        try:
            with egress.probe():
                sock.connect(("1.1.1.1", 9))
            raise AssertionError("an outbound connection to 1.1.1.1 was not blocked")
        except egress.EgressBlocked:
            pass
        finally:
            sock.close()
        return "outbound connection to a public address refused before leaving the server"

    if _step(results, "Database schema and seed data", schema):
        _step(results, "Reference values (AAPM 96 / 204 / 220 / 293)", reference_values)
        if _step(results, "Parse a synthetic CT dose report", parse_ct):
            _step(results, "Store CT: CTDIvol, SSDE, E, organ dose, duplicates", ingest_ct)
            _step(results, "De-identify a dose report (PS3.15)", deidentify)
        _step(results, "CT notification alert", ct_alert)
        _step(results, "Fluoroscopy: Ka,r, skin dose map, NCRP 168 alert", fluoro)
    _step(results, "Web pages and bundled assets", web_assets)
    _step(results, "Air-gapped mode blocks outbound connections", airgap)
    eng.dispose()
    tmp.cleanup()
    return results


def _pydicom3() -> bool:
    import pydicom

    return int(pydicom.__version__.split(".")[0]) >= 3


def _bytes(ds) -> bytes:
    buf = BytesIO()
    if _pydicom3():
        ds.save_as(buf, enforce_file_format=True)
    else:
        ds.save_as(buf, write_like_original=False)
    return buf.getvalue()


def run_and_record(trigger: str) -> "SelfTestRun":  # noqa: F821
    from .db import session_scope
    from .models import SelfTestRun

    t0 = datetime.now()
    tic = time.perf_counter()
    results = run_selftest()
    run = SelfTestRun(version=__version__, trigger=trigger[:64], passed=all(r["ok"] for r in results),
                      results=results, started_at=t0, duration_s=round(time.perf_counter() - tic, 2))
    with session_scope() as s:
        s.add(run)
    (log.info if run.passed else log.error)("Self-test %s: %d/%d steps passed", "passed" if run.passed else "FAILED",
                                            sum(r["ok"] for r in results), len(results))
    return run


def run_if_new_version() -> None:
    """At start-up: run once for each new version (in the background so start-up is not delayed)."""
    import threading

    from .db import session_scope
    from .models import SelfTestRun

    with session_scope() as s:
        done = s.scalar(select(SelfTestRun.id).where(SelfTestRun.version == __version__).limit(1))
    if done:
        return
    threading.Thread(target=lambda: run_and_record("startup-new-version"), daemon=True, name="selftest").start()
