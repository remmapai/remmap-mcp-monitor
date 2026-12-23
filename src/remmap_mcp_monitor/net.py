"""SSRF-safe HTTP client (stdlib only).

Every request resolves the hostname first, rejects the target if any resolved
address is non-public (unless it is loopback and --allow-localhost was given),
and then connects to the exact address that was checked. Redirects are not
followed automatically; each redirect target is validated again.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
from urllib.parse import urljoin, urlsplit


class ConfigError(Exception):
    """Invalid configuration or usage (exit code 2)."""


class BlockedTarget(Exception):
    """Target URL refused by the SSRF guard."""


class TransportError(Exception):
    """Network-level failure (DNS, connect, TLS, timeout)."""


_BLOCKED_HOSTS = {"localhost", "metadata.google.internal", "metadata"}
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".ts.net", ".lan", ".home", ".home.arpa")

# Ranges that ipaddress may still report as global on some Python versions.
_EXTRA_BLOCKED = [
    ipaddress.ip_network(n)
    for n in (
        "100.64.0.0/10",   # shared address space (carrier NAT, overlay networks)
        "192.0.0.0/24",
        "198.18.0.0/15",   # benchmarking
        "240.0.0.0/4",
        "64:ff9b::/96",    # NAT64
        "2001::/32",       # Teredo
    )
]


def _is_loopback_name(host: str) -> bool:
    return host == "localhost" or host.endswith(".localhost")


def check_ip(ip: str, allow_localhost: bool) -> None:
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        raise BlockedTarget(f"unparseable address for target")
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        if allow_localhost:
            return
        raise BlockedTarget("loopback address blocked (use --allow-localhost for local testing)")
    if (
        addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    ):
        raise BlockedTarget("private, link-local or otherwise non-public address blocked")
    for net in _EXTRA_BLOCKED:
        if addr.version == net.version and addr in net:
            raise BlockedTarget("non-public address range blocked")


def validate_url(url: str, allow_localhost: bool = False) -> tuple:
    """Return (scheme, host, port, path) or raise BlockedTarget / ConfigError."""
    if not isinstance(url, str) or not url.strip():
        raise ConfigError("missing URL")
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https"):
        raise ConfigError("URL must start with http:// or https://")
    if parts.username is not None or parts.password is not None:
        raise ConfigError("URLs with embedded credentials are not allowed; use headers instead")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise ConfigError("URL has no host")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise ConfigError("URL has an invalid port")
    try:
        host.encode("idna")
    except UnicodeError:
        raise ConfigError("URL host is not a valid hostname")
    if _is_loopback_name(host):
        if not allow_localhost:
            raise BlockedTarget("localhost blocked (use --allow-localhost for local testing)")
    elif host in _BLOCKED_HOSTS or host.endswith(_BLOCKED_SUFFIXES):
        raise BlockedTarget("local or internal hostname blocked")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return parts.scheme, host, port, path


def resolve(host: str, port: int, allow_localhost: bool) -> list:
    try:
        literal = ipaddress.ip_address(host)
        infos = [(None, None, None, None, (str(literal), port))]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host.encode("idna").decode(), port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise TransportError(f"DNS resolution failed ({exc.strerror or 'error'})")
    addrs = []
    for info in infos:
        ip = info[4][0]
        if ip not in addrs:
            addrs.append(ip)
    if not addrs:
        raise TransportError("DNS resolution returned no addresses")
    for ip in addrs:
        check_ip(ip, allow_localhost)
    return addrs


class Response:
    def __init__(self, status: int, headers: dict, body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def header(self, name: str):
        return self.headers.get(name.lower())


def _connect(scheme: str, host: str, ip: str, port: int, timeout: float):
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    raw = socket.create_connection((ip, port), timeout=timeout)
    if scheme == "https":
        try:
            raw = conn._context.wrap_socket(raw, server_hostname=host)
        except Exception:
            raw.close()
            raise
    conn.sock = raw
    return conn


def request(method: str, url: str, headers: dict | None = None, body: bytes | None = None,
            timeout: float = 10.0, allow_localhost: bool = False, max_redirects: int = 3,
            max_bytes: int = 4 * 1024 * 1024) -> Response:
    """Perform one SSRF-checked HTTP request. Raises BlockedTarget, ConfigError, TransportError."""
    deadline = time.monotonic() + timeout
    current = url
    for _ in range(max_redirects + 1):
        scheme, host, port, path = validate_url(current, allow_localhost)
        addrs = resolve(host, port, allow_localhost)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransportError("timeout")
        conn = None
        try:
            conn = _connect(scheme, host, addrs[0], port, remaining)
            hdrs = {"Host": host if port in (80, 443) else f"{host}:{port}", "User-Agent": "remmap-mcp-monitor"}
            hdrs.update(headers or {})
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise TransportError("response too large")
            out = Response(resp.status, {k.lower(): v for k, v in resp.getheaders()}, data)
            out.url = current
        except (socket.timeout, TimeoutError):
            raise TransportError("timeout")
        except ssl.SSLError as exc:
            raise TransportError(f"TLS error ({exc.reason or 'ssl'})")
        except (OSError, http.client.HTTPException) as exc:
            raise TransportError(f"connection failed ({type(exc).__name__})")
        finally:
            if conn is not None:
                conn.close()
        if out.status in (301, 302, 303, 307, 308) and out.header("location"):
            nxt = urljoin(current, out.header("location"))
            if urlsplit(current).scheme == "https" and urlsplit(nxt).scheme == "http":
                raise BlockedTarget("redirect from https to http refused")
            current = nxt
            if out.status == 303:
                method, body = "GET", None
            continue
        return out
    raise TransportError("too many redirects")
