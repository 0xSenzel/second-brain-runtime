"""The capture gateway: egress proxy policy, the YouTube gate's upstream tunnel, and the API relay."""
import asyncio
import functools
import http.server
import os
import socket
import socketserver
import sys
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import browser_network_guard as guard  # noqa: E402
import capture_gateway  # noqa: E402
import youtube_egress as egress  # noqa: E402


def answers(*addresses):
    """A getaddrinfo stand-in that returns the given addresses."""
    def resolve(host, port, type=None):
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
                for a in addresses]
    return resolve


class EchoServer(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self):
        class Echo(socketserver.BaseRequestHandler):
            def handle(self):
                while data := self.request.recv(1024):
                    self.request.sendall(data)
        super().__init__(("127.0.0.1", 0), Echo)
        threading.Thread(target=self.serve_forever, daemon=True).start()


def connect_status(proxy_url, authority):
    """Send one CONNECT and return the proxy's status code."""
    host, port = proxy_url.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode())
        return sock.recv(1024).split(b"\r\n", 1)[0].split()[1].decode()


class EgressProxyPolicyTests(unittest.TestCase):
    def proxy(self, resolver):
        target = functools.partial(egress.open_public_socket, resolver=resolver)
        return egress.YouTubeEgressProxy(connect_target=target)

    def test_private_host_and_mixed_answers_are_refused(self):
        # Must fail: Hermes' container address, the host gateway, and a mixed answer.
        for resolver in (answers("192.168.107.3"), answers("0.250.250.254"), answers("142.250.1.1", "10.0.0.5")):
            with self.subTest(resolver=resolver), self.proxy(resolver) as proxy:
                self.assertEqual(connect_status(proxy.url, "hermes.example:443"), "403")

    def test_non_https_ports_and_ip_literals_are_refused(self):
        with self.proxy(answers("142.250.1.1")) as proxy:
            self.assertEqual(connect_status(proxy.url, "www.tiktok.com:80"), "403")
            self.assertEqual(connect_status(proxy.url, "142.250.1.1:443"), "403")

    def test_a_public_answer_is_vetted_and_returned(self):
        vetted = egress.resolve_public_addresses("www.tiktok.com", 443, answers("142.250.1.1"),
                                                 allowed=lambda _host: True)
        self.assertEqual(vetted, [(socket.AF_INET, "142.250.1.1")])

    def test_every_refusal_is_reported_with_its_destination(self):
        refusals = []
        target = functools.partial(egress.open_public_socket, resolver=answers("192.168.107.3"))
        with egress.YouTubeEgressProxy(connect_target=target, on_reject=lambda *r: refusals.append(r)) as proxy:
            connect_status(proxy.url, "hermes.example:443")
            host, port = proxy.url.removeprefix("http://").split(":")
            with socket.create_connection((host, int(port)), timeout=5) as sock:
                sock.sendall(b"GET http://example.com/path?q=secret HTTP/1.1\r\n\r\n")
                sock.recv(1024)
        self.assertEqual(refusals[0][0], 403)
        self.assertIn("authority=hermes.example:443", refusals[0][1])
        self.assertEqual(refusals[1][0], 405)
        self.assertNotIn("secret", refusals[1][1])  # no path or query in logs


