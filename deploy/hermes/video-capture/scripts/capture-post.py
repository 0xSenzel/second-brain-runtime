#!/opt/hermes/.venv/bin/python
# Absolute interpreter on purpose: the terminal tool runs a login shell, and
# /etc/profile resets PATH so bare `python` is the system one without deps.
"""Capture a short-video post by letting a real browser fetch it.

Platforms sign their own media requests and reject reimplementations, so this
never tries to forge one: it loads the page, watches what the page itself asks
for, then downloads that URL through the same browser session (cookies, Referer
and UA already correct).

Usage: capture-post.py <url> [outdir]  (the capture service runs this; Hermes uses capture.py)
Prints a JSON object describing what was captured.

Everything it writes is scratch. A capture costs roughly 7 MB — a ~2 MB mp4
plus the frame PNGs the video tool extracts from it — so the working directory
is pruned on every run rather than left for someone to notice later.
"""
import asyncio, json, os, sys, re, time
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
import capture_platforms
from browser_network_guard import (
    NameResolutionError, check_public_web_url, install_public_network_guard, guarded_get,
    playwright_proxy, validate_capture_entry_url,
)


TIKTOK = capture_platforms.get("tiktok")

# Scratch older than this is from a finished capture; the note is what persists.
PRUNE_AGE_HOURS = 6


def _is_scratch(name):
    """Artefact shapes this pipeline produces. Observed, not guessed: the video
    tool writes a .wav audio extract, a *_contact.jpg contact sheet and a
    *_frames/ directory alongside the .mp4 this script downloads."""
    return (name.endswith((".mp4", ".webm", ".mov", ".mkv", ".m4a", ".wav", ".webp", ".jpg"))
            or name.startswith("frame_")
            or name.endswith(("_contact.jpg", "_frames", "-prompt.md")))


def prune(outdir, max_age_hours=PRUNE_AGE_HOURS):
    """Delete stale scratch media. Returns (entries_removed, bytes_freed)."""
    if not os.path.isdir(outdir):
        return 0, 0
    cutoff = time.time() - max_age_hours * 3600
    removed = freed = 0
    for name in os.listdir(outdir):
        if not _is_scratch(name):
            continue
        path = os.path.join(outdir, name)
        try:
            st = os.stat(path)
            if st.st_mtime >= cutoff:
                continue
            if os.path.isdir(path):
                for root, _, files in os.walk(path, topdown=False):
                    for f in files:
                        fp = os.path.join(root, f)
                        freed += os.path.getsize(fp)
                        os.remove(fp)
                    os.rmdir(root)
            else:
                freed += st.st_size
                os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed, freed


def post_from_states(states, post_id):
    """Select media metadata only from the requested post's object."""
    if isinstance(states, dict):
        item = states.get("itemInfos", states)
        identity = item.get("id") or item.get("itemId") or item.get("aweme_id")
        has_media = isinstance(item.get("video"), dict) or isinstance(item.get("imagePost"), dict) or isinstance(states.get("imagePostInfo"), dict)
        if str(identity or "") == str(post_id) and has_media:
            return states
        for value in states.values():
            found = post_from_states(value, post_id)
            if found is not None:
                return found
    elif isinstance(states, list):
        for value in states:
            found = post_from_states(value, post_id)
            if found is not None:
                return found
    return None


def video_url_entries(post):
    video = post.get("itemInfos", post).get("video", {})
    result = []
    seen = set()
    for key in ("playAddr", "downloadAddr", "urls"):
        value = video.get(key)
        values = value if isinstance(value, list) else [value]
        for url in values:
            if not isinstance(url, str) or url in seen:
                continue
            parsed = urlparse(url)
            host = (parsed.hostname or "").lower().rstrip(".")
            if parsed.scheme.lower() != "https" or not TIKTOK.is_media_host(host):
                continue
            seen.add(url)
            result.append((key, url))
    return result


def video_urls(post):
    return [url for _, url in video_url_entries(post)]


def is_network_failure(error):
    """DNS, connection, and timeout failures are transient; policy and HTTP failures are not."""
    if isinstance(error, (NameResolutionError, ConnectionError, TimeoutError, asyncio.TimeoutError)):
        return True
    # Playwright reports transport failures as a generic Error with a net:: code.
    return type(error).__name__ in {"Error", "TimeoutError"} and (
        "net::ERR_" in str(error) or "getaddrinfo" in str(error) or "Timeout" in str(error))


async def resolve_tiktok_url(request_context, url, redirects=5):
    """Resolve short links while keeping every redirect on public TikTok hosts."""
    current = url
    redirect_statuses = {301, 302, 303, 307, 308}
    for hop in range(redirects + 1):
        validate_capture_entry_url(current, "tiktok")
        if not await check_public_web_url(current):
            raise ValueError("TikTok redirect resolved to a non-public destination")
        response = await request_context.get(
            current, timeout=30000, max_redirects=0,
        )
        if response.status not in redirect_statuses:
            if response.status >= 500:
                # TikTok or the egress proxy failed upstream; retry later.
                raise ConnectionError(f"TikTok URL resolution returned HTTP {response.status}")
            if not 200 <= response.status < 400:
                raise RuntimeError(f"TikTok URL resolution returned HTTP {response.status}")
            return current
        location = response.headers.get("location")
        if not location:
            raise RuntimeError("TikTok redirect did not include a Location header")
        if hop == redirects:
            raise RuntimeError("TikTok URL exceeded the redirect limit")
        current = urljoin(current, location)
        validate_capture_entry_url(current, "tiktok")
    raise RuntimeError("TikTok URL exceeded the redirect limit")


