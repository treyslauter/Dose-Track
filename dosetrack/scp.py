"""DICOM receiver (Storage SCP + Verification) so modalities, dose-management gateways or PACS can push RDSRs.

Configure the modality / PACS auto-forward rule with:  AE title = DOSETRACK_SCP_AE_TITLE, port = DOSETRACK_SCP_PORT.
"""

from __future__ import annotations

import logging

from pynetdicom import AE, ALL_TRANSFER_SYNTAXES, evt
from pynetdicom.sop_class import Verification

from .config import get_settings
from .ingest import ingest_dataset
from .rdsr.codes import RDSR_SOP_CLASSES
from .screenocr import SC_CLASSES
from .ssde import CT_IMAGE_CLASSES

log = logging.getLogger(__name__)


def _handle_store(event):
    s = get_settings()
    calling = event.assoc.requestor.ae_title
    calling = calling.decode() if isinstance(calling, bytes) else str(calling)
    calling = calling.strip()
    if s.allowed_aes and calling not in s.allowed_aes:
        log.warning("Rejected C-STORE from unknown AE %s", calling)
        return 0xA801  # Refused: move destination unknown / not authorised
    try:
        ds = event.dataset
        ds.file_meta = event.file_meta
        cls = str(ds.get("SOPClassUID", ""))
        if cls in CT_IMAGE_CLASSES or cls in SC_CLASSES:
            from .db import session_scope
            from .fallback import handle_image
            from .screenocr import is_dose_screen

            # v0.16: dose screens and image headers for units with no dose report
            if s.image_dose_fallback or s.dose_screens:
                with session_scope() as db:
                    status, detail = handle_image(db, ds, f"scp:{calling}")
                log.info("Image from %s (no dose report fallback): %s %s", calling, status, detail)
            if cls in CT_IMAGE_CLASSES and s.wed_from_images and not is_dose_screen(ds):
                # CT image: measure patient size for SSDE, then discard (pixels are never stored)
                from .ssde import ingest_ct_image

                with session_scope() as db:
                    status, detail = ingest_ct_image(db, ds, f"scp:{calling}")
                log.info("CT image from %s for WED: %s %s", calling, status, detail)
            return 0x0000
        res = ingest_dataset(ds, f"scp:{calling}")
        log.info("C-STORE from %s: %s %s", calling, res.status, res.detail)
    except Exception:
        # The object is still acknowledged so the sender does not retry forever; the failure is logged.
        log.exception("Failed to ingest object from %s", calling)
    return 0x0000


def _handle_echo(event):
    return 0x0000


def build_ae() -> AE:
    s = get_settings()
    ae = AE(ae_title=s.scp_ae_title)
    ae.maximum_pdu_size = 0
    for uid in RDSR_SOP_CLASSES:
        ae.add_supported_context(uid, ALL_TRANSFER_SYNTAXES)
    if s.wed_from_images or s.image_dose_fallback or s.dose_screens:
        for uid in CT_IMAGE_CLASSES:
            ae.add_supported_context(uid, ALL_TRANSFER_SYNTAXES)
    if s.dose_screens:
        for uid in sorted(SC_CLASSES):
            ae.add_supported_context(uid, ALL_TRANSFER_SYNTAXES)
    ae.add_supported_context(Verification)
    return ae


HANDLERS = [(evt.EVT_C_STORE, _handle_store), (evt.EVT_C_ECHO, _handle_echo)]


def start_listeners() -> list:
    """Start the plain and/or TLS listeners (non-blocking). Returns the server objects."""
    s = get_settings()
    servers = []
    if s.scp_plain_enabled:
        log.info("DICOM receiver %s listening on %s:%s", s.scp_ae_title, s.scp_bind, s.scp_port)
        servers.append(build_ae().start_server((s.scp_bind, s.scp_port), block=False, evt_handlers=HANDLERS))
    if s.scp_tls_enabled:
        from .tls import server_context

        log.info("DICOM-TLS receiver %s listening on %s:%s", s.scp_ae_title, s.scp_bind, s.scp_tls_port)
        servers.append(build_ae().start_server((s.scp_bind, s.scp_tls_port), block=False, evt_handlers=HANDLERS,
                                               ssl_context=server_context()))
    if not servers:
        raise RuntimeError("Both DICOM listeners are disabled (scp_plain_enabled and scp_tls_enabled are false)")
    return servers


def run_scp(block: bool = True):
    servers = start_listeners()
    if not block:
        return servers
    import time

    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:  # pragma: no cover
        for srv in servers:
            srv.shutdown()