class GatewayDnsRetryTests(unittest.TestCase):
    def test_a_failed_lookup_is_retried_then_succeeds(self):
        calls = []

        def flaky(host, port, **kwargs):
            calls.append(kwargs)
            if len(calls) < 3:
                raise socket.gaierror("temporary failure in name resolution")
            return "connected"

        with patch.object(capture_gateway, "open_public_socket", flaky), patch.object(capture_gateway, "log"):
            self.assertEqual(capture_gateway.guarded_connect("vt.tiktok.com", 443, sleep=lambda _s: None), "connected")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(call["prefer_ipv6"] for call in calls))

    def test_policy_blocks_and_persistent_dns_failures_are_not_hidden(self):
        # Must fail: a policy block is never retried, and a lookup that keeps failing raises.
        blocked = patch.object(capture_gateway, "open_public_socket", side_effect=egress.EgressPolicyError("private"))
        with blocked as opened, self.assertRaises(egress.EgressPolicyError):
            capture_gateway.guarded_connect("hermes", 443, sleep=lambda _s: None)
        self.assertEqual(opened.call_count, 1)
        with patch.object(capture_gateway, "open_public_socket", side_effect=socket.gaierror("down")), \
                patch.object(capture_gateway, "log"), self.assertRaises(socket.gaierror):
            capture_gateway.guarded_connect("vt.tiktok.com", 443, sleep=lambda _s: None)

    def test_ipv6_answers_are_tried_first(self):
        order = []

        class Recorder:
            def __init__(self, family, kind):
                self.family = family

            def settimeout(self, value):
                pass

            def connect(self, address):
                order.append(self.family)
                if self.family == socket.AF_INET6:
                    raise OSError("no IPv6 route")

            def close(self):
                pass

        with patch.object(egress.socket, "socket", Recorder):
            egress.open_public_socket("www.douyin.com", 443, resolver=answers("163.181.87.87", "2404:2280:11e::d"),
                                      prefer_ipv6=True)
        self.assertEqual(order, [socket.AF_INET6, socket.AF_INET])


