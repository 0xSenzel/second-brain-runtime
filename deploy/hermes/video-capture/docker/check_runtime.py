"""Fail the image build if its unprivileged browser or full decoder is unusable."""
import asyncio
import importlib.metadata
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "scripts"))
from capture_youtube import downloader_options as youtube_downloader_options
from extract_video_info import _run, probe_media, validate_media_info, verify_full_decode
from playwright.async_api import async_playwright
from yt_dlp import YoutubeDL


def version_parts(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)+)", value)
    return tuple(int(part) for part in match.group(1).split(".")) if match else ()


yt_dlp_version = importlib.metadata.version("yt-dlp")
ejs_version = importlib.metadata.version("yt-dlp-ejs")
deno = shutil.which("deno")
assert version_parts(yt_dlp_version) == (2026, 8, 19), yt_dlp_version
assert version_parts(ejs_version) == (0, 8, 0), ejs_version
assert deno, "Deno is missing"
deno_output = subprocess.run([deno, "--version"], check=True, capture_output=True,
                             text=True, timeout=5, stdin=subprocess.DEVNULL).stdout
assert re.search(r"(?m)^deno\s+2\.9\.8(?:\s|$)", deno_output), deno_output
subprocess.run([deno, "eval", "console.log('runtime-ok')"], check=True,
               capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL)
with tempfile.TemporaryDirectory() as output:
    downloader_options = youtube_downloader_options(
        Path(output), "http://127.0.0.1:9", shutil.which("ffmpeg"), deno,
    )
    downloader_options["progress_hooks"] = [lambda _status: None]
    downloader_options["postprocessor_hooks"] = [lambda _event: None]
    with YoutubeDL(downloader_options) as downloader:
        assert downloader.params["allowed_extractors"] == downloader_options["allowed_extractors"]
        assert downloader.params["ignoreconfig"] is True
        assert downloader.params["plugin_dirs"] == []
        assert downloader.params["remote_components"] == set()
        assert downloader.params["js_runtimes"]["deno"]["path"] == deno
        assert downloader.params["format"] == downloader_options["format"]
        assert downloader.params["noplaylist"] is True
        assert downloader.params["external_downloader"] is None
        assert downloader.get_info_extractor("Youtube") is not None


async def check_browser():
    with tempfile.TemporaryDirectory(dir=Path.home()) as profile:
        async with async_playwright() as playwright:
            context = await playwright.chromium.launch_persistent_context(profile, headless=False)
            page = context.pages[0]
            await page.set_content("<title>capture runtime</title>")
            assert await page.title() == "capture runtime"
            await context.close()


asyncio.run(check_browser())
with tempfile.TemporaryDirectory() as folder:
    path = Path(folder) / "decode.mp4"
    _run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=160x120:d=1",
          "-f", "lavfi", "-i", "sine=duration=1", "-c:v", "libx264", "-c:a", "aac", "-shortest", str(path)])
    verify_full_decode(path, validate_media_info(probe_media(path)))
print(f"capture runtime verified: yt-dlp {yt_dlp_version}, EJS {ejs_version}, Deno 2.9.8, headed Chromium, writable profile, full audio/video decode")
