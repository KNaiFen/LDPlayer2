from __future__ import annotations

import argparse
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from datetime import datetime, timedelta, timezone
import ipaddress


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate a simple self-signed TLS certificate for LDPlayer2 backend.")
    parser.add_argument("--host", required=True, help="Backend IP or DNS name used by core agents.")
    parser.add_argument("--out-dir", default="certs")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, args.host),
    ])
    san_items: list[x509.GeneralName] = []
    try:
        san_items.append(x509.IPAddress(ipaddress.ip_address(args.host)))
    except ValueError:
        san_items.append(x509.DNSName(args.host))
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(timezone.utc) - timedelta(minutes=5))
        .not_valid_after(datetime.now(timezone.utc) + timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(san_items), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    (out_dir / "backend-key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    cert_bytes = cert.public_bytes(serialization.Encoding.PEM)
    (out_dir / "backend-cert.pem").write_bytes(cert_bytes)
    (out_dir / "backend-ca.pem").write_bytes(cert_bytes)
    print(f"wrote {out_dir / 'backend-cert.pem'}")
    print(f"wrote {out_dir / 'backend-key.pem'}")
    print(f"core ca_cert: {out_dir / 'backend-ca.pem'}")


if __name__ == "__main__":
    main()
