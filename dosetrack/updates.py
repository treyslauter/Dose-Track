"""Signed offline update packages: no internet pull, no remote access.

The developer signs a package with an Ed25519 private key that never leaves their machine; the site
installs it only if the signature matches a public key the site's IT put in DOSETRACK_UPDATE_TRUSTED_KEYS.
A key inside the package is never trusted.

Package (.dtupdate, a zip):
    update.json        manifest: product, version, created, notes, every payload file with size and SHA-256
    update.sig         Ed25519 signature of update.json (base64)
    payload/           dosetrack-<version>-py3-none-any.whl and the wheels it depends on (wheelhouse)

Install = verify signature -> verify every file hash (and that nothing extra is in the zip) -> back up the
database -> pip install --no-index from the package only -> `dosetrack init` -> self-test.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath

FORMAT = 1


class UpdateError(Exception):
    pass


# ------------------------------------------------------------------------------------------------ keys


def keygen(private_path: str, public_path: str) -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    if Path(private_path).exists():
        raise UpdateError(f"{private_path} already exists; not overwriting a signing key")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    fd = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    pub = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    Path(public_path).write_bytes(pub)
    return key_id(key.public_key())


def key_id(pub) -> str:
    from cryptography.hazmat.primitives import serialization

    raw = pub.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()[:16]


def load_trusted_keys(path: str | None = None) -> list:
    """Every Ed25519 public key in the PEM file (several keys allowed, e.g. during a key rotation)."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import load_pem_public_key

    from .config import get_settings

    path = path or get_settings().update_trusted_keys
    if not path:
        return []
    data = Path(path).read_text()
    keys, block = [], []
    for line in data.splitlines():
        if "BEGIN PUBLIC KEY" in line:
            block = [line]
        elif block:
            block.append(line)
            if "END PUBLIC KEY" in line:
                k = load_pem_public_key("\n".join(block).encode())
                if isinstance(k, Ed25519PublicKey):
                    keys.append(k)
                block = []
    return keys


# ----------------------------------------------------------------------------------------------- build


def build(private_key: str, wheel: str, out: str, wheelhouse: str | None = None, notes: str = "",
          min_version: str | None = None) -> dict:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    from . import __version__

    key = load_pem_private_key(Path(private_key).read_bytes(), password=None)
    w = Path(wheel)
    if not w.name.startswith("dosetrack-") or w.suffix != ".whl":
        raise UpdateError("wheel must be a dosetrack-<version>-*.whl file (python -m pip wheel . --no-deps -w dist)")
    version = w.name.split("-")[1]
    payload = [(f"payload/{w.name}", w)]
    if wheelhouse:
        for p in sorted(Path(wheelhouse).glob("*.whl")):
            if p.name != w.name and not p.name.startswith("dosetrack-"):
                payload.append((f"payload/wheels/{p.name}", p))
    files = [{"name": n, "bytes": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
             for n, p in payload]
    manifest = {"format": FORMAT, "product": "dosetrack", "version": version, "min_version": min_version,
                "created": datetime.now().isoformat(timespec="seconds"), "built_with": __version__,
                "notes": notes, "signer": key_id(key.public_key()), "files": files}
    mbytes = json.dumps(manifest, indent=2, sort_keys=True).encode()
    sig = base64.b64encode(key.sign(mbytes))
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("update.json", mbytes)
        z.writestr("update.sig", sig)
        for n, p in payload:
            z.write(p, n)
    return manifest


# ---------------------------------------------------------------------------------------------- verify


def _vkey(v: str) -> tuple:
    out = []
    for part in v.split("."):
        num = "".join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    return tuple(out + [0] * (4 - len(out)))


def verify(package: str, trusted_keys: str | None = None, allow_downgrade: bool = False) -> dict:
    """Check signature, hashes and contents. Returns the manifest; raises UpdateError on any problem."""
    from cryptography.exceptions import InvalidSignature

    from . import __version__

    keys = load_trusted_keys(trusted_keys)
    if not keys:
        raise UpdateError("No trusted update key configured (DOSETRACK_UPDATE_TRUSTED_KEYS). "
                          "Ask the developer for their public key and have IT install it.")
    try:
        z = zipfile.ZipFile(package)
    except (zipfile.BadZipFile, OSError) as e:
        raise UpdateError(f"Not an update package: {e}") from e
    with z:
        names = set(z.namelist())
        if not {"update.json", "update.sig"} <= names:
            raise UpdateError("Package has no update.json / update.sig")
        mbytes = z.read("update.json")
        try:
            sig = base64.b64decode(z.read("update.sig"), validate=True)
        except Exception as e:
            raise UpdateError("Signature is not valid base64") from e
        signer = None
        for k in keys:
            try:
                k.verify(sig, mbytes)
                signer = key_id(k)
                break
            except InvalidSignature:
                continue
        if signer is None:
            raise UpdateError("Signature does not match any trusted key: do not install this package")
        m = json.loads(mbytes)
        if m.get("format") != FORMAT or m.get("product") != "dosetrack":
            raise UpdateError("Unknown package format")
        listed = {f["name"] for f in m["files"]}
        extra = names - listed - {"update.json", "update.sig"}
        if extra:
            raise UpdateError(f"Package contains files that are not in the signed manifest: {sorted(extra)[:5]}")
        for f in m["files"]:
            pp = PurePosixPath(f["name"])
            if pp.is_absolute() or ".." in pp.parts or pp.parts[0] != "payload":
                raise UpdateError(f"Unsafe path in package: {f['name']}")
            if f["name"] not in names:
                raise UpdateError(f"Missing file: {f['name']}")
            data = z.read(f["name"])
            if len(data) != f["bytes"] or hashlib.sha256(data).hexdigest() != f["sha256"]:
                raise UpdateError(f"File does not match the signed manifest: {f['name']}")
    if not allow_downgrade and _vkey(m["version"]) <= _vkey(__version__):
        raise UpdateError(f"Package version {m['version']} is not newer than the installed {__version__} "
                          "(use --allow-downgrade to reinstall or roll back)")
    if m.get("min_version") and _vkey(__version__) < _vkey(m["min_version"]):
        raise UpdateError(f"This update needs version {m['min_version']} or later installed first")
    m["verified_signer"] = signer
    return m


# --------------------------------------------------------------------------------------------- backup


def backup_database(label: str = "manual") -> Path | None:
    """Online copy of the SQLite database (sqlite3 backup API). PostgreSQL: use pg_dump; returns None."""
    import sqlite3

    from .config import get_settings
    from .db import get_engine

    s = get_settings()
    eng = get_engine()
    if eng.dialect.name != "sqlite":
        return None
    src_path = eng.url.database
    dest_dir = s.backup_path
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in ".-_" else "_" for c in label)
    dest = dest_dir / f"dosetrack-{datetime.now():%Y%m%d-%H%M%S}-{safe}.db"
    src = sqlite3.connect(src_path)
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(dest, 0o600)
    return dest


