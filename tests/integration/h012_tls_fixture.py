"""TLS fixtures for the FTF-H012 integration proofs (test-only).

The Control-plane TLS ruling (2026-12-02) means a database source is never read in plaintext and a
REST source is https with the server verified. The proofs therefore run real TLS:

- `make_ca(dir)` writes a throwaway CA and a server certificate for 127.0.0.1 (and a second,
  self-signed "rogue" certificate the CA did not sign), with the `cryptography` package the
  workspace already installs.
- `TlsPostgresProxy` terminates PostgreSQL's in-protocol TLS (SSLRequest -> 'S', then the TLS
  handshake; a GSSENCRequest is answered 'N') in front of a plaintext server, so libpq's `require`
  negotiates real TLS. `cut_after` drops the connection after that many bytes from the server (an
  interrupt mid-extract).
"""

from __future__ import annotations

import contextlib
import datetime
import ipaddress
import select
import socket
import ssl
import struct
import threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

_SSL_REQUEST = 80877103
_GSSENC_REQUEST = 80877104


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


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


class TlsPostgresProxy:
    """PostgreSQL in-protocol TLS termination in front of a plaintext server."""

    def __init__(self, upstream: tuple[str, int], context: ssl.SSLContext) -> None:
        self.upstream = upstream
        self.context = context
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
        try:
            while True:
                length, code = struct.unpack("!II", _recv_exact(client, 8))
                if length == 8 and code == _GSSENC_REQUEST:
                    client.sendall(b"N")
                    continue
                if length == 8 and code == _SSL_REQUEST:
                    client.sendall(b"S")
                    break
                client.close()  # a plaintext startup: refused (never plaintext)
                return
        except (OSError, ConnectionError, ssl.SSLError):
            with contextlib.suppress(OSError):
                client.close()
            return
        # TLS runs over memory BIOs: select() watches only the plain sockets, and every byte
        # OpenSSL has buffered is drained after each read, so nothing waits on a readiness
        # signal an SSL socket can hide (read-ahead, post-handshake messages).
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        tls = self.context.wrap_bio(incoming, outgoing, server_side=True)
        upstream: socket.socket | None = None
        sent = 0

        def flush() -> None:
            data = outgoing.read()
            if data:
                client.sendall(data)

        def drain(to: socket.socket) -> None:
            while True:
                try:
                    plain = tls.read(65536)
                except ssl.SSLWantReadError:
                    break
                if not plain:
                    raise ConnectionError("closed")
                to.sendall(plain)
            flush()

        try:
            while True:
                try:
                    tls.do_handshake()
                    break
                except ssl.SSLWantReadError:
                    flush()
                    data = client.recv(65536)
                    if not data:
                        return
                    incoming.write(data)
            flush()
            upstream = socket.create_connection(self.upstream)
            drain(upstream)
            while True:
                ready, _, _ = select.select([client, upstream], [], [], 120)
                if not ready:
                    return
                if client in ready:
                    data = client.recv(65536)
                    if not data:
                        return
                    incoming.write(data)
                    drain(upstream)
                if upstream in ready:
                    data = upstream.recv(65536)
                    if not data:
                        return
                    if limit is not None and sent + len(data) > limit:
                        tls.write(data[: limit - sent])
                        flush()
                        return
                    tls.write(data)
                    sent += len(data)
                    flush()
        except (OSError, ConnectionError, ssl.SSLError):
            pass
        finally:
            with contextlib.suppress(OSError):
                client.close()
            if upstream is not None:
                with contextlib.suppress(OSError):
                    upstream.close()