def photo_slides(post):
    image_post = post.get("imagePostInfo") or post.get("itemInfos", post).get("imagePost") or {}
    images = image_post.get("displayImages") or image_post.get("images") or []
    return [image.get("urlList") or (image.get("imageURL") or {}).get("urlList") or [] for image in images]


class _StateParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_script = False
        self.parts = []
        self.states = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.in_script, self.parts = True, []

    def handle_data(self, data):
        if self.in_script:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.in_script:
            raw = "".join(self.parts)
            for candidate in (raw, unescape(raw)):
                try:
                    self.states.append(json.loads(candidate))
                    break
                except (ValueError, TypeError):
                    continue
            self.in_script = False


def _chromium_launch_kwargs():
    """Use the runtime's browser binary when Playwright's pinned bundle is absent."""
    options = {"headless": True, "args": ["--no-sandbox"]}
    proxy = playwright_proxy()
    if proxy:
        options["proxy"] = proxy
    executable = os.environ.get("AGENT_BROWSER_EXECUTABLE_PATH")
    if executable:
        if not os.path.isfile(executable):
            raise RuntimeError(f"Configured Chromium executable not found: {executable}")
        options["executable_path"] = executable
    return options


async def capture(url, outdir):
    from playwright.async_api import async_playwright

    validate_capture_entry_url(url, "tiktok")
    out = {
        "url": url, "submitted_url": url, "platform": "tiktok",
        "ok": False, "status": "failed", "media_source_verified": False,
    }
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not (parsed.hostname == "tiktok.com" or
            (parsed.hostname or "").endswith(".tiktok.com")):
        out["error"] = "provide a TikTok URL"
        return out
    os.makedirs(outdir, exist_ok=True)
    n, freed = prune(outdir)
    if n:
        out["pruned"] = {"files": n, "mb": round(freed / 1048576, 1)}
    requested = re.search(r"/(?:video|photo)/(\d+)", url)
    async with async_playwright() as p:
        browser = await p.chromium.launch(**_chromium_launch_kwargs())
        ctx = await browser.new_context(locale="en-US")
        try:
            page = await ctx.new_page()
            await install_public_network_guard(page)
            try:
                resolved_url = await resolve_tiktok_url(ctx.request, url)
            except Exception as error:
                out["error"] = f"TikTok URL resolution failed: {type(error).__name__}"
                if is_network_failure(error):
                    out["error_code"] = "network_error"
                return out
            try:
                await page.goto(resolved_url, wait_until="domcontentloaded", timeout=90000)
            except Exception as error:
                out["goto_error"] = type(error).__name__
            await page.wait_for_timeout(12000)
            page_url = page.url
            page_parts = urlparse(page_url)
            canonical_url = f"{page_parts.scheme}://{page_parts.netloc}{page_parts.path}"
            out["final_url"] = canonical_url
            try:
                validate_capture_entry_url(page_url, "tiktok")
            except ValueError:
                out["error"] = "page redirected away from an allowed TikTok URL"
                return out
            canonical = re.search(r"/(?:video|photo)/(\d+)", page_parts.path)
            final_host = page_parts.hostname or ""
            if not (final_host == "tiktok.com" or final_host.endswith(".tiktok.com")) or not canonical or (requested and requested.group(1) != canonical.group(1)):
                out["error"] = "requested post identity could not be verified"
                return out
            post_id = canonical.group(1)
            out["post_id"] = post_id
            states = await page.evaluate("""() => [...document.querySelectorAll('script')].flatMap(s => {
                try { return [JSON.parse(s.textContent)]; } catch { return []; }
            })""")
            post = post_from_states(states, post_id)
            metadata_url = page_url
            if post is None or not (video_urls(post) or photo_slides(post)):
                for endpoint in (f"https://www.tiktok.com/embed/v2/{post_id}",
                                 f"https://www.tiktok.com/embed/{post_id}"):
                    try:
                        response = await guarded_get(ctx.request, endpoint, timeout=30000)
                        if not response.ok:
                            continue
                        html = await response.text()
                    except Exception:
                        continue
                    parser = _StateParser()
                    parser.feed(html)
                    candidate = post_from_states(parser.states, post_id)
                    if candidate is not None and (video_urls(candidate) or photo_slides(candidate)):
                        post = candidate
                        metadata_url = endpoint
                        break
            if post is None or not (video_urls(post) or photo_slides(post)):
                out["error"] = "no media URL verified against requested post metadata"
                return out
            item = post.get("itemInfos", post)
            author = post.get("authorInfos") or post.get("author") or {}
            metadata_parts = urlparse(metadata_url)
            metadata_source = {
                "scheme": metadata_parts.scheme,
                "host": metadata_parts.hostname,
                "port": metadata_parts.port,
                "path": metadata_parts.path,
            }
            out.update(
                kind="video", description=item.get("text") or item.get("desc") or "",
                creator=author.get("uniqueId") or author.get("nickname"),
                post_metadata_verified=True, post_metadata_source=metadata_source,
            )
            slides = photo_slides(post)
            if slides:
                out.update(kind="note", expected_count=len(slides), downloaded_count=0, missing_slides=[],
                           slides=[], files=[])
                for number, candidates in enumerate(slides, 1):
                    dest = os.path.join(outdir, f"{post_id}_{number - 1}.webp")
                    saved = None
                    for candidate in candidates:
                        if not isinstance(candidate, str):
                            continue
                        source_parts = urlparse(candidate)
                        if source_parts.scheme.lower() != "https" or not TIKTOK.is_image_host(source_parts.hostname):
                            continue
                        try:
                            response = await guarded_get(ctx.request, candidate, headers={"Referer": page.url}, timeout=60000)
                            if not response.ok or declared_too_large(response, TIKTOK.max_bytes // TIKTOK.max_assets):
                                continue
                            image = await response.body()
                        except Exception:
                            continue
                        download_parts = urlparse(getattr(response, "url", candidate))
                        if (len(image) < capture_platforms.TIKTOK_MIN_SLIDE_BYTES
                                or download_parts.scheme.lower() != "https"
                                or not TIKTOK.is_image_host(download_parts.hostname)):
                            continue
                        with open(dest, "wb") as output:
                            output.write(image)
                        saved = {
                            "source_scheme": source_parts.scheme.lower(), "source_host": source_parts.hostname,
                            "download_scheme": download_parts.scheme.lower(), "download_host": download_parts.hostname,
                        }
                        break
                    out["slides"].append({"slide": number, "file": dest if saved else None,
                                          "downloaded": bool(saved), **(saved or {})})
                    if saved:
                        out["files"].append(dest)
                    else:
                        out["missing_slides"].append(number)
                out["downloaded_count"] = len(out["files"])
                out["ok"] = not out["missing_slides"]
                out["status"] = "complete" if out["ok"] else ("partial" if out["files"] else "failed")
                if out["ok"]:
                    out.update(media_source_verified=True,
                               source_verification=capture_platforms.TIKTOK_CAROUSEL_SOURCE)
                else:
                    out["error"] = "carousel has missing slides"
                return out
            dest = os.path.join(outdir, f"{post_id}.mp4")
            for media_field, media_url in video_url_entries(post):
                media_parts = urlparse(media_url)
                try:
                    response = await guarded_get(ctx.request, media_url, headers={"Referer": page.url}, timeout=60000)
                    if not response.ok:
                        continue
                    if declared_too_large(response, TIKTOK.max_bytes):
                        out["error_code"] = "size_limit_exceeded"
                        continue
                    body = await response.body()
                except Exception:
                    continue
                if len(body) <= 100_000 or body[4:8] != b"ftyp":
                    continue
                download_url = getattr(response, "url", media_url)
                download_parts = urlparse(download_url)
                download_host = (download_parts.hostname or "").lower().rstrip(".")
                if download_parts.scheme.lower() != "https" or not TIKTOK.is_media_host(download_host):
                    continue
                with open(dest, "wb") as output:
                    output.write(body)
                out.update(
                    file=dest, bytes=len(body), ok=True, status="complete",
                    media_source_verified=True,
                    source_verification="matched-tiktok-post-id-post-metadata-media-field",
                    media_source_field=media_field,
                    media_source_scheme=media_parts.scheme,
                    media_source_host=media_parts.hostname,
                    media_download_scheme=download_parts.scheme,
                    media_download_host=download_parts.hostname,
                )
                break
            if not out["ok"]:
                out["error"] = ("TikTok media exceeded the size limit" if out.get("error_code") == "size_limit_exceeded"
                                else "verified media could not be downloaded")
            return out
        finally:
            await browser.close()


def declared_too_large(response, limit):
    """True when the response declares a body larger than ``limit``; checked before reading it."""
    headers = getattr(response, "headers", None) or {}
    try:
        return int(headers.get("content-length") or 0) > limit
    except (TypeError, ValueError):
        return False


def capture_with_retry(url, outdir, attempts=3):
    """Retry missing post metadata; preserve explicit identity and download failures."""
    last = None
    for i in range(attempts):
        last = asyncio.run(capture(url, outdir))
        if last.get("ok") or last.get("error") != "no media URL verified against requested post metadata":
            break
        last["attempt"] = i + 1
        if i + 1 < attempts:
            time.sleep(3)
    return last


if __name__ == "__main__":
    from capture_base import collector_request, envelope

    request = collector_request(sys.argv[1:])
    result = envelope(capture_with_retry(request["url"], request["outdir"]), request)
    print(json.dumps(result, ensure_ascii=False, indent=2))
