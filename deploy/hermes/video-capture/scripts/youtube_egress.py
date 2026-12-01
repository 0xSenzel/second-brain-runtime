"""A per-job HTTPS CONNECT gate for yt-dlp's YouTube requests."""
from __future__ import annotations

import ipaddress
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


def resolve_public_addresses(host: str, port: int = 443, resolver=socket.getaddrinfo) -> list[tuple[int, str]]:
    """Resolve once, reject mixed/private answers, and return vetted socket targets."""
    normalized = host.lower().rstrip(".")
    if not allowed_youtube_host(normalized):
        raise EgressPolicyError("destination host is outside the YouTube media allowlist")
    if port != 443:
        raise EgressPolicyError("YouTube egress allows HTTPS on port 443 only")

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


def open_public_youtube_socket(host: str, port: int, *, resolver=socket.getaddrinfo,
                               timeout: float = 15.0):
    addresses = resolve_public_addresses(host, port, resolver)
    last_error = None
    for family, address in addresses:
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect((address, port))
            return sock
        except OSError as exc:
            last_error = exc
            try:
                sock.close()
            except (UnboundLocalError, OSError):
                pass
    raise OSError("no vetted YouTube address accepted a connection") from last_error


class YouTubeEgressProxy:
    """Bind a short-lived, loopback-only CONNECT proxy for one capture."""

    def __init__(self, *, connect_target=open_public_youtube_socket):
        owner = self
        owner.connect_target = connect_target

        class Handler(socketserver.StreamRequestHandler):
            timeout = 20

            def handle(self):
                try:
                    request_line = self.rfile.readline(4097)
                    if len(request_line) > 4096 or not request_line.endswith(b"\r\n"):
                        return self.reject(400, "Bad Request")
                    parts = request_line.decode("ascii").strip().split()
                    if len(parts) != 3 or parts[0] != "CONNECT" or parts[2] not in {"HTTP/1.0", "HTTP/1.1"}:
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
                    self.connection.settimeout(30)
                    upstream.settimeout(30)
                    self.relay(self.connection, upstream)
                except EgressPolicyError as exc:
                    owner.last_block = str(exc)
                    self.reject(403, "Blocked by capture network policy")
                except (OSError, UnicodeError, ValueError):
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

            @staticmethod
            def relay(client, upstream):
                selector = selectors.DefaultSelector()
                selector.register(client, selectors.EVENT_READ)
                selector.register(upstream, selectors.EVENT_READ)
                peer = {client: upstream, upstream: client}
                try:
                    while selector.get_map():
                        ready = selector.select(timeout=30)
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

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.allow_reuse_address = False
        self.last_block = None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
