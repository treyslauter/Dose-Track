"""TLS contexts for DICOM (receiver and PACS client). TLS 1.2+ only, per HIPAA transmission-security guidance."""

from __future__ import annotations

import ssl

from .config import get_settings


def server_context() -> ssl.SSLContext:
    s = get_settings()
    if not (s.scp_tls_cert and s.scp_tls_key):
        raise RuntimeError("DICOM TLS is enabled but DOSETRACK_SCP_TLS_CERT / _KEY are not set")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(s.scp_tls_cert, s.scp_tls_key)
    if s.scp_tls_ca:
        ctx.load_verify_locations(s.scp_tls_ca)
    ctx.verify_mode = ssl.CERT_REQUIRED if s.scp_tls_require_client_cert else (
        ssl.CERT_OPTIONAL if s.scp_tls_ca else ssl.CERT_NONE)
    return ctx


def client_context() -> ssl.SSLContext:
    """Context for connecting to PACS: verifies the PACS certificate, presents ours if configured."""
    s = get_settings()
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=s.scp_tls_ca or None)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if s.scp_tls_cert and s.scp_tls_key:
        ctx.load_cert_chain(s.scp_tls_cert, s.scp_tls_key)
    return ctx
