"""Capture gateway: the capture container's only ways in and out.

The capture container sits on internal Docker networks only. It has no route to the
internet, to the host, or to Hermes. This gateway joins those networks and provides:

- API relay (port 8080). Hermes and the video worker reach the capture service through
  this relay under the network alias ``video-capture``. The relay forwards TCP to
  ``CAPTURE_API_UPSTREAM`` (default ``hermes-video-capture:8080``).
- Egress proxy (port 3128). HTTPS CONNECT to port 443 only, to hostnames whose every
  resolved address is public. It connects to the vetted address, so DNS cannot change
  between the check and the connection. Collectors set ``CAPTURE_EGRESS_PROXY`` to use it.

Standard library only. It runs from the capture image with no browser and no media.
"""
from __future__ import annotations

import os
import signal
import socket
import socketserver
import sys
import threading
import time

from youtube_egress import YouTubeEgressProxy, open_public_socket, relay_sockets

API_PORT = 8080
PROXY_PORT = 3128
API_IDLE_SECONDS = 120  # longer than the service's 30-second long poll


def log(message: str) -> None:
    print(message, flush=True)


DNS_ATTEMPTS = 3


def guarded_connect(host: str, port: int, *, sleep=time.sleep):
    """Connect to a public address of ``host``, IPv6 first. The proxy logs any refusal.

    A failed lookup is retried: the first lookups in a fresh container sometimes fail.
    """
    for attempt in range(1, DNS_ATTEMPTS + 1):
        try:
            return open_public_socket(host, port, prefer_ipv6=True)
        except socket.gaierror:
            if attempt == DNS_ATTEMPTS:
                raise
            log(f"egress dns retry host={host} attempt={attempt}")
            sleep(0.5 * attempt)


def log_reject(status: int, detail: str) -> None:
    log(f"egress refused status={status} {detail}")


class ApiRelay:
    """Forward each TCP connection to the capture service unchanged."""

    def __init__(self, upstream: str, bind=("0.0.0.0", API_PORT), idle: float = API_IDLE_SECONDS):
        host, _, port = upstream.rpartition(":")
        if not host or not port.isdigit():
            raise ValueError("CAPTURE_API_UPSTREAM must be HOST:PORT")
        target = (host, int(port))

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                try:
                    upstream_socket = socket.create_connection(target, timeout=10)
                except OSError as exc:
                    log(f"api relay could not reach the capture service: {type(exc).__name__}")
                    return
                try:
                    self.request.settimeout(idle)
                    upstream_socket.settimeout(idle)
                    relay_sockets(self.request, upstream_socket, idle)
                finally:
                    upstream_socket.close()

        self.server = socketserver.ThreadingTCPServer(bind, Handler)
        self.server.daemon_threads = True
        self.address = self.server.server_address
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def main() -> int:
    upstream = os.environ.get("CAPTURE_API_UPSTREAM", "hermes-video-capture:8080")
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    with ApiRelay(upstream), YouTubeEgressProxy(connect_target=guarded_connect, bind=("0.0.0.0", PROXY_PORT),
                                                 idle_seconds=60, on_reject=log_reject):
        log(f"capture gateway ready: api relay :{API_PORT} -> {upstream}, egress proxy :{PROXY_PORT}")
        stop.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
