#!/opt/hermes/.venv/bin/python
"""Capture a public Instagram post or Reel by letting a real browser open its share link.

Same principle as capture-post.py and capture-douyin.py: never construct a request the
platform has to accept and never sign in. The browser opens the public post page, the way
anyone who clicks the share link does. The collector reads the post's media from data the
page itself loads (its JSON responses and inline JSON), matched to the requested shortcode,
then downloads that media from Instagram's CDN.

A post behind a login wall fails with error_code access_required.

Usage: capture-instagram.py URL [OUTDIR] | capture-instagram.py --request PATH
Prints a JSON object describing what was captured.
"""
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import capture_platforms
from platform_instagram import CAROUSEL_SOURCE, VIDEO_SOURCE
from browser_network_guard import (
    NameResolutionError, guarded_download, install_public_network_guard, playwright_proxy,
    validate_capture_entry_url,
)

INSTAGRAM = capture_platforms.get("instagram")
METADATA_WAIT_SECONDS = 20
MEDIA_KEYS = ("video_versions", "image_versions2", "carousel_media", "video_url", "display_url",
              "edge_sidecar_to_children")
LOGIN_PATHS = ("/accounts/login", "/challenge")


def progress(stage, **fields):
    print(json.dumps({"stage": stage, "time": round(time.monotonic(), 1), **fields}), file=sys.stderr, flush=True)


def find_item(value, shortcode):
    """The post object for ``shortcode`` anywhere in parsed page data, or None."""
    if isinstance(value, dict):
        if (str(value.get("code") or value.get("shortcode") or "") == shortcode
                and any(key in value for key in MEDIA_KEYS)):
            return value
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return None
    for child in children:
        found = find_item(child, shortcode)
        if found is not None:
            return found
    return None


def _first_party(urls):
    keep = []
    for url in urls:
        if not isinstance(url, str):
            continue
        parsed = urlparse(url)
        if parsed.scheme == "https" and INSTAGRAM.is_media_host(parsed.hostname):
            keep.append(url)
    return keep


def _video_urls(node):
    versions = node.get("video_versions") or []
    return _first_party([v.get("url") for v in versions if isinstance(v, dict)] + [node.get("video_url")])


def _image_urls(node):
    candidates = (node.get("image_versions2") or {}).get("candidates") or []
    return _first_party([c.get("url") for c in candidates if isinstance(c, dict)] + [node.get("display_url")])


def _is_video(node):
    return bool(node.get("video_versions") or node.get("video_url") or node.get("is_video"))


def media_slides(item):
    """[(media_type, candidate URLs)] in post order. One entry for a single video or photo."""
    children = item.get("carousel_media") or [
        edge.get("node") or {} for edge in (item.get("edge_sidecar_to_children") or {}).get("edges") or []]
    nodes = children or [item]
    return [("video", _video_urls(node)) if _is_video(node) else ("image", _image_urls(node)) for node in nodes]


def post_details(item):
    user = item.get("user") or item.get("owner") or {}
    caption = item.get("caption")
    if isinstance(caption, dict):
        text = caption.get("text")
    else:
        edges = (item.get("edge_media_to_caption") or {}).get("edges") or []
        text = ((edges[0].get("node") or {}).get("text")) if edges else None
    duration = item.get("video_duration")
    try:
        duration_ms = round(float(duration) * 1000) if duration else None
    except (TypeError, ValueError):
        duration_ms = None
    return {"creator": user.get("username"), "description": text or "", "duration_ms": duration_ms}


def is_network_failure(error):
    if isinstance(error, (NameResolutionError, ConnectionError, TimeoutError, asyncio.TimeoutError)):
        return True
    return type(error).__name__ in {"Error", "TimeoutError"} and (
        "net::ERR_" in str(error) or "Timeout" in str(error))


async def download(url, dest, max_bytes):
    """Stream one CDN file through the egress proxy; return (bytes, download host)."""
    response = await guarded_download(url, str(dest), headers={"Referer": "https://www.instagram.com/"},
                                      max_bytes=max_bytes)
    return response["bytes"], urlparse(response["url"]).hostname


