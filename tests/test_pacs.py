"""PACS query/retrieve against a simulated PACS (pynetdicom), over plain DICOM and DICOM-TLS."""

import random
import socket
import subprocess
from datetime import date, datetime

import pytest
from pynetdicom import AE, evt
from pynetdicom.sop_class import (
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelGet,
    StudyRootQueryRetrieveInformationModelMove,
)
from sqlalchemy import func, select

from dosetrack.demo import DEVICES, make_ct_rdsr, make_fluoro_rdsr
from dosetrack.rdsr.codes import RDSR_SOP_CLASSES


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class FakePacs:
    def __init__(self, instances, dest_port, ssl_context=None):
        self.instances = instances
        self.dest_port = dest_port
        self.port = free_port()
        ae = AE(ae_title="FAKEPACS")
        for c in (StudyRootQueryRetrieveInformationModelFind, StudyRootQueryRetrieveInformationModelGet,
                  StudyRootQueryRetrieveInformationModelMove):
            ae.add_supported_context(c)
        for uid in RDSR_SOP_CLASSES:
            ae.add_supported_context(uid, scu_role=True, scp_role=True)
            ae.add_requested_context(uid)
        from pynetdicom.sop_class import Verification
        ae.add_supported_context(Verification)
        self.ae = ae
        self.server = ae.start_server(("127.0.0.1", self.port), block=False, ssl_context=ssl_context, evt_handlers=[
            (evt.EVT_C_FIND, self.on_find), (evt.EVT_C_GET, self.on_get), (evt.EVT_C_MOVE, self.on_move)])

    def _match(self, q):
        out = []
        for ds in self.instances:
            if q.get("StudyDate") and ds.StudyDate != q.StudyDate:
                continue
            if q.get("ModalitiesInStudy") and q.ModalitiesInStudy not in ds._mods:
                continue
            if q.get("StudyInstanceUID") and ds.StudyInstanceUID != q.StudyInstanceUID:
                continue
            if q.get("Modality") and ds.Modality != q.Modality:
                continue
            if q.get("SeriesInstanceUID") and ds.SeriesInstanceUID != q.SeriesInstanceUID:
                continue
            if q.get("SOPInstanceUID") and ds.SOPInstanceUID != q.SOPInstanceUID:
                continue
            out.append(ds)
        return out

    def on_find(self, event):
        from pydicom.dataset import Dataset
        q = event.identifier
        seen = set()
        for ds in self._match(q):
            r = Dataset()
            r.QueryRetrieveLevel = q.QueryRetrieveLevel
            if q.QueryRetrieveLevel == "STUDY":
                key = ds.StudyInstanceUID
            elif q.QueryRetrieveLevel == "SERIES":
                key = ds.SeriesInstanceUID
                r.SeriesInstanceUID, r.Modality = ds.SeriesInstanceUID, ds.Modality
            else:
                key = ds.SOPInstanceUID
                r.SeriesInstanceUID, r.SOPInstanceUID, r.SOPClassUID = ds.SeriesInstanceUID, ds.SOPInstanceUID, ds.SOPClassUID
            if key in seen:
                continue
            seen.add(key)
            r.StudyInstanceUID = ds.StudyInstanceUID
            yield 0xFF00, r

    def on_get(self, event):
        m = self._match(event.identifier)
        yield len(m)
        for ds in m:
            yield 0xFF00, ds

    def on_move(self, event):
        m = self._match(event.identifier)
        yield ("127.0.0.1", self.dest_port)
        yield len(m)
        for ds in m:
            yield 0xFF00, ds

    def stop(self):
        self.server.shutdown()


def _instances():
    rng = random.Random(3)
    out = []
    for i, (fn, kw, mods) in enumerate([
        (make_ct_rdsr, dict(exam="head", scale=2.5), ["CT", "SR"]),
        (make_ct_rdsr, dict(exam="chest"), ["CT", "SR"]),
        (make_fluoro_rdsr, dict(target_kar_gy=1.2, fluoro_min=10, desc="ERCP"), ["RF", "SR"]),
    ]):
        p = dict(id=f"PACS{i}", name=f"Pacs^{i}", dob=date(1970, 1, 1), sex="F")
        dev = DEVICES[3] if fn is make_ct_rdsr else DEVICES[2]
        ds = fn(p, datetime(2026, 11, 2, 9 + i), dev, rng=rng, **kw)
        ds._mods = mods
        out.append(ds)
    return out


@pytest.fixture()
def pacs_env(db, monkeypatch):
    from dosetrack.config import get_settings
    recv_port = free_port()
    monkeypatch.setenv("DOSETRACK_SCP_PORT", str(recv_port))
    monkeypatch.setenv("DOSETRACK_PACS_AE_TITLE", "FAKEPACS")
    monkeypatch.setenv("DOSETRACK_PACS_HOST", "127.0.0.1")
    get_settings.cache_clear()
    return recv_port


