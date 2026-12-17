"""Create a self-signed HTTPS certificate for testing on the local network.

Browsers only allow microphone access (voice commands) on HTTPS, so phones on
the LAN need the app served over HTTPS. Usage:

    .venv\\Scripts\\python.exe scripts\\make_dev_cert.py 192.168.0.166

Writes certs/dev-cert.pem and certs/dev-key.pem (git-ignored). Valid for the
given IP(s) plus localhost/127.0.0.1. Development only: browsers will warn that
the certificate is not trusted; accept the warning once per device.
"""

import datetime as dt
import ipaddress
import pathlib
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

OUT = pathlib.Path(__file__).resolve().parent.parent / "certs"


def main(ips):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "DineOS local dev")])
    sans = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    sans += [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ips]
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=397))   # browser max for leaf certs
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    OUT.mkdir(exist_ok=True)
    (OUT / "dev-key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    (OUT / "dev-cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    print("Wrote", OUT / "dev-cert.pem", "and", OUT / "dev-key.pem", "for", ", ".join(["localhost", "127.0.0.1", *ips]))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("Usage: make_dev_cert.py <LAN IP> [more IPs]")
    main(sys.argv[1:])
