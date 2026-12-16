"""The address a team uses to reach the platform once it is served beyond this computer (AIPM_PUBLIC_URL)."""

import ipaddress
import os
from urllib.parse import urlsplit

from mcp.server.transport_security import TransportSecuritySettings

LOOPBACK_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
LOOPBACK_ORIGINS = [f"{scheme}://{host}:*" for scheme in ("http", "https") for host in ("127.0.0.1", "localhost", "[::1]")]


def loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def public_address() -> tuple[str, str] | None:
    """AIPM_PUBLIC_URL as (origin, host as a Host header names it), or None while only this computer is served."""
    raw = os.environ.get("AIPM_PUBLIC_URL", "").strip()
    if not raw:
        return None
    url = urlsplit(raw)
    try:
        port = url.port
    except ValueError:
        port = -1
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None or port == -1 \
            or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError(f"AIPM_PUBLIC_URL 只写协议、主机名和端口，比如 https://aipm.example.lan:18765（现在是 {raw}）")
    if url.scheme != "https" and not loopback(url.hostname):
        raise ValueError(f"AIPM_PUBLIC_URL 要用 https（现在是 {raw}）")
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    return f"{url.scheme}://{host}" + (f":{port}" if port is not None else ""), host


def transport_security() -> TransportSecuritySettings | None:
    """MCP answers only requests addressed to this platform by one of its own names, so a web page cannot reach it
    under a borrowed one (DNS rebinding). Without AIPM_PUBLIC_URL the SDK keeps its own loopback-only rule."""
    address = public_address()
    if address is None:
        return None
    origin, host = address
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[*LOOPBACK_HOSTS, host, f"{host}:*"],
        allowed_origins=[*LOOPBACK_ORIGINS, origin],
    )