def prune_backups(keep: int = 14) -> int:
    from .config import get_settings

    d = get_settings().backup_path
    files = sorted(d.glob("dosetrack-*.db"), key=lambda p: p.stat().st_mtime) if d.is_dir() else []
    old = [f for f in files if "pre-update" not in f.name][:-keep] if keep else []
    for f in old:
        f.unlink()
    return len(old)


# --------------------------------------------------------------------------------------------- install


def install(package: str, trusted_keys: str | None = None, allow_downgrade: bool = False,
            run_pip: bool = True) -> dict:
    m = verify(package, trusted_keys, allow_downgrade)
    from . import __version__

    bk = backup_database(f"pre-update-{__version__}-to-{m['version']}")
    with tempfile.TemporaryDirectory(prefix="dosetrack-update-") as tmp:
        with zipfile.ZipFile(package) as z:
            for f in m["files"]:
                target = Path(tmp) / f["name"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(z.read(f["name"]))
        wheel = next(Path(tmp, "payload").glob("dosetrack-*.whl"))
        cmd = [sys.executable, "-m", "pip", "install", "--no-index", "--disable-pip-version-check",
               "--find-links", str(Path(tmp, "payload", "wheels")), "--find-links", str(Path(tmp, "payload")),
               str(wheel)]
        if allow_downgrade:
            cmd.insert(4, "--force-reinstall")
        result = {"manifest": m, "backup": str(bk) if bk else None, "pip": " ".join(cmd)}
        if run_pip:
            p = subprocess.run(cmd, capture_output=True, text=True)
            if p.returncode != 0:
                raise UpdateError("pip install failed (nothing was changed if the wheel did not install):\n"
                                  + p.stderr[-3000:])
            exe = shutil.which("dosetrack") or sys.argv[0]
            subprocess.run([exe, "init"], check=False)
            st = subprocess.run([exe, "selftest", "--trigger", f"update:{m['version']}"], capture_output=True,
                                text=True)
            result["selftest"] = st.stdout[-3000:]
            result["selftest_ok"] = st.returncode == 0
    return result
