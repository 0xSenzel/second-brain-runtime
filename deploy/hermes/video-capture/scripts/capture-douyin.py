#!/opt/hermes/.venv/bin/python
# Absolute interpreter on purpose, same reason as capture-post.py: the terminal
# tool runs a login shell and /etc/profile resets PATH, so bare `python` is the
# system one without dependencies.
"""Capture a Douyin post by letting a real browser fetch it.

Same principle as capture-post.py — never construct a request the platform has
to accept — with three Douyin-specific requirements. All three were established
by testing on 16 Aug 2026; each one alone is the difference between a captured
post and an empty page shell.

  1. Headed, not headless. A headless Chromium is bounced off /video/<id> onto
     the /jingxuan feed and never issues the detail call. Headed on the same
     profile loads the post. There is no display in the container, so the
     script starts its own Xvfb when DISPLAY is unset.
  2. The browser's native user agent. It reflects the actual Chromium version
     and Linux architecture, so it cannot drift from the PM-managed binary or
     claim that a Linux container is macOS.
  3. Full Chromium, not the headless shell — the shell cannot run headed. The
     Docker image resolves the PM-pinned full browser through
     PLAYWRIGHT_BROWSERS_PATH; the writable cache remains a local fallback.

No login and no request signing: the profile stays anonymous, and the page
signs its own detail call, which carries play_addr. The media URL is read out
of Douyin's own response rather than reconstructed.

Use matching post detail metadata for videos and image posts. DOM-only image
fallbacks retain an unverified total and cannot claim complete capture.

Usage: capture-douyin.py <url> [outdir]
Prints a JSON object describing what was captured.
"""
import asyncio, json, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import capture_platforms
from browser_network_guard import (
    install_public_network_guard, guarded_get, guarded_download, playwright_proxy, validate_capture_entry_url,
)

PROFILE = os.environ.get("DOUYIN_PROFILE", "/opt/data/cache/douyin-profile")
DOUYIN = capture_platforms.get("douyin")
def _browsers_path():
    """Where a *full* Chromium lives. The image ships the headless shell too,
    and the shell cannot run headed, so presence of the directory is not enough
    — look for the real binary.

    The Dockerfile installs full Chromium into the image path. Until that image
    is rebuilt, the copy under /opt/data/cache/pw is what exists; this prefers
    the image and falls back, so both states work.
    """
    if os.environ.get("DOUYIN_BROWSERS"):
        return os.environ["DOUYIN_BROWSERS"]
    binaries = (
        "chrome-linux64/chrome", "chromium-linux-arm64/chromium",
        "chrome-linux-arm64/chrome", "chrome-linux/chrome",
        "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chrome-mac-x64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
    )
    for root in (os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), "/opt/data/cache/pw"):
        if not root or not os.path.isdir(root):
            continue
        for name in os.listdir(root):
            if not name.startswith("chromium-"):
                continue
            if any(os.path.exists(os.path.join(root, name, b)) for b in binaries):
                return root
    # Nothing found: leave whatever is configured alone and let Playwright's own
    # error say so, rather than pointing it at a path that does not exist.
    return None


BROWSERS = _browsers_path()
if BROWSERS:
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = BROWSERS

# Scratch older than this is from a finished capture; the note is what persists.
PRUNE_AGE_HOURS = 6
POST_PATH = re.compile(r"/(?:video|note)/(\d+)/?")
LANDING_GRACE_SECONDS = 18
HYDRATION_TIMEOUT_SECONDS = 120


def _post_id(url):
    match = POST_PATH.fullmatch(urlparse(url).path)
    if match:
        try:
            validate_capture_entry_url(url, "douyin")
        except ValueError:
            return None
        return match.group(1)


def progress(stage, **fields):
    """Emit only explicit, non-secret fields; leave stdout for the result."""
    print(json.dumps({"stage": stage, "time": round(time.monotonic(), 1), **fields}),
          file=sys.stderr, flush=True)


def ensure_display():
    """The CLI's xvfb-run wrapper owns the display for the capture lifetime."""
    return os.environ.get("DISPLAY")


