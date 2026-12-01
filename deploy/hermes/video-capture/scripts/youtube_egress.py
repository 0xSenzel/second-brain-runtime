"""HTTPS CONNECT gates: the per-job YouTube gate and the shared capture egress proxy.

Every gate resolves a destination once, rejects any non-public answer, and connects to
the vetted address, so a DNS answer cannot change between the check and the connection.
When ``CAPTURE_EGRESS_PROXY`` is set, the capture container has no direct route out: the
YouTube gate keeps its host allowlist and forwards through that proxy, which enforces the
public-address rule.
"""
from __future__ import annotations

import ipaddress
import os
import selectors
import socket
import socketserver
import threading
from urllib.parse import urlsplit


class EgressPolicyError(ValueError):
    pass


def allowed_youtube_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    return any(host == suffix or host.endswith("." + suffix) for suffix in (
        "youtube.com", "googlevideo.com", "youtubei.googleapis.com",
    ))


def egress_proxy_url() -> str | None:
    """The shared egress proxy (``http://HOST:PORT``) when the container has no direct route."""
    value = os.environ.get("CAPTURE_EGRESS_PROXY", "").strip()
    if not value:
        return None
    parsed = urlsplit(value)
    if parsed.scheme != "http" or not parsed.hostname or not parsed.port or parsed.username or parsed.path not in ("", "/"):
        raise EgressPolicyError("CAPTURE_EGRESS_PROXY must be http://HOST:PORT")
    return f"http://{parsed.hostname}:{parsed.port}"


def resolve_public_addresses(host: str, port: int = 443, resolver=socket.getaddrinfo,
                             allowed=allowed_youtube_host) -> list[tuple[int, str]]:
    """Resolve once, reject mixed/private answers, and return vetted socket targets."""
    normalized = host.lower().rstrip(".")
    if not allowed(normalized):
        raise EgressPolicyError("destination host is outside the egress allowlist")
    if port != 443:
        raise EgressPolicyError("capture egress allows HTTPS on port 443 only")

    try:
        literal = ipaddress.ip_address(normalized)
    except ValueError:
        records = resolver(normalized, port, type=socket.SOCK_STREAM)
        addresses = [(family, sockaddr[0]) for family, _, _, _, sockaddr in records]
    else:
        addresses = [(socket.AF_INET6 if literal.version == 6 else socket.AF_INET, normalized)]

    if not addresses:
        raise EgressPolicyError("destination host did not resolve")
    try:
        if any(not ipaddress.ip_address(address.split("%", 1)[0]).is_global for _, address in addresses):
            raise EgressPolicyError("destination host resolved to a non-public address")
    except EgressPolicyError:
        raise
    except ValueError as exc:
        raise EgressPolicyError("destination host returned an invalid address") from exc
    return list(dict.fromkeys(addresses))


def parse_connect_authority(authority: str) -> tuple[str, int]:
    """Parse a strict CONNECT authority without accepting userinfo or paths."""
    if not authority or any(char in authority for char in "@/?#\\"):
        raise EgressPolicyError("invalid CONNECT authority")
    try:
        parsed = urlsplit("//" + authority)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError as exc:
        raise EgressPolicyError("invalid CONNECT authority") from exc
    if parsed.path or parsed.query or parsed.fragment or not host or port != 443:
        raise EgressPolicyError("CONNECT requires an HTTPS destination on port 443")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise EgressPolicyError("CONNECT requires an allowlisted YouTube hostname")
    return host, port


IPV6_ATTEMPT_SECONDS = 3.0


def open_public_socket(host: str, port: int, *, resolver=socket.getaddrinfo,
                       timeout: float = 15.0, allowed=lambda _host: True, prefer_ipv6: bool = False):
    """Connect to a vetted public address of ``host``. The shared egress proxy uses this.

    With ``prefer_ipv6``, IPv6 addresses go first with a short timeout, then IPv4. Douyin's
    CDN serves this deployment several times faster over IPv6, and its page stalls without it.
    """
    addresses = resolve_public_addresses(host, port, resolver, allowed)
    if prefer_ipv6:
        addresses.sort(key=lambda item: item[0] != socket.AF_INET6)
    last_error = None
    for family, address in addresses:
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
            has_fallback = prefer_ipv6 and family == socket.AF_INET6 and addresses[-1][0] != socket.AF_INET6
            sock.settimeout(min(timeout, IPV6_ATTEMPT_SECONDS) if has_fallback else timeout)
            sock.connect((address, port))
            sock.settimeout(timeout)
            return sock
        except OSError as exc:
            last_error = exc
            try:
                sock.close()
            except (UnboundLocalError, OSError):
                pass
    raise OSError("no vetted public address accepted a connection") from last_error


