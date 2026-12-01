"""Prevent short-video capture browsers and downloads from reaching private hosts."""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit


PLATFORM_ROOTS = {"douyin": "douyin.com", "tiktok": "tiktok.com"}


def validate_capture_entry_url(url: str, platform: str) -> None:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Malformed capture URL") from exc
    root = PLATFORM_ROOTS[platform]
    if parsed.scheme.lower() != "https" or not host or parsed.username or parsed.password:
        raise ValueError("Capture URL must be HTTPS without embedded credentials")
    if host != root and not host.endswith("." + root):
        raise ValueError(f"Capture URL must use an allowlisted {platform} host")
    if port not in (None, 443):
        raise ValueError("Capture URL may not use a non-standard port")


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


async def is_public_web_url(url: str, timeout: float = 3.0) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            ipaddress.ip_address(host)
            resolved = [host]
        except ValueError:
            loop = asyncio.get_running_loop()
            records = await asyncio.wait_for(
                loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=timeout
            )
            resolved = sorted({record[4][0] for record in records})
        return is_public_request(url, resolved)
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


async def guarded_download(url, dest, *, headers=None, redirects=5, progress=None):
    """Stream large HTTPS media without copying it through Playwright's pipe."""
    import httpx

    current = url
    # Keep proxy routing and automatic redirects from bypassing destination checks.
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=60) as client:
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
                            if progress:
                                progress(size)
                    return {"url": current, "bytes": size}
    raise ValueError("Media URL exceeded the redirect limit")
