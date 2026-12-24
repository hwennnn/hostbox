"""Issue certificates for proxied TLS connections using OpenSSL."""

import secrets
import ssl
import subprocess
import tempfile
from pathlib import Path

CONFIG = """[req]
distinguished_name = dn
prompt = no
[dn]
CN = hostbox egress {kind}
[ca]
basicConstraints = critical,CA:true
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
[leaf]
basicConstraints = critical,CA:false
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
subjectAltName = DNS:{host}
"""
NEW_KEY = ["ecparam", "-genkey", "-name", "prime256v1", "-noout", "-out"]


def openssl(folder: str, *argv: str) -> None:
    subprocess.run(["openssl", *argv], cwd=folder, check=True, capture_output=True)


def authority() -> dict[str, str]:
    """A new certificate authority, as its certificate and key in PEM."""
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "c.cnf").write_text(CONFIG.format(kind="authority", host=""))
        openssl(folder, *NEW_KEY, "ca.key")
        openssl(folder, "req", "-new", "-x509", "-sha256", "-days", "3650",
                "-key", "ca.key", "-config", "c.cnf", "-extensions", "ca",
                "-out", "ca.pem")  # fmt: skip
        return {"cert": Path(folder, "ca.pem").read_text(),
                "key": Path(folder, "ca.key").read_text()}  # fmt: skip


def signed(ca: dict[str, str], host: str) -> tuple[str, str]:
    """A certificate for host that ca signs, and its key, in PEM."""
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "c.cnf").write_text(CONFIG.format(kind="leaf", host=host))
        Path(folder, "ca.pem").write_text(ca["cert"])
        Path(folder, "ca.key").write_text(ca["key"])
        openssl(folder, *NEW_KEY, "leaf.key")
        openssl(folder, "req", "-new", "-key", "leaf.key", "-config", "c.cnf",
                "-out", "leaf.csr")  # fmt: skip
        openssl(folder, "x509", "-req", "-sha256", "-days", "30", "-in", "leaf.csr",
                "-CA", "ca.pem", "-CAkey", "ca.key", "-set_serial",
                f"0x{secrets.token_hex(16)}", "-extfile", "c.cnf", "-extensions",
                "leaf", "-out", "leaf.pem")  # fmt: skip
        cert, key = Path(folder, "leaf.pem"), Path(folder, "leaf.key")
        return cert.read_text(), key.read_text()


def server_context(ca: dict[str, str], host: str) -> ssl.SSLContext:
    """A TLS server for host, signed by ca, that speaks HTTP/1.1 alone."""
    cert, key = signed(ca, host)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "leaf.pem").write_text(cert + key)
        context.load_cert_chain(Path(folder, "leaf.pem"))
    context.set_alpn_protocols(["http/1.1"])
    return context