async def capture(url, outdir):
    from playwright.async_api import async_playwright
    from extract_video_info import probe_media, validate_media_info, verify_full_decode

    out = {"url": url, "submitted_url": url, "platform": "instagram", "ok": False, "status": "failed",
           "media_source_verified": False}
    try:
        validate_capture_entry_url(url, "instagram")
    except ValueError as error:
        out.update(error=str(error), error_code="unsupported_source")
        return out
    shortcode = INSTAGRAM.post_id(url)
    os.makedirs(outdir, exist_ok=True)
    responses = []

    async with async_playwright() as p:
        options = {"headless": True, "args": ["--no-sandbox"]}
        if playwright_proxy():
            options["proxy"] = playwright_proxy()
        browser = await p.chromium.launch(**options)
        ctx = await browser.new_context(locale="en-US", service_workers="block")
        try:
            await install_public_network_guard(ctx)
            page = await ctx.new_page()

            async def keep_json(response):
                parsed = urlparse(response.url)
                if not INSTAGRAM.matches_host(parsed.hostname) or "json" not in (response.headers.get("content-type") or ""):
                    return
                try:
                    responses.append((parsed, await response.json()))
                except Exception:
                    pass

            page.on("response", lambda r: asyncio.create_task(keep_json(r)))
            progress("navigation", shortcode=shortcode)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception as error:
                out["error"] = f"Instagram page did not load: {type(error).__name__}"
                if is_network_failure(error):
                    out["error_code"] = "network_error"
                return out

            item, source = None, None
            for _ in range(METADATA_WAIT_SECONDS):
                path = urlparse(page.url).path
                if path.startswith(LOGIN_PATHS):
                    break
                for parsed, data in list(responses):
                    item = find_item(data, shortcode)
                    if item is not None:
                        source = parsed
                        break
                if item is None:
                    scripts = await page.evaluate("""() => [...document.querySelectorAll('script[type="application/json"]')]
                        .flatMap(s => { try { return [JSON.parse(s.textContent)]; } catch { return []; } })""")
                    item = find_item(scripts, shortcode)
                    if item is not None:
                        source = urlparse(page.url)
                if item is not None:
                    break
                await page.wait_for_timeout(1000)

            page_parts = urlparse(page.url)
            out["final_url"] = f"https://www.instagram.com{page_parts.path}"
            if page_parts.path.startswith(LOGIN_PATHS):
                out.update(error="Instagram asked for a login to view this post", error_code="access_required")
                progress("login_wall")
                return out
            if INSTAGRAM.post_id(out["final_url"]) != shortcode:
                out.update(error="Instagram redirected away from the requested post", error_code="access_required")
                return out
            if item is None:
                out["error"] = "no media matched the requested post"
                progress("metadata_missing", shortcode=shortcode)
                return out
            out.update(post_id=shortcode, post_metadata_verified=True,
                       post_metadata_source={"scheme": source.scheme, "host": source.hostname,
                                             "port": source.port, "path": source.path},
                       **post_details(item))
            progress("metadata_matched", shortcode=shortcode)
        finally:
            await browser.close()

    slides = media_slides(item)
    if not slides or len(slides) > INSTAGRAM.max_assets:
        out["error"] = "the post has no capturable media or too many slides"
        return out
    single_video = len(slides) == 1 and slides[0][0] == "video"
    if single_video:
        return await capture_video(out, slides[0][1], Path(outdir) / f"{shortcode}.mp4",
                                   probe_media, validate_media_info, verify_full_decode)
    return await capture_slides(out, slides, Path(outdir), shortcode)


async def capture_video(out, candidates, dest, probe_media, validate_media_info, verify_full_decode):
    errors = []
    for media_url in candidates:
        temporary = dest.with_suffix(".part")
        try:
            progress("media_download", host=urlparse(media_url).hostname)
            size, download_host = await download(media_url, temporary, INSTAGRAM.max_bytes)
            media = validate_media_info(probe_media(temporary))
            verify_full_decode(temporary, media)
            if out.get("duration_ms"):
                expected = out["duration_ms"] / 1000
                if abs(media["duration_seconds"] - expected) > max(1.0, expected * 0.01):
                    raise ValueError("decoded duration does not match the post metadata")
            os.replace(temporary, dest)
            out.update(
                kind="video", ok=True, status="complete", file=str(dest), bytes=size,
                media_duration_s=media["duration_seconds"], media_source_verified=True,
                source_verification=VIDEO_SOURCE,
                media_source_scheme="https", media_source_host=urlparse(media_url).hostname,
                media_download_scheme="https", media_download_host=download_host,
                integrity={"status": "complete", "full_decode": True,
                           "duration_matches_post_metadata": bool(out.get("duration_ms"))},
            )
            progress("complete", bytes=size)
            return out
        except Exception as error:
            reason = str(error) if isinstance(error, ValueError) else type(error).__name__
            errors.append(reason)
            if "exceeded the size limit" in reason:
                out["error_code"] = "size_limit_exceeded"
            progress("media_candidate_failed", error_type=type(error).__name__)
        finally:
            temporary.unlink(missing_ok=True)
    out.update(kind="video", error="no media candidate passed verification" + (f" ({errors[-1]})" if errors else ""))
    return out


async def capture_slides(out, slides, outdir, shortcode):
    out.update(kind="note", expected_count=len(slides), downloaded_count=0, missing_slides=[], slides=[], files=[])
    per_slide = INSTAGRAM.max_bytes // INSTAGRAM.max_assets
    for number, (media_type, candidates) in enumerate(slides, 1):
        dest = outdir / f"{shortcode}_{number - 1}.{'mp4' if media_type == 'video' else 'jpg'}"
        saved = None
        for candidate in candidates:
            try:
                _, download_host = await download(candidate, dest, per_slide)
            except Exception:
                dest.unlink(missing_ok=True)
                continue
            saved = {"source_scheme": "https", "source_host": urlparse(candidate).hostname,
                     "download_scheme": "https", "download_host": download_host}
            break
        out["slides"].append({"slide": number, "file": str(dest) if saved else None, "downloaded": bool(saved),
                              "media_type": media_type, **(saved or {})})
        if saved:
            out["files"].append(str(dest))
        else:
            out["missing_slides"].append(number)
    out["downloaded_count"] = len(out["files"])
    out["ok"] = not out["missing_slides"]
    out["status"] = "complete" if out["ok"] else ("partial" if out["files"] else "failed")
    if out["ok"]:
        out.update(media_source_verified=True, source_verification=CAROUSEL_SOURCE)
    else:
        out["error"] = "carousel has missing slides"
    return out


def capture_with_retry(url, outdir, attempts=2):
    """Retry once when the page loaded but its post data had not arrived."""
    last = None
    for attempt in range(1, attempts + 1):
        last = asyncio.run(capture(url, outdir))
        if last.get("ok") or last.get("error") != "no media matched the requested post":
            break
        last["attempt"] = attempt
        if attempt < attempts:
            time.sleep(3)
    return last


if __name__ == "__main__":
    from capture_base import collector_request, envelope

    request = collector_request(sys.argv[1:])
    result = envelope(capture_with_retry(request["url"], request["outdir"]), request)
    print(json.dumps(result, ensure_ascii=False, indent=2))