def run_with_display(argv):
    """Let xvfb-run select an available display, wait for it, and clean it up."""
    runner = shutil.which("xvfb-run")
    if runner is None:
        print(json.dumps({"ok": False, "status": "failed", "media_source_verified": False,
                          "error": "no X display and xvfb-run is not available"}))
        return 1
    server_num = os.environ.get("DOUYIN_DISPLAY", ":99").lstrip(":")
    return subprocess.run([
        runner, "-a", f"--server-num={server_num}", "-s", "-screen 0 1470x956x24",
        sys.executable, str(Path(__file__).resolve()), *argv,
    ]).returncode


def _is_scratch(name):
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
                shutil.rmtree(path)
            else:
                freed += st.st_size
                os.remove(path)
            removed += 1
        except OSError:
            pass
    return removed, freed


NOTE_JS = """() => {
  const meta = (n) => (document.querySelector(`meta[name="${n}"]`) || {}).content || '';
  // The meta description holds the caption but truncates it mid-sentence. Use
  // its opening as a needle to find the caption element in the DOM, then take
  // the smallest element that still contains it — anything larger is a wrapper
  // that drags in the recommendations rail.
  let full = '';
  const needle = meta('description').replace(/\\s+/g, ' ').trim().slice(0, 18);
  if (needle) {
    let best = null;
    document.querySelectorAll('span,div,p,h1').forEach(el => {
      const t = (el.innerText || '').replace(/\\s+/g, ' ');
      if (!t.includes(needle)) return;
      if (!best || t.length < best.length) best = t;
    });
    if (best && best.length < 4000) full = best.trim();
  }
  return {
    desc: full || meta('description'),
    meta_desc: meta('description'),
    imgs: [...new Set([...document.querySelectorAll('img')].map(i => i.src)
        .filter(s => s.includes('tplv-dy-aweme-images')))],
  };
}"""


async def _download(ctx, urls, referer, dest, min_bytes):
    for u in urls:
        try:
            resp = await guarded_get(ctx.request, u, headers={"Referer": referer}, timeout=60000)
            if not resp.ok:
                continue
            body = await resp.body()
        except Exception:
            continue
        # Guard against an error page being saved as media.
        if len(body) < min_bytes:
            continue
        open(dest, "wb").write(body)
        return len(body)
    return 0


