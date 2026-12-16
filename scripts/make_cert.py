"""Make the platform's HTTPS certificate when the company has none to give: a small certificate authority of our
own, and a server certificate it signs for the names people use to reach the platform.

    python -m scripts.make_cert aipm.example.lan 10.0.0.5
    python -m scripts.make_cert aipm.example.lan 10.0.0.5 --out .local/tls --days 825

Writes into --out (default `.local/tls`):
    server.pem, server-key.pem   what AIPM_TLS_CERT and AIPM_TLS_KEY point at
    ca.pem                       what every member's computer must trust once (see docs/deployment.md)
    ca-key.pem                   signs future certificates; keep it on the server, never hand it out

Running it again (a new name, a certificate about to expire) reuses the authority already in --out, so
members do not have to trust anything new. Names may be host names or IP addresses; localhost and 127.0.0.1
are always added so the server can check itself.
"""

import argparse
import datetime
import ipaddress
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parent.parent
AUTHORITY_NAME = f"{os.environ.get('AIPM_PLATFORM_NAME', '').strip() or 'AIPM 研发平台'} 内部证书"
AUTHORITY_DAYS = 3650
ALWAYS = ("localhost", "127.0.0.1")


def write(path: Path, data: bytes) -> None:
    """Replace a file whole, so an interrupted run never leaves half a key behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        pending.write(data)
    os.replace(pending.name, path)


def pem_key(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def alternative_name(name: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(name.strip("[]")))
    except ValueError:
        return x509.DNSName(name.lower())


def authority(out: Path, now: datetime.datetime) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey, bool]:
    """The authority in `out`, made first if there is none. Says whether it was just made."""
    cert_path, key_path = out / "ca.pem", out / "ca-key.pem"
    if cert_path.exists() or key_path.exists():
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        if cert.public_key().public_numbers() != key.public_key().public_numbers():
            raise SystemExit(f"{cert_path} 和 {key_path} 不是一对，先弄清楚再重跑")
        return cert, key, False
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, AUTHORITY_NAME)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=AUTHORITY_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=False, content_commitment=False, key_encipherment=False, data_encipherment=False,
            key_agreement=False, key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False,
        ), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    write(key_path, pem_key(key))
    write(cert_path, cert.public_bytes(serialization.Encoding.PEM))
    return cert, key, True


def server_certificate(names: list[str], out: Path, days: int) -> dict[str, object]:
    now = datetime.datetime.now(datetime.timezone.utc)
    ca, ca_key, new_authority = authority(out, now)
    wanted = list(dict.fromkeys([*names, *ALWAYS]))
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]))
        .issuer_name(ca.subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([alternative_name(name) for name in wanted]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False, key_encipherment=False, data_encipherment=False,
            key_agreement=False, key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False,
        ), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    write(out / "server-key.pem", pem_key(key))
    write(out / "server.pem", cert.public_bytes(serialization.Encoding.PEM))
    return {
        "names": wanted, "expires": cert.not_valid_after_utc.date().isoformat(), "new_authority": new_authority,
        "authority_sha256": ca.fingerprint(hashes.SHA256()).hex(":").upper(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="+", help="同事访问平台用的主机名或 IP，第一个写进证书的通用名")
    parser.add_argument("--out", default=".local/tls", help="写到哪个目录（相对路径从仓库根目录算），默认 .local/tls")
    parser.add_argument("--days", type=int, default=825, help="服务器证书有效天数，默认 825")
    args = parser.parse_args()
    out = Path(args.out) if Path(args.out).is_absolute() else ROOT / args.out
    made = server_certificate(args.names, out, args.days)
    print(f"服务器证书：{out / 'server.pem'}，私钥：{out / 'server-key.pem'}")
    print(f"包含的名字：{', '.join(made['names'])}；{made['expires']} 到期")
    if made["new_authority"]:
        print(f"新建了内部证书：{out / 'ca.pem'} 发给成员装一次；{out / 'ca-key.pem'} 留在服务器上，别外传")
    else:
        print(f"沿用已有的内部证书 {out / 'ca.pem'}，成员不用重装")
    print(f"内部证书指纹（成员安装时可以核对）：{made['authority_sha256']}")


if __name__ == "__main__":
    main()
