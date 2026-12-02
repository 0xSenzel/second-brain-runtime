"""Prevent short-video capture browsers and downloads from reaching private hosts."""
from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
from urllib.parse import urljoin, urlsplit

import capture_platforms
from youtube_egress import egress_proxy_url


def validate_capture_entry_url(url: str, platform: str) -> None:
    capture_platforms.get(platform).validate_url(url)


def _web_url_shape(url: str) -> bool:
    """HTTP(S), a host, no embedded credentials, and a default port."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
            and not parsed.username and not parsed.password and port in (None, 80, 443))


def chromium_options(*, headless: bool, args=()) -> dict:
    """Launch options for every capture browser: Chromium's sandbox on, egress proxy when set.

    The sandbox needs docker/chromium-seccomp.json on the capture container; without it the
    browser fails to start, which fails the capture instead of running unsandboxed.
    CAPTURE_CHROMIUM_SANDBOX=0 turns it off for local debugging only.
    """
    sandbox = os.environ.get("CAPTURE_CHROMIUM_SANDBOX", "1") != "0"
    options = {"headless": headless, "chromium_sandbox": sandbox,
               "args": [arg for arg in args if arg != "--no-sandbox"]}
    proxy = playwright_proxy()
    if proxy:
        options["proxy"] = proxy
    return options


def playwright_proxy() -> dict | None:
    """Playwright ``proxy`` option for the shared egress proxy, or None without one."""
    proxy = egress_proxy_url()
    return {"server": proxy} if proxy else None


def is_public_request(url: str, resolved_ips: list[str] | None = None) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        return False
    if port not in (None, 80, 443):
        return False
    try:
        addresses = [str(ipaddress.ip_address(host))]
    except ValueError:
        if not resolved_ips:
            return False
        addresses = resolved_ips
    try:
        return bool(addresses) and all(ipaddress.ip_address(addr.split("%", 1)[0]).is_global for addr in addresses)
    except ValueError:
        return False


def match_player_media_source(player_source: str, observed_urls: list[str]) -> str | None:
    source = (player_source or "").strip()
    if urlsplit(source).scheme.lower() not in {"http", "https"}:
        return None
    return source if source in set(observed_urls) else None


class NameResolutionError(ConnectionError):
    """DNS lookup failed or timed out; the destination's address is unknown, not private."""


async def check_public_web_url(url: str, timeout: float = 3.0) -> bool:
    """Return whether every resolved address is public; raise NameResolutionError if DNS fails."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return False
    try:
        ipaddress.ip_address(host)
        resolved = [host]
    except ValueError:
        if egress_proxy_url():
            # No local DNS behind the egress proxy. The proxy resolves the name, rejects
            # non-public answers, and connects to the address it checked.
            return _web_url_shape(url)
        loop = asyncio.get_running_loop()
        try:
            records = await asyncio.wait_for(
                loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=timeout
            )
        except (OSError, asyncio.TimeoutError) as exc:
            raise NameResolutionError(f"could not resolve {host}") from exc
        resolved = sorted({record[4][0] for record in records})
    return is_public_request(url, resolved)


async def is_public_web_url(url: str, timeout: float = 3.0) -> bool:
    """Fail closed: any lookup failure counts as not public."""
    try:
        return await check_public_web_url(url, timeout)
    except Exception:
        return False


async def install_public_network_guard(route_owner) -> None:
    """Route public-network checks on a Playwright Page or BrowserContext."""
    async def guard(route):
        url = route.request.url
        if url.startswith(("data:", "blob:", "about:")):
            await route.continue_()
            return
        if await is_public_web_url(url):
            await route.continue_()
        else:
            await route.abort("blockedbyclient")

    await route_owner.route("**/*", guard)


async def guarded_get(request_context, url: str, headers: dict[str, str] | None = None, redirects: int = 5, timeout: int = 120_000):
    current = url
    for _ in range(redirects + 1):
        if not await is_public_web_url(current):
            raise ValueError("Media URL or redirect points to a non-public destination")
        response = await request_context.get(current, headers=headers or {}, timeout=timeout, max_redirects=0)
        if response.status not in {301, 302, 303, 307, 308}:
            return response
        location = response.headers.get("location")
        if not location:
            raise ValueError("Media redirect did not include a Location header")
        current = urljoin(current, location)
    raise ValueError("Media URL exceeded the redirect limit")


async def guarded_download(url, dest, *, headers=None, redirects=5, progress=None, max_bytes=None):
    """Stream large HTTPS media without copying it through Playwright's pipe."""
    import httpx

    current = url
    # Keep proxy routing and automatic redirects from bypassing destination checks.
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=60,
                                 proxy=egress_proxy_url()) as client:
        async with asyncio.timeout(600):
            for _ in range(redirects + 1):
                if urlsplit(current).scheme.lower() != "https":
                    raise ValueError("Media URL or redirect must use HTTPS")
                if not await is_public_web_url(current):
                    raise ValueError("Media URL or redirect points to a non-public destination")
                async with client.stream("GET", current, headers=headers or {}) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("Media redirect did not include a Location header")
                        current = urljoin(current, location)
                        continue
                    if response.status_code != 200:
                        raise ValueError(f"Media download returned HTTP {response.status_code}")
                    size = 0
                    with open(dest, "wb") as output:
                        async for chunk in response.aiter_bytes(chunk_size=1024 * 1024):
                            output.write(chunk)
                            size += len(chunk)
                            if max_bytes is not None and size > max_bytes:
                                raise ValueError("Media download exceeded the size limit")
                            if progress:
                                progress(size)
                    return {"url": current, "bytes": size}
    raise ValueError("Media URL exceeded the redirect limit")
