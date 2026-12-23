"""Write the application log to data/logs/dosetrack.log (rotated) so a diagnostic bundle can include it."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_handler: RotatingFileHandler | None = None


def install_file_log() -> str | None:
    global _handler
    from .config import get_settings

    s = get_settings()
    if not s.log_to_file:
        return None
    path = s.log_dir / "dosetrack.log"
    if _handler is not None and _handler.baseFilename == str(path.resolve()):
        return str(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        h = RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
    except OSError:
        logging.getLogger(__name__).exception("Cannot open the log file %s", path)
        return None
    h.setFormatter(logging.Formatter(FORMAT))
    h.setLevel(logging.INFO)
    root = logging.getLogger()
    if _handler is not None:
        root.removeHandler(_handler)
        _handler.close()
    root.addHandler(h)
    if root.level > logging.INFO or root.level == logging.NOTSET:
        root.setLevel(logging.INFO)
    _handler = h
    return str(path)