class TikTokResolutionTests(unittest.TestCase):
    def resolve(self, status):
        import importlib.util
        spec = importlib.util.spec_from_file_location("capture_post", ROOT / "scripts" / "capture-post.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        class Response:
            def __init__(self):
                self.status, self.headers = status, {}

        class Context:
            async def get(self, url, **kwargs):
                return Response()

        with patch.dict(os.environ, {"CAPTURE_EGRESS_PROXY": "http://capture-gateway:3128"}):
            try:
                asyncio.run(module.resolve_tiktok_url(Context(), "https://vt.tiktok.com/ZSsmxvE6n/"))
            except Exception as exc:
                return module, exc
        return module, None

    def test_an_upstream_5xx_is_a_retryable_network_failure(self):
        module, error = self.resolve(502)
        self.assertIsInstance(error, ConnectionError)
        self.assertTrue(module.is_network_failure(error))

    def test_a_4xx_is_not_a_network_failure(self):
        module, error = self.resolve(404)
        self.assertNotIsInstance(error, ConnectionError)
        self.assertFalse(module.is_network_failure(error))


class UpstreamTunnelTests(unittest.TestCase):
    def setUp(self):
        self.echo = EchoServer()
        self.addCleanup(self.echo.server_close)
        self.addCleanup(self.echo.shutdown)
        echo_address = self.echo.server_address

        def to_echo(host, port):
            if host != "www.youtube.com":
                raise egress.EgressPolicyError("blocked in this test")
            return socket.create_connection(echo_address, timeout=5)

        self.upstream = egress.YouTubeEgressProxy(connect_target=to_echo).__enter__()
        self.addCleanup(self.upstream.__exit__, None, None, None)

    def test_youtube_gate_tunnels_through_the_upstream_proxy(self):
        with patch.dict(os.environ, {"CAPTURE_EGRESS_PROXY": self.upstream.url}):
            sock = egress.open_public_youtube_socket("www.youtube.com", 443)
        with sock:
            sock.sendall(b"ping")
            self.assertEqual(sock.recv(4), b"ping")

    def test_an_upstream_refusal_is_a_policy_block(self):
        with patch.dict(os.environ, {"CAPTURE_EGRESS_PROXY": self.upstream.url}), \
                patch.object(egress, "allowed_youtube_host", lambda host: True):
            with self.assertRaises(egress.EgressPolicyError):
                egress.open_public_youtube_socket("blocked.example", 443)

    def test_a_non_youtube_host_never_reaches_the_upstream(self):
        # Must fail locally: the YouTube allowlist still applies behind the proxy.
        with patch.dict(os.environ, {"CAPTURE_EGRESS_PROXY": "http://127.0.0.1:9"}):
            with self.assertRaises(egress.EgressPolicyError):
                egress.open_public_youtube_socket("metadata.google.internal", 443)

    def test_a_malformed_proxy_setting_is_rejected(self):
        for value in ("https://gateway:3128", "http://gateway", "http://user@gateway:3128"):
            with self.subTest(value=value), patch.dict(os.environ, {"CAPTURE_EGRESS_PROXY": value}):
                with self.assertRaises(egress.EgressPolicyError):
                    egress.egress_proxy_url()


class GuardProxyModeTests(unittest.TestCase):
    def check(self, url):
        async def run():
            loop = asyncio.get_running_loop()
            with patch.object(loop, "getaddrinfo", side_effect=AssertionError("no local DNS behind the proxy")):
                return await guard.check_public_web_url(url)
        with patch.dict(os.environ, {"CAPTURE_EGRESS_PROXY": "http://capture-gateway:3128"}):
            return asyncio.run(run())

    def test_hostnames_pass_to_the_proxy_without_a_local_lookup(self):
        self.assertTrue(self.check("https://www.tiktok.com/@a/video/1"))
        with patch.dict(os.environ, {"CAPTURE_EGRESS_PROXY": "http://capture-gateway:3128"}):
            self.assertEqual(guard.playwright_proxy(), {"server": "http://capture-gateway:3128"})

    def test_private_literals_credentials_and_odd_ports_still_fail(self):
        self.assertFalse(self.check("https://192.168.107.3/"))
        self.assertFalse(self.check("https://user:pass@www.tiktok.com/"))
        self.assertFalse(self.check("https://www.tiktok.com:8443/"))

    def test_without_a_proxy_the_guard_still_resolves(self):
        os.environ.pop("CAPTURE_EGRESS_PROXY", None)
        self.assertIsNone(guard.playwright_proxy())


class ChromiumSandboxTests(unittest.TestCase):
    def test_capture_browsers_launch_sandboxed_by_default(self):
        with patch.dict(os.environ, {"CAPTURE_EGRESS_PROXY": "http://capture-gateway:3128"}):
            options = guard.chromium_options(headless=False, args=["--no-sandbox", "--disable-gpu"])
        self.assertIs(options["chromium_sandbox"], True)
        self.assertEqual(options["args"], ["--disable-gpu"])  # --no-sandbox is always dropped
        self.assertEqual(options["proxy"], {"server": "http://capture-gateway:3128"})

    def test_the_sandbox_turns_off_only_by_explicit_opt_out(self):
        with patch.dict(os.environ, {"CAPTURE_CHROMIUM_SANDBOX": "0"}):
            self.assertIs(guard.chromium_options(headless=True)["chromium_sandbox"], False)
        with patch.dict(os.environ, {"CAPTURE_CHROMIUM_SANDBOX": "false"}):
            self.assertIs(guard.chromium_options(headless=True)["chromium_sandbox"], True)

    def test_no_collector_disables_the_sandbox_and_the_container_has_its_profile(self):
        for name in ("capture-post.py", "capture-douyin.py", "capture-instagram.py"):
            with self.subTest(name):
                self.assertNotIn("--no-sandbox", (ROOT / "scripts" / name).read_text())
        compose = (ROOT / "docker" / "compose.yaml").read_text()
        self.assertIn("/deploy/hermes/video-capture/docker/chromium-seccomp.json}", compose)
        import json
        profile = json.loads((ROOT / "docker" / "chromium-seccomp.json").read_text())
        self.assertEqual(profile["defaultAction"], "SCMP_ACT_ERRNO")
        added = [rule for rule in profile["syscalls"] if rule.get("names") == ["chroot", "clone", "setns", "unshare"]]
        self.assertEqual(len(added), 1)
        self.assertNotIn("mount", added[0]["names"])


class ApiRelayTests(unittest.TestCase):
    def test_the_relay_forwards_http_to_the_capture_service(self):
        class Health(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"status": "ready"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        service = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Health)
        threading.Thread(target=service.serve_forever, daemon=True).start()
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        upstream = f"127.0.0.1:{service.server_address[1]}"
        with capture_gateway.ApiRelay(upstream, bind=("127.0.0.1", 0)) as relay:
            with urllib.request.urlopen(f"http://127.0.0.1:{relay.address[1]}/health", timeout=5) as response:
                self.assertEqual(response.read(), b'{"status": "ready"}')

    def test_a_malformed_upstream_is_rejected(self):
        with self.assertRaises(ValueError):
            capture_gateway.ApiRelay("video-capture", bind=("127.0.0.1", 0))


if __name__ == "__main__":
    unittest.main()
