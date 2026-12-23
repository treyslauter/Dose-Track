"""Air-gapped mode: refuse every outbound network connection that is not to an internal address.

DoseTrack itself makes no calls to the internet (no telemetry, no update checks, no CDNs: every asset is
bundled). This guard makes that a property of the running process rather than a promise: with
DOSETRACK_AIRGAP=true (the default) a connection from any part of the program, including third-party
libraries, to an address that is not loopback, private (RFC 1918 / RFC 4193), link-local or listed in
DOSETRACK_EGRESS_ALLOW raises EgressBlocked before a packet leaves the machine.

It does not replace the firewall. Use both: inbound only from PACS and the hospital network, no outbound rule.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import threading
import time
import traceback
from collections import deque
from datetime import datetime

log = logging.getLogger(__name__)

_installed = False
_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex
_blocked: deque = deque(maxlen=50)
_blocked_total = 0
_lock = threading.Lock()
_allow_cache: tuple[float, str, list, set] | None = None
_local = threading.local()  # .probe = True while the self-test checks the guard (not counted as an attempt)


class EgressBlocked(ConnectionRefusedError):
    """Raised instead of connecting to an external address while air-gapped mode is on."""


def _allow_entries() -> tuple[list, set]:
    """(networks, ips) from DOSETRACK_EGRESS_ALLOW; host names are resolved and cached for 5 minutes."""
    global _allow_cache
    from .config import get_settings

    raw = get_settings().egress_allow or ""
    now = time.monotonic()
    if _allow_cache and _allow_cache[1] == raw and now - _allow_cache[0] < 300:
        return _allow_cache[2], _allow_cache[3]
    nets, ips = [], set()
    for item in (x.strip() for x in raw.split(",")):
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
            continue
        except ValueError:
            pass
        try:
            for info in socket.getaddrinfo(item, None):
                ips.add(info[4][0])
        except OSError:
            log.warning("DOSETRACK_EGRESS_ALLOW: cannot resolve %s", item)
    _allow_cache = (now, raw, nets, ips)
    return nets, ips


def is_internal(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    return a.is_loopback or a.is_private or a.is_link_local


def allowed(ip: str) -> bool:
    if is_internal(ip):
        return True
    nets, ips = _allow_entries()
    if ip in ips:
        return True
    try:
        a = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    return any(a in n for n in nets if n.version == a.version)


def host_status(host: str) -> tuple[str, list[str]]:
    """'internal' | 'allowed' | 'external' | 'unresolved' for a configured host, with its addresses."""
    if not host:
        return "unresolved", []
    try:
        addrs = sorted({i[4][0] for i in socket.getaddrinfo(host, None)})
    except OSError:
        return "unresolved", []
    if all(is_internal(a) for a in addrs):
        return "internal", addrs
    if all(allowed(a) for a in addrs):
        return "allowed", addrs
    return "external", addrs


def _check(sock, address) -> None:
    if sock.family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(address, tuple):
        return
    from .config import get_settings

    if not get_settings().airgap:
        return
    ip = str(address[0])
    try:  # a host name passed straight to connect(): check every address it resolves to
        ipaddress.ip_address(ip.split("%", 1)[0])
        targets = [ip]
    except ValueError:
        targets = [i[4][0] for i in socket.getaddrinfo(ip, address[1], sock.family)]
    bad = [t for t in targets if not allowed(t)]
    if not bad:
        return
    if getattr(_local, "probe", False):
        raise EgressBlocked(f"Air-gapped mode: outbound connection to {bad[0]}:{address[1]} blocked (self-test)")
    global _blocked_total
    caller = ""
    for fr in reversed(traceback.extract_stack(limit=12)[:-3]):
        if "dosetrack" in fr.filename or "site-packages" in fr.filename:
            caller = f"{fr.filename.rsplit('/', 2)[-2]}/{fr.filename.rsplit('/', 1)[-1]}:{fr.lineno}"
            break
    with _lock:
        _blocked_total += 1
        _blocked.append({"at": datetime.now().isoformat(timespec="seconds"), "dest": f"{bad[0]}:{address[1]}",
                         "caller": caller})
    log.warning("Air-gapped mode blocked an outbound connection to %s:%s (%s)", bad[0], address[1], caller)
    raise EgressBlocked(f"Air-gapped mode: outbound connection to {bad[0]}:{address[1]} blocked "
                        f"(add it to DOSETRACK_EGRESS_ALLOW if it is an internal service)")


def _connect(self, address):
    _check(self, address)
    return _orig_connect(self, address)


def _connect_ex(self, address):
    _check(self, address)
    return _orig_connect_ex(self, address)


class probe:
    """Context manager for the self-test: a blocked connection inside it is not logged or counted."""

    def __enter__(self):
        _local.probe = True

    def __exit__(self, *exc):
        _local.probe = False


def install() -> bool:
    """Install the guard for this process (idempotent). The setting is read on every connection."""
    global _installed
    if not _installed:
        socket.socket.connect = _connect
        socket.socket.connect_ex = _connect_ex
        _installed = True
    return _installed


def status() -> dict:
    from .config import get_settings

    s = get_settings()
    with _lock:
        recent = list(_blocked)[::-1]
    return {"airgap": s.airgap, "installed": _installed, "allow": s.egress_allow, "blocked_total": _blocked_total,
            "recent": recent}
