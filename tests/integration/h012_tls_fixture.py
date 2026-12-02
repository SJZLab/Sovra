"""TLS fixtures for the FTF-H012 integration proofs (test-only).

The Control-plane TLS ruling (2026-12-02) means a database source is never read in plaintext and a
REST source is https with the server verified. The proofs therefore run real TLS:

- `make_ca(dir)` writes a throwaway CA and a server certificate for 127.0.0.1 (and a second,
  self-signed "rogue" certificate the CA did not sign), with the `cryptography` package the
  workspace already installs.
- `enable_server_tls(owner_dsn, cert, key)` turns on the PostgreSQL server's own TLS with that
  certificate, so libpq's `require` / `verify-full` negotiate real TLS with the real server.
- `reject_plaintext(owner_dsn, role, probe_dsn)` makes the server refuse that role without TLS.
- `CutRelay` is a plain TCP relay; `cut_after` drops the connection after that many bytes from
  the server (an interrupt mid-extract).
"""

from __future__ import annotations

import contextlib
import datetime
import ipaddress
import select
import socket
import ssl
import threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def _name(common: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common)])


def _write_key(key: ec.EllipticCurvePrivateKey, path: Path) -> None:
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )


def make_ca(directory: Path) -> dict[str, Path]:
    """`ca`, `cert`, `key` (127.0.0.1 signed by `ca`) and `rogue_cert`, `rogue_key` (self-signed
    for 127.0.0.1, not trusted by `ca`)."""
    now = datetime.datetime.now(datetime.UTC)
    later = now + datetime.timedelta(days=2)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = (
        x509.CertificateBuilder()
        .subject_name(_name("sovra-h012-test-ca"))
        .issuer_name(_name("sovra-h012-test-ca"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(later)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    def leaf(issuer_key: ec.EllipticCurvePrivateKey, issuer: x509.Name) -> tuple:
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (
            x509.CertificateBuilder()
            .subject_name(_name("127.0.0.1"))
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(later)
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            )
            .add_extension(
                x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
            )
            # Python 3.13 verifies strictly (VERIFY_X509_STRICT): the leaf names its issuer key.
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
            )
            .sign(issuer_key, hashes.SHA256())
        )
        return key, cert

    key, cert = leaf(ca_key, ca.subject)
    rogue_key = ec.generate_private_key(ec.SECP256R1())
    rogue = (
        x509.CertificateBuilder()
        .subject_name(_name("127.0.0.1"))
        .issuer_name(_name("127.0.0.1"))
        .public_key(rogue_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(later)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(rogue_key, hashes.SHA256())
    )
    paths = {
        "ca": directory / "ca.pem",
        "cert": directory / "server.pem",
        "key": directory / "server.key",
        "rogue_cert": directory / "rogue.pem",
        "rogue_key": directory / "rogue.key",
    }
    paths["ca"].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    paths["cert"].write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    _write_key(key, paths["key"])
    paths["rogue_cert"].write_bytes(rogue.public_bytes(serialization.Encoding.PEM))
    _write_key(rogue_key, paths["rogue_key"])
    return paths


def server_context(cert: Path, key: Path) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    return context


def enable_server_tls(owner_dsn: str, cert: Path, key: Path) -> None:
    """Turn on the PostgreSQL server's own TLS with `cert`/`key` (needs a superuser owner DSN).

    The files are written into the data directory with `COPY ... TO PROGRAM` under umask 077 (the
    server requires a 0600 key), then `ssl` is set with ALTER SYSTEM and reloaded. Works
    the same on the CI service container and a local cluster; a plaintext client still connects
    (the grant parser never offers one)."""
    import psycopg
    from psycopg import sql

    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        row = conn.execute("SHOW data_directory").fetchone()
        assert row is not None
        data_dir = row[0]
        targets = {}
        for setting, source in (("ssl_cert_file", cert), ("ssl_key_file", key)):
            target = f"{data_dir}/sovra_h012_{source.name}"
            conn.execute(
                sql.SQL(
                    "COPY (SELECT line FROM unnest(string_to_array({}, chr(10))) "
                    "WITH ORDINALITY AS t(line, n) ORDER BY n) TO PROGRAM {}"
                ).format(
                    sql.Literal(source.read_text().strip()),
                    # COPY TO a file leaves it 0644; the server requires 0600 for a key.
                    sql.Literal(f"umask 077 && rm -f '{target}' && cat > '{target}'"),
                )
            )
            targets[setting] = target
        for setting, target in targets.items():
            conn.execute(
                sql.SQL("ALTER SYSTEM SET {} = {}").format(
                    sql.Identifier(setting), sql.Literal(target)
                )
            )
        conn.execute("ALTER SYSTEM SET ssl = on")
        conn.execute("SELECT pg_reload_conf()")
    for _ in range(100):
        try:
            with psycopg.connect(owner_dsn, sslmode="require", connect_timeout=5) as conn:
                row = conn.execute(
                    "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
                ).fetchone()
                if row is not None and row[0]:
                    return
        except psycopg.OperationalError:
            pass
        threading.Event().wait(0.1)
    raise RuntimeError("the PostgreSQL server did not enable TLS")


def reject_plaintext(owner_dsn: str, role: str, probe_dsn: str) -> None:
    """Make the server refuse `role` on any connection without TLS (a `hostnossl ... reject` line
    ahead of every other pg_hba.conf line), then prove it: `probe_dsn` (the role's own login)
    is refused with sslmode=disable and accepted with sslmode=require. A source connection the
    connector ever made in plaintext would then fail the proof."""
    import psycopg
    from psycopg import sql

    with psycopg.connect(owner_dsn, autocommit=True) as conn:
        row = conn.execute("SHOW hba_file").fetchone()
        assert row is not None
        hba = row[0]
        line = f"hostnossl all {role} all reject"
        conn.execute(
            sql.SQL("COPY (SELECT {}) TO PROGRAM {}").format(
                sql.Literal(line),
                sql.Literal(f"cat - '{hba}' > '{hba}.new' && cat '{hba}.new' > '{hba}'"),
            )
        )
        conn.execute("SELECT pg_reload_conf()")
    for _ in range(100):
        try:
            psycopg.connect(probe_dsn, sslmode="disable", connect_timeout=5).close()
        except psycopg.OperationalError:
            break
        threading.Event().wait(0.1)
    else:
        raise RuntimeError("the server still accepts the source role in plaintext")
    psycopg.connect(probe_dsn, sslmode="require", connect_timeout=5).close()


class CutRelay:
    """A plain TCP relay in front of a server; `cut_after` drops the connection after that many
    bytes from the server (an interrupt mid-extract, cutting the TLS stream mid-record). It never
    terminates TLS: select() only ever watches plain sockets."""

    def __init__(self, upstream: tuple[str, int]) -> None:
        self.upstream = upstream
        self.cut_after: int | None = None
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(32)
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        limit = self.cut_after
        upstream: socket.socket | None = None
        sent = 0
        try:
            upstream = socket.create_connection(self.upstream)
            while True:
                ready, _, _ = select.select([client, upstream], [], [], 120)
                if not ready:
                    return
                if client in ready:
                    data = client.recv(65536)
                    if not data:
                        return
                    upstream.sendall(data)
                if upstream in ready:
                    data = upstream.recv(65536)
                    if not data:
                        return
                    if limit is not None and sent + len(data) > limit:
                        client.sendall(data[: limit - sent])
                        return
                    client.sendall(data)
                    sent += len(data)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                client.close()
            if upstream is not None:
                with contextlib.suppress(OSError):
                    upstream.close()