def _count(db):
    from dosetrack.models import Study
    with db.session_scope() as s:
        return s.scalar(select(func.count(Study.id)))


@pytest.mark.parametrize("mode", ["get", "move"])
def test_query_retrieve(pacs_env, db, monkeypatch, mode):
    from dosetrack.config import get_settings
    from dosetrack.pacs import run_query
    from dosetrack.scp import start_listeners

    insts = _instances()
    pacs = FakePacs(insts, dest_port=pacs_env)
    monkeypatch.setenv("DOSETRACK_PACS_PORT", str(pacs.port))
    monkeypatch.setenv("DOSETRACK_PACS_RETRIEVE", mode)
    get_settings.cache_clear()
    servers = start_listeners() if mode == "move" else []
    try:
        r = run_query(date(2026, 11, 2), date(2026, 11, 2), "test")
        assert (r.studies, r.found, r.retrieved, r.failed) == (3, 3, 3, 0), r.errors
        assert _count(db) == 3
        r2 = run_query(date(2026, 11, 1), date(2026, 11, 3), "test")  # second run: nothing new to fetch
        assert (r2.found, r2.already_have, r2.retrieved) == (3, 3, 0)
    finally:
        pacs.stop()
        for s in servers:
            s.shutdown()


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    d = tmp_path_factory.mktemp("pki")
    run = lambda *a: subprocess.run(a, cwd=d, check=True, capture_output=True)  # noqa: E731
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days",
        "2", "-subj", "/CN=Test CA", "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-addext", "subjectKeyIdentifier=hash")
    for name in ("server", "client"):
        run("openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key", "-out", f"{name}.csr",
            "-subj", "/CN=127.0.0.1")
        (d / "ext.cnf").write_text("subjectAltName=IP:127.0.0.1\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
                                   "extendedKeyUsage=serverAuth,clientAuth\nauthorityKeyIdentifier=keyid\n"
                                   "basicConstraints=CA:FALSE\n")
        run("openssl", "x509", "-req", "-in", f"{name}.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
            "-out", f"{name}.pem", "-days", "2", "-extfile", "ext.cnf")
    return d


def test_tls_receiver_and_pacs(pacs_env, db, monkeypatch, certs):
    """DoseTrack's TLS receiver accepts a TLS client; the PACS client verifies a TLS PACS."""
    import ssl

    from dosetrack.config import get_settings
    from dosetrack.pacs import run_query
    from dosetrack.scp import start_listeners

    tls_port = free_port()
    for k, v in {"SCP_TLS_ENABLED": "true", "SCP_PLAIN_ENABLED": "false", "SCP_TLS_PORT": str(tls_port),
                 "SCP_TLS_CERT": str(certs / "server.pem"), "SCP_TLS_KEY": str(certs / "server.key"),
                 "SCP_TLS_CA": str(certs / "ca.pem"), "SCP_TLS_REQUIRE_CLIENT_CERT": "true"}.items():
        monkeypatch.setenv("DOSETRACK_" + k, v)
    get_settings.cache_clear()
    servers = start_listeners()
    try:
        # 1) a modality/PACS pushes over TLS with a client certificate
        cctx = ssl.create_default_context(cafile=str(certs / "ca.pem"))
        cctx.load_cert_chain(str(certs / "client.pem"), str(certs / "client.key"))
        ae = AE(ae_title="MODTLS")
        for uid in RDSR_SOP_CLASSES:
            ae.add_requested_context(uid)
        assoc = ae.associate("127.0.0.1", tls_port, ae_title="DOSETRACK", tls_args=(cctx, "127.0.0.1"))
        assert assoc.is_established
        ds = _instances()[2]
        assert assoc.send_c_store(ds).Status == 0
        assoc.release()
        # without a client certificate the TLS handshake is refused
        nctx = ssl.create_default_context(cafile=str(certs / "ca.pem"))
        assoc2 = ae.associate("127.0.0.1", tls_port, ae_title="DOSETRACK", tls_args=(nctx, "127.0.0.1"))
        assert not assoc2.is_established
        assert _count(db) == 1

        # 2) query/retrieve against a PACS that only speaks TLS
        sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sctx.load_cert_chain(str(certs / "server.pem"), str(certs / "server.key"))
        pacs = FakePacs(_instances()[:2], dest_port=0, ssl_context=sctx)
        monkeypatch.setenv("DOSETRACK_PACS_PORT", str(pacs.port))
        monkeypatch.setenv("DOSETRACK_PACS_TLS", "true")
        monkeypatch.setenv("DOSETRACK_PACS_RETRIEVE", "get")
        get_settings.cache_clear()
        try:
            r = run_query(date(2026, 11, 2), date(2026, 11, 2), "test")
            assert r.retrieved == 2, r.errors
        finally:
            pacs.stop()
        assert _count(db) == 3
    finally:
        for s in servers:
            s.shutdown()
