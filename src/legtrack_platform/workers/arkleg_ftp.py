"""FTPS client for ArkLeg's secureftp server.

Quirks worked around here:
- FileZilla Server requires the data connection's TLS session to be
  resumed from the control connection's session.
- FileZilla closes the data TCP connection before the client can call
  TLS unwrap, raising SSLError on otherwise-successful transfers.
- The server cert is signed by Sectigo OV but only sends the leaf
  cert (no intermediate), so chain validation fails on Linux. We pin
  the SubjectPublicKeyInfo (SPKI) hash instead — survives cert
  renewals as long as the same key is reused, breaks loudly if not.
"""

from __future__ import annotations

import base64
import ftplib
import hashlib
import io
import ssl
from collections.abc import Iterator
from contextlib import contextmanager


class _TolerantFtpTls(ftplib.FTP_TLS):
    def ntransfercmd(self, cmd, rest=None):  # type: ignore[override]
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(
                conn,
                server_hostname=self.host,
                session=self.sock.session,  # type: ignore[union-attr]
            )
        return conn, size

    def retrbinary(self, cmd, callback, blocksize=8192, rest=None):  # type: ignore[override]
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while True:
                data = conn.recv(blocksize)
                if not data:
                    break
                callback(data)
            try:
                if isinstance(conn, ssl.SSLSocket):
                    conn.unwrap()
            except (ssl.SSLError, OSError):
                pass
        return self.voidresp()


def _spki_pin(der_cert: bytes) -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        PublicFormat,
    )

    cert = x509.load_der_x509_certificate(der_cert)
    spki_der = cert.public_key().public_bytes(
        Encoding.DER, PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(hashlib.sha256(spki_der).digest()).decode()


class TlsPinMismatchError(RuntimeError):
    """Server SPKI did not match the configured pin."""


@contextmanager
def connect(
    host: str,
    port: int,
    user: str,
    password: str,
    spki_pin: str,
    timeout: int = 60,
) -> Iterator[_TolerantFtpTls]:
    ctx = ssl._create_unverified_context()
    ftp = _TolerantFtpTls(context=ctx, timeout=timeout)
    try:
        ftp.connect(host, port)
        ftp.auth()
        der = ftp.sock.getpeercert(binary_form=True)  # type: ignore[union-attr]
        actual = _spki_pin(der)
        if actual != spki_pin:
            raise TlsPinMismatchError(
                f"SPKI pin mismatch — expected {spki_pin}, got {actual}"
            )
        ftp.login(user, password)
        ftp.prot_p()
        yield ftp
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


def listing(ftp: _TolerantFtpTls, names: tuple[str, ...]) -> dict[str, tuple[int | None, str | None]]:
    """Size and modify time of each file, over the control connection only
    (SIZE and MDTM), so a check costs no data transfer. A file the server will
    not describe maps to (None, None); callers treat that as unknown."""
    out: dict[str, tuple[int | None, str | None]] = {}
    ftp.voidcmd("TYPE I")
    for name in names:
        try:
            size = ftp.size(name)
        except ftplib.all_errors:
            size = None
        try:
            resp = ftp.sendcmd(f"MDTM {name}")
            modified = resp[4:].strip() if resp.startswith("213") else None
        except ftplib.all_errors:
            modified = None
        out[name] = (size, modified)
    return out


def fetch(ftp: _TolerantFtpTls, name: str) -> bytes:
    buf = io.BytesIO()
    ftp.retrbinary(f"RETR {name}", buf.write)
    return buf.getvalue()


def mlsd(ftp: _TolerantFtpTls, path: str) -> list[tuple[str, dict[str, str]]]:
    """One directory listing with exact facts (type, size, modify in UTC as
    YYYYMMDDHHMMSS[.sss]). FileZilla answers MLSD; the "." and ".." entries
    some servers add are dropped."""
    return [
        (name, facts)
        for name, facts in ftp.mlsd(path, facts=["type", "size", "modify"])
        if facts.get("type") not in ("cdir", "pdir") and name not in (".", "..")
    ]