def _douyin_detail_source(url):
    """Return safe provenance only for Douyin's HTTPS aweme/detail endpoint."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return None
    allowed = (host == "douyin.com" or host.endswith(".douyin.com")
               or host == "iesdouyin.com" or host.endswith(".iesdouyin.com"))
    if (parsed.scheme.lower() != "https" or not allowed or port not in (None, 443)
            or parsed.path not in ("/aweme/v1/web/aweme/detail", "/aweme/v1/web/aweme/detail/")):
        return None
    return {"scheme": "https", "host": host, "port": port or 443,
            "path": "/aweme/v1/web/aweme/detail"}


def _valid_https_media_url(url):
    """Require a credential-free HTTPS URL; guarded_get checks public IPs."""
    try:
        parsed = urlparse(url)
        return (parsed.scheme.lower() == "https" and bool(parsed.hostname)
                and not parsed.username and not parsed.password
                and parsed.port in (None, 443))
    except (TypeError, ValueError):
        return False


async def _download_verified_video(ctx, candidates, referer, dest, expected_duration_ms):
    """Publish a video only after its metadata duration and full decode verify."""
    try:
        expected_ms = int(expected_duration_ms)
    except (TypeError, ValueError):
        return {"error": "matched post metadata has no valid video duration"}
    if expected_ms <= 0:
        return {"error": "matched post metadata has no positive video duration"}

    from extract_video_info import probe_media, validate_media_info, verify_full_decode

    expected_seconds = expected_ms / 1000
    tolerance_seconds = max(1.0, expected_seconds * 0.01)
    errors = []
    for source_field, media_url in candidates:
        temporary_path = None
        try:
            if not _valid_https_media_url(media_url):
                errors.append(f"{source_field}: media URL is not a valid HTTPS URL")
                continue
            with tempfile.NamedTemporaryFile(
                    prefix=".douyin-capture-", suffix=".part", dir=os.path.dirname(dest),
                    delete=False) as temporary:
                temporary_path = temporary.name

            progress("media_download", field=source_field, host=urlparse(media_url).hostname)
            last_progress = time.monotonic()

            def downloaded(size):
                nonlocal last_progress
                if time.monotonic() - last_progress >= 5:
                    progress("media_download", bytes=size)
                    last_progress = time.monotonic()

            response = await guarded_download(
                media_url, temporary_path, headers={"Referer": referer}, progress=downloaded,
                max_bytes=DOUYIN.max_bytes,
            )
            if response["bytes"] < 100_000:
                errors.append(f"{source_field}: response was smaller than 100 KB")
                continue

            progress("media_probe", bytes=response["bytes"])
            media = validate_media_info(probe_media(Path(temporary_path)))
            progress("full_decode", duration_s=media["duration_seconds"])
            verify_full_decode(Path(temporary_path), media)
            delta_seconds = abs(media["duration_seconds"] - expected_seconds)
            if delta_seconds > tolerance_seconds:
                raise ValueError(
                    f"decoded duration {media['duration_seconds']:.3f}s differs from "
                    f"post metadata {expected_seconds:.3f}s by more than "
                    f"{tolerance_seconds:.3f}s"
                )

            os.replace(temporary_path, dest)
            temporary_path = None
            media_host = (urlparse(media_url).hostname or "").lower().rstrip(".")
            download_host = (urlparse(response["url"]).hostname or "").lower().rstrip(".")
            progress("complete", bytes=media["size_bytes"], duration_s=media["duration_seconds"])
            return {
                "file": dest, "bytes": media["size_bytes"],
                "duration_ms": expected_ms, "duration_s": round(expected_seconds),
                "media_duration_s": media["duration_seconds"],
                "duration_delta_s": round(delta_seconds, 3),
                "media_source_field": source_field,
                "media_source_scheme": "https",
                "media_source_host": media_host, "media_download_host": download_host,
                "media_download_scheme": "https",
                "integrity": {
                    "status": "complete", "full_decode": True,
                    "streams_checked": "all video and audio streams",
                    "duration_matches_post_metadata": True,
                    "duration_tolerance_s": tolerance_seconds,
                },
            }
        except Exception as exc:
            # Client exceptions can contain the signed request URL.
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            errors.append(f"{source_field}: {reason}")
            progress("media_candidate_failed", field=source_field, error_type=type(exc).__name__)
        finally:
            if temporary_path:
                try:
                    os.unlink(temporary_path)
                except OSError:
                    pass
    failure = {"error": "no candidate passed full-video verification" +
                        (f" ({'; '.join(errors[-3:])})" if errors else "")}
    if any("exceeded the size limit" in error for error in errors):
        failure["error_code"] = "size_limit_exceeded"
    return failure


async def download_slides(ctx, urls, referer, outdir, post_id, *, expected_count_known):
    """Keep slide order and report each missing asset without claiming completeness."""
    slides, files, missing = [], [], []
    for number, candidates in enumerate(urls, 1):
        dest = os.path.join(outdir, f"{post_id}_{number - 1}.webp")
        try:
            size = await _download(ctx, candidates, referer, dest, 10_000)
        except Exception:
            size = 0
        slides.append({"slide": number, "file": dest if size else None, "downloaded": bool(size)})
        if size:
            files.append(dest)
        else:
            missing.append(number)
    complete = bool(urls) and expected_count_known and not missing
    result = {
        "files": files, "slides": slides, "expected_count": len(urls) if expected_count_known else None,
        "discovered_count": len(urls), "downloaded_count": len(files), "missing_slides": missing,
        "expected_count_known": expected_count_known, "ok": complete,
        "status": "complete" if complete else ("partial" if files else "failed"),
    }
    if not complete:
        result["error"] = "carousel has missing slides" if missing else "carousel total could not be verified"
    return result


async def capture(url, outdir):
    from playwright.async_api import async_playwright

    validate_capture_entry_url(url, "douyin")

    out = {"url": url, "ok": False, "status": "failed", "media_source_verified": False}
    host = urlparse(url).hostname or ""
    if urlparse(url).scheme not in {"http", "https"} or not (
            host in {"douyin.com", "iesdouyin.com"} or host.endswith((".douyin.com", ".iesdouyin.com"))):
        out["error"] = "provide a Douyin URL"
        return out
    os.makedirs(outdir, exist_ok=True)
    os.makedirs(PROFILE, exist_ok=True)
    n, b = prune(outdir)
    if n:
        out["pruned"] = {"files": n, "mb": round(b / 1048576, 1)}

    display = ensure_display()
    if not display and sys.platform != "darwin":
        out["error"] = "no X display and Xvfb not available; headed Chromium cannot start"
        return out

    detail = {}
    detail_source = {}
    target_id = _post_id(url)
    hydration_waited = 0
    denied_status = None
    async with async_playwright() as p:
        progress("browser_launch")
        ctx = await p.chromium.launch_persistent_context(
            PROFILE, headless=False, locale="zh-CN",
            viewport={"width": 1470, "height": 956},
            service_workers="block",
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            **({"proxy": playwright_proxy()} if playwright_proxy() else {}),
        )
        await install_public_network_guard(ctx)
        pg = ctx.pages[0] if ctx.pages else await ctx.new_page()

        async def on_resp(r):
            nonlocal denied_status, target_id
            source = _douyin_detail_source(r.url)
            if detail or source is None:
                return
            progress("detail_response", path=urlparse(r.url).path, status=r.status)
            if not r.ok:
                requested_id = target_id or _post_id(pg.url)
                if r.status in (401, 403) and requested_id:
                    response_ids = parse_qs(urlparse(r.url).query).get("aweme_id")
                    if response_ids == [requested_id]:
                        target_id = requested_id
                        denied_status = r.status
                return
            try:
                j = await r.json()
            except Exception:
                progress("detail_parse_failed")
                return
            candidate = j.get("aweme_detail") if isinstance(j, dict) else None
            if detail or not isinstance(candidate, dict):
                return
            current_id = _post_id(pg.url)
            if (current_id and current_id == (target_id or current_id)
                    and str(candidate.get("aweme_id") or "") == current_id):
                target_id = current_id
                detail.update(candidate)
                detail_source.update(source)
                progress("metadata_matched", post_id=str(candidate.get("aweme_id")))
            else:
                progress("metadata_unmatched")
        pg.on("response", lambda r: asyncio.create_task(on_resp(r)))

        # A cold profile can land on the feed before its cookies are set.
        for attempt in (1, 2):
            progress("navigation", attempt=attempt)
            try:
                await pg.goto(url, wait_until="commit", timeout=90000)
            except Exception as e:
                out["goto_error"] = type(e).__name__
                progress("navigation_failed", error_type=type(e).__name__)
            for _ in range(LANDING_GRACE_SECONDS):
                current_id = _post_id(pg.url)
                if current_id and current_id == (target_id or current_id):
                    break
                await pg.wait_for_timeout(1000)
            target_id = target_id or _post_id(pg.url)
            if target_id is None or _post_id(pg.url) != target_id:
                if denied_status is not None:
                    break
                continue
            progress("hydration_wait", post_id=target_id, timeout_seconds=HYDRATION_TIMEOUT_SECONDS)
            while (not detail and hydration_waited < HYDRATION_TIMEOUT_SECONDS
                   and _post_id(pg.url) == target_id):
                await pg.wait_for_timeout(1000)
                hydration_waited += 1
            if _post_id(pg.url) == target_id or denied_status is not None:
                break
            detail.clear()
            detail_source.clear()

        out["final_url"] = pg.url
        if denied_status is not None and (not detail or _post_id(pg.url) != target_id):
            out.update(
                post_id=target_id,
                error_code="request_blocked",
                detail_http_status=denied_status,
                error=f"Douyin access denied for post {target_id} (HTTP {denied_status}). "
                      "If you have a local video file, you can use it for analysis.",
            )
            progress("request_blocked", post_id=target_id, status=denied_status)
            await ctx.close()
            return out
        try:
            validate_capture_entry_url(pg.url, "douyin")
        except ValueError:
            out["error"] = "requested post resolved to an untrusted or non-HTTPS host"
            await ctx.close()
            return out
        if target_id is None or _post_id(pg.url) != target_id:
            out["error"] = "requested post identity could not be verified"
            await ctx.close()
            return out
        out["post_id"] = target_id

        if detail and str(detail.get("aweme_id") or "") == out["post_id"]:
            out["post_metadata_verified"] = True
            out["post_metadata_source"] = dict(detail_source)
            out["kind"] = "note" if detail.get("images") else "video"
            out["post_id"] = detail.get("aweme_id") or out.get("post_id")
            author = detail.get("author") or {}
            out["creator"] = author.get("nickname")
            out["creator_id"] = author.get("unique_id") or author.get("short_id")
            out["description"] = detail.get("desc")
            stats = detail.get("statistics") or {}
            out["stats"] = {"likes": stats.get("digg_count"),
                            "comments": stats.get("comment_count"),
                            "shares": stats.get("share_count")}
            if detail.get("images"):
                urls = [image.get("url_list") or [] for image in detail["images"]]
                out.update(await download_slides(
                    ctx, urls, pg.url, outdir, out["post_id"], expected_count_known=True,
                ))
                out["media_source_verified"] = bool(out.get("ok"))
                if out["media_source_verified"]:
                    out["source_verification"] = "matched-post-image-metadata"
            else:
                v = detail.get("video") or {}
                cands = []
                for key in ("play_addr_h264", "play_addr", "download_addr"):
                    cands += [(key, candidate) for candidate in
                              ((v.get(key) or {}).get("url_list") or [])]
                dest = os.path.join(outdir, f"{out['post_id']}.mp4")
                verified = await _download_verified_video(
                    ctx, cands, pg.url, dest, v.get("duration"),
                )
                if verified.get("file"):
                    out.update(verified, ok=True, status="complete")
                    out["media_source_verified"] = True
                    out["source_verification"] = "matched-aweme-detail-media-full-decode"
                else:
                    out["error"] = verified.get("error") or "no downloadable play_addr"
                    if verified.get("error_code"):
                        out["error_code"] = verified["error_code"]
        else:
            # A server-rendered note may have images but no detail response.
            data = await pg.evaluate(NOTE_JS) if urlparse(pg.url).path.startswith("/note/") else {}
            if not data.get("imgs"):
                out.update(
                    error_code="douyin_hydration_timeout",
                    error=f"Douyin post {target_id} produced no matching metadata after {hydration_waited} seconds",
                )
                progress("hydration_timeout", post_id=target_id, waited_seconds=hydration_waited)
                await ctx.close()
                return out
            out["kind"] = "note"
            out["description"] = data.get("desc") or ""
            # The creator's name is only reliably available in the meta line.
            m = re.search(r"-\s*([^-]+?)于\d{8}发布", data.get("meta_desc") or "")
            if m:
                out["creator"] = m.group(1).strip()
            out.update(await download_slides(
                ctx, [[u] for u in data["imgs"]], pg.url, outdir, out["post_id"],
                expected_count_known=False,
            ))
            out["source_verification"] = "page-only; media association and total unverified"

        await ctx.close()
    return out


if __name__ == "__main__":
    if sys.platform != "darwin" and not os.environ.get("DISPLAY"):
        raise SystemExit(run_with_display(sys.argv[1:]))
    from capture_base import collector_request, envelope

    request = collector_request(sys.argv[1:])
    result = envelope(asyncio.run(capture(request["url"], request["outdir"])), {**request, "platform": request.get("platform") or "douyin"})
    print(json.dumps(result, ensure_ascii=False, indent=2))
