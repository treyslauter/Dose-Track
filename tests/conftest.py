import os
import sys
from pathlib import Path

import pytest

# Background jobs off in tests (they would start with every TestClient)
os.environ.setdefault("DOSETRACK_HEALTH_CHECK_MINUTES", "0")
os.environ.setdefault("DOSETRACK_SELFTEST_ON_STARTUP", "false")
os.environ.setdefault("DOSETRACK_DRIFT_CHECK_HOURS", "0")
os.environ.setdefault("DOSETRACK_LOG_TO_FILE", "false")
os.environ.setdefault("DOSETRACK_REPORT_DAY", "-1")
os.environ.setdefault("DOSETRACK_FALLBACK_SWEEP_MINUTES", "0")
os.environ.setdefault("DOSETRACK_CONSULT_DIGEST_CHECK_MINUTES", "0")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """A fresh SQLite database + data dir per test."""
    monkeypatch.setenv("DOSETRACK_DATABASE_URL", f"sqlite:///{tmp_path}/t.db")
    monkeypatch.setenv("DOSETRACK_DATA_DIR", str(tmp_path / "data"))
    from dosetrack.config import get_settings

    get_settings.cache_clear()
    from dosetrack import db as dbmod
    from dosetrack.seed import seed_all

    dbmod.init_engine()
    dbmod.create_all()
    with dbmod.session_scope() as s:
        seed_all(s)
    from dosetrack import chartbuilder, codealias

    codealias.invalidate()  # per-process caches must not leak between test databases
    chartbuilder.reset_extras()
    if "dosetrack.web.app" in sys.modules:
        sys.modules["dosetrack.web.app"]._SITE_CACHE["t"] = 0.0  # hospital list, cached for a minute
    yield dbmod
    get_settings.cache_clear()


# Optional: real vendor RDSRs (e.g. the OpenREM test files). Point DOSETRACK_SAMPLES at a folder of .dcm files.
SAMPLES = Path(os.environ.get("DOSETRACK_SAMPLES", "/nonexistent"))
sample_files = sorted(SAMPLES.glob("*RDSR*.dcm")) if SAMPLES.is_dir() else []