def connect_via_upstream(proxy_url: str, host: str, port: int, *, timeout: float = 15.0):
    """Open a tunnel to ``host:port`` through the shared egress proxy."""
    parsed = urlsplit(proxy_url)
    sock = socket.create_connection((parsed.hostname, parsed.port), timeout=timeout)
    try:
        sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii"))
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk or len(response) > 16384:
                raise OSError("egress proxy closed the tunnel request")
            response += chunk
        status = response.split(b"\r\n", 1)[0].split()
        code = status[1] if len(status) > 1 else b""
        if code == b"403":
            raise EgressPolicyError("egress proxy blocked the destination")
        if code != b"200":
            raise OSError("egress proxy could not open the tunnel")
        return sock
    except BaseException:
        sock.close()
        raise


def open_public_youtube_socket(host: str, port: int, *, resolver=socket.getaddrinfo,
                               timeout: float = 15.0):
    proxy = egress_proxy_url()
    if proxy:
        normalized = host.lower().rstrip(".")
        if not allowed_youtube_host(normalized):
            raise EgressPolicyError("destination host is outside the egress allowlist")
        if port != 443:
            raise EgressPolicyError("capture egress allows HTTPS on port 443 only")
        return connect_via_upstream(proxy, normalized, port, timeout=timeout)
    return open_public_socket(host, port, resolver=resolver, timeout=timeout, allowed=allowed_youtube_host)


def relay_sockets(client, upstream, idle: float = 30.0) -> None:
    """Copy bytes both ways until both sides close or nothing moves for ``idle`` seconds."""
    selector = selectors.DefaultSelector()
    selector.register(client, selectors.EVENT_READ)
    selector.register(upstream, selectors.EVENT_READ)
    peer = {client: upstream, upstream: client}
    try:
        while selector.get_map():
            ready = selector.select(timeout=idle)
            if not ready:
                return
            for key, _ in ready:
                source = key.fileobj
                target = peer[source]
                try:
                    data = source.recv(65536)
                    if data:
                        target.sendall(data)
                        continue
                except OSError:
                    pass
                selector.unregister(source)
                try:
                    target.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
    finally:
        selector.close()


class YouTubeEgressProxy:
    """A CONNECT proxy. By default a short-lived, loopback-only gate for one YouTube capture.

    The capture gateway binds the same class on a private network with ``open_public_socket``
    as the shared egress proxy (see ``capture_gateway.py``).
    """

    def __init__(self, *, connect_target=open_public_youtube_socket, bind=("127.0.0.1", 0),
                 idle_seconds: float = 30.0, on_reject=None):
        owner = self
        owner.connect_target = connect_target
        owner.on_reject = on_reject or (lambda status, detail: None)

        class Handler(socketserver.StreamRequestHandler):
            timeout = 20

            def handle(self):
                try:
                    request_line = self.rfile.readline(4097)
                    if len(request_line) > 4096 or not request_line.endswith(b"\r\n"):
                        return self.reject(400, "Bad Request")
                    parts = request_line.decode("ascii").strip().split()
                    if len(parts) != 3 or parts[0] != "CONNECT" or parts[2] not in {"HTTP/1.0", "HTTP/1.1"}:
                        target = urlsplit(parts[1]) if len(parts) > 1 else None
                        owner.on_reject(405, f"method={parts[0] if parts else '?'} "
                                             f"target={target.scheme + '://' + (target.hostname or '') if target else '?'}")
                        return self.reject(405, "CONNECT Required")
                    headers_size = 0
                    while True:
                        line = self.rfile.readline(8193)
                        headers_size += len(line)
                        if not line or headers_size > 16384:
                            return self.reject(400, "Bad Request")
                        if line in (b"\r\n", b"\n"):
                            break

                    host, port = parse_connect_authority(parts[1])
                    upstream = owner.connect_target(host, port)
                    self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    self.connection.settimeout(idle_seconds)
                    upstream.settimeout(idle_seconds)
                    relay_sockets(self.connection, upstream, idle_seconds)
                except EgressPolicyError as exc:
                    owner.last_block = str(exc)
                    owner.on_reject(403, f"authority={parts[1] if len(parts) > 1 else '?'} reason={exc}")
                    self.reject(403, "Blocked by capture network policy")
                except (OSError, UnicodeError, ValueError) as exc:
                    owner.on_reject(502, f"authority={locals().get('parts', ['', '?'])[1]} error={type(exc).__name__}")
                    self.reject(502, "Upstream unavailable")
                finally:
                    upstream = locals().get("upstream")
                    if upstream:
                        try:
                            upstream.close()
                        except OSError:
                            pass

            def reject(self, status: int, reason: str):
                try:
                    self.connection.sendall(
                        f"HTTP/1.1 {status} {reason}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".encode("ascii")
                    )
                except OSError:
                    pass

        self.server = socketserver.ThreadingTCPServer(bind, Handler)
        self.server.daemon_threads = True
        self.server.allow_reuse_address = False
        self.last_block = None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.url = f"http://{bind[0]}:{self.server.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
