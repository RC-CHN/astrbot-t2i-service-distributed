"""Real Chromium regression tests. Enable with RUN_BROWSER_TESTS=1."""
import asyncio
import base64
import os
import struct
import time
import zlib
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from t2i_service.api import app
from t2i_service.config import Settings
from t2i_service.render import Text2ImgRender, ScreenshotOptions, RenderLimitError, RenderBusyError
from t2i_service.render.assets import AssetResolution

pytestmark = pytest.mark.skipif(os.getenv("RUN_BROWSER_TESTS") != "1", reason="real Chromium tests are opt-in")


def png_size(image):
    assert image.startswith(b"\x89PNG\r\n\x1a\n")
    return struct.unpack(">II", image[16:24])


def test_actual_screenshot_scale_long_page_and_limit_recovery():
    async def scenario():
        render = Text2ImgRender(Settings(_env_file=None, RENDER_BROWSER_COUNT=1, BROWSER_MAX_RENDERS=3))
        try:
            for level, expected in [("normal", (320, 240)), ("high", (416, 312)), ("ultra", (576, 432))]:
                image = await render.html2pic_bytes("<style>body{margin:0}</style><h1>你好 🌏</h1>",
                    ScreenshotOptions(viewport_width=320, viewport_height=240, device_scale_factor_level=level))
                assert png_size(image) == expected
            assert render.browser is None  # rotation completed only after contexts drained
            assert render.healthy
            image = await render.html2pic_bytes("<style>body{margin:0}</style><div style='height:12000px'>long chat</div>", ScreenshotOptions())
            assert png_size(image) == (800, 12000)
            with pytest.raises(RenderLimitError):
                await render.html2pic_bytes("<div style='height:1000000px'>too large</div>", ScreenshotOptions())
            assert png_size(await render.html2pic_bytes("healthy after rejection", ScreenshotOptions())) == (800, 720)
            assert render.browser is None or len(render.browser.contexts) == 0
        finally:
            await render.terminate()
    asyncio.run(scenario())


@pytest.mark.parametrize("js_enabled", [True, False])
def test_stalled_image_and_polling_do_not_require_network_idle(js_enabled):
    async def scenario():
        release = asyncio.Event()
        handlers = set()
        requested = set()
        async def serve(reader, writer):
            task = asyncio.current_task()
            handlers.add(task)
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                if b"/stall-font" in request:
                    requested.add("font")
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nAccess-Control-Allow-Origin: *\r\n"
                        b"Content-Type: font/woff2\r\nContent-Length: 999999\r\n\r\n"
                    )
                    await writer.drain()
                    await release.wait()
                elif b"/stall" in request:
                    requested.add("image")
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: 999999\r\n\r\n")
                    await writer.drain()
                    await release.wait()
                else:
                    writer.write(b"HTTP/1.1 200 OK\r\nAccess-Control-Allow-Origin: *\r\nContent-Length: 2\r\n\r\nok")
                    await writer.drain()
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.close()
                handlers.discard(task)
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        render = Text2ImgRender(Settings(_env_file=None, RENDER_JAVASCRIPT_ENABLED=js_enabled,
            RENDER_ASSET_TIMEOUT_MS=250, RENDER_TIMEOUT=10))
        try:
            await render.start()
            html = f"""<style>@font-face{{font-family:'Stall';src:url('http://127.0.0.1:{port}/stall-font') format('woff2')}} body{{font-family:'Stall'}}</style>
                <h1>Visible despite slow external asset</h1><img src='http://127.0.0.1:{port}/stall'>
                <script>setInterval(() => fetch('http://127.0.0.1:{port}/poll'), 30);</script>"""
            started = time.monotonic()
            image = await render.html2pic_bytes(html, ScreenshotOptions())
            assert png_size(image) == (800, 720)
            assert {"image", "font"} <= requested
            assert time.monotonic() - started < 5
            assert render.browser is None or len(render.browser.contexts) == 0
        finally:
            release.set()
            server.close()
            await server.wait_closed()
            if handlers:
                await asyncio.gather(*list(handlers))
            await render.terminate()
    asyncio.run(scenario())


def test_browser_crash_recovers_and_burst_is_bounded():
    async def scenario():
        render = Text2ImgRender(Settings(_env_file=None, RENDER_CONCURRENCY=2, RENDER_QUEUE_SIZE=2))
        try:
            await render.start()
            await render.browser.close()
            results = await asyncio.gather(*(render.html2pic_bytes("<h1>burst</h1>", ScreenshotOptions()) for _ in range(10)), return_exceptions=True)
            assert sum(isinstance(result, bytes) for result in results) == 4
            assert sum(isinstance(result, RenderBusyError) for result in results) == 6
            assert render._pending == 0 and render._active == 0
            assert render.browser is None or len(render.browser.contexts) == 0
        finally:
            await render.terminate()
    asyncio.run(scenario())


@pytest.fixture(autouse=True)
def browser_executable_override(monkeypatch):
    """Optional locally cached Chromium override; release images use bundled browser."""
    executable = os.getenv("TEST_BROWSER_EXECUTABLE")
    if executable:
        from playwright.async_api import BrowserType
        original = BrowserType.launch
        async def launch(self, *args, **kwargs):
            kwargs["executable_path"] = executable
            return await original(self, *args, **kwargs)
        monkeypatch.setattr(BrowserType, "launch", launch)


def test_script_hang_times_out_and_next_request_recovers():
    from t2i_service.render import RenderTimeoutError
    async def scenario():
        render = Text2ImgRender(Settings(_env_file=None, RENDER_TIMEOUT=1))
        try:
            await render.start()
            with pytest.raises(RenderTimeoutError):
                await render.html2pic_bytes("<script>while(true){}</script>", ScreenshotOptions())
            assert render._active == 0 and render._pending == 0
            image = await render.html2pic_bytes("healthy after script timeout", ScreenshotOptions())
            assert png_size(image) == (800, 720)
        finally:
            await render.terminate()
    asyncio.run(scenario())


def test_http_accepts_large_valid_embedded_data_uri():
    def chunk(kind, content):
        return struct.pack(">I", len(content)) + kind + content + struct.pack(">I", zlib.crc32(kind + content))
    # A valid 1x1 PNG with a large ancillary text chunk reproduces legitimate
    # base64-heavy templates without retaining a multi-megapixel decoded image.
    png = (b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"tEXt", b"Comment\x00" + b"x" * (5 * 1024 * 1024))
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
        + chunk(b"IEND", b""))
    html = '<img src="data:image/png;base64,' + base64.b64encode(png).decode() + '">'
    assert len(html) > 6 * 1024 * 1024
    async def scenario():
        render = Text2ImgRender(Settings(_env_file=None))
        try:
            with (
                patch("t2i_service.api.app.render", render),
                patch("t2i_service.api.app._persist_image", AsyncMock(return_value=True)),
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    response = await client.post("/text2img/generate", json={"html": html,
                        "options": {"viewport_width": 320, "viewport_height": 240}})
            assert response.status_code == 200, response.text[:200] if response.status_code != 200 else ""
            assert png_size(response.content) == (320, 240)
        finally:
            await render.terminate()
    asyncio.run(scenario())


def _decode_png_pixels(image: bytes) -> tuple[tuple[int, int], int, bytes]:
    assert image.startswith(b"\x89PNG\r\n\x1a\n")
    pos = 8
    width = height = color_type = 0
    idat = bytearray()
    while pos < len(image):
        length = struct.unpack(">I", image[pos : pos + 4])[0]
        kind = image[pos + 4 : pos + 8]
        chunk_data = image[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", chunk_data[:10])
            assert bit_depth == 8
        elif kind == b"IDAT":
            idat.extend(chunk_data)
        elif kind == b"IEND":
            break
    raw = zlib.decompress(bytes(idat))
    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    # Reconstruct unfiltered scanlines to compare true pixel values across different zlib/filter choices.
    prev = bytearray(stride)
    pixels = bytearray()
    offset = 0
    for _ in range(height):
        ftype = raw[offset]
        offset += 1
        row = bytearray(raw[offset : offset + stride])
        offset += stride
        for i in range(stride):
            a = row[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if ftype == 1:
                row[i] = (row[i] + a) & 0xFF
            elif ftype == 2:
                row[i] = (row[i] + b) & 0xFF
            elif ftype == 3:
                row[i] = (row[i] + ((a + b) >> 1)) & 0xFF
            elif ftype == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        pixels.extend(row)
        prev = row
    return (width, height), color_type, bytes(pixels)


def _decode_png_rgba_first_pixel_and_hash(image: bytes) -> tuple[tuple[int, int], int, bytes, bytes]:
    import hashlib
    (width, height), color_type, pixels = _decode_png_pixels(image)
    bpp = 4 if color_type == 6 else 3
    return (width, height), color_type, hashlib.sha256(pixels).digest(), bytes(pixels[:bpp])


def test_bundled_astrbot_markdown_math_and_outfit_offline():
    html = r"""<!doctype html>
    <link rel="stylesheet" crossorigin="anonymous"
      href="https://fonts.googleapis.com/css2?family=Outfit:wght@400..700&amp;display=swap">
    <link rel="stylesheet" crossorigin="anonymous"
      href="https://cdn.jsdelivr.net/npm/katex@0.16.10/dist/katex.min.css"
      integrity="sha384-wcIxkf4k558AjM3Yz3BBFQUbk/zgIYC2R0QpeeYb+TwlBVMrlgLqwRjRtGZiK7ww">
    <script crossorigin="anonymous" src="https://cdn.jsdelivr.net/npm/marked@16.4.2/lib/marked.umd.js"
      integrity="sha384-SIgPzdreGEWG7eadwygSU+kb05fTwy7pw+JvOJ2VwHUqxs9fwzuRzHol8lzPDkRl"></script>
    <script crossorigin="anonymous" src="https://cdn.jsdelivr.net/npm/katex@0.16.10/dist/katex.min.js"
      integrity="sha384-hIoBPJpTUs74ddyc4bFZSM1TVlQDA60VBbJS0oA934VSz82sBx1X7kSx2ATBDIyd"></script>
    <script crossorigin="anonymous" src="https://cdn.jsdelivr.net/npm/katex@0.16.10/dist/contrib/auto-render.min.js"
      integrity="sha384-43gviWU0YVjaDtb/GhzOouOXtZMP/7XUzwPTstBeZFe/+rCMvRwr4yROQP43s0Xk"></script>
    <style>
      h1 { font: 700 40px Outfit }
      .loaded h1 { color: #d02233 }
      .katex-html { color: #2244ee; font-size: 40px }
    </style>
    <article></article><div id="math">\(E = mc^2\)</div>
    <img hidden src="https://external.invalid/avatar.png">
    <script>
      document.querySelector('article').innerHTML = marked.parse('# AstrBot');
      renderMathInElement(document.getElementById('math'));
      document.fonts.load('700 40px Outfit').then(faces => {
        if (faces.length) document.body.classList.add('loaded');
      });
    </script>"""

    async def scenario():
        render = Text2ImgRender(Settings(_env_file=None, RENDER_ASSET_CACHE_ENABLED=False))
        resolve = render.asset_resolver.resolve
        served = set()

        async def offline(url, *args, **kwargs):
            result = await resolve(url, *args, **kwargs)
            if result.tier != "bundled":
                return AssetResolution("abort")
            served.add(url)
            return result

        try:
            with (
                patch.object(render.asset_resolver, "may_handle", return_value=True),
                patch.object(render.asset_resolver, "resolve", offline),
            ):
                image = await render.html2pic_bytes(
                    html, ScreenshotOptions(viewport_width=360, viewport_height=220)
                )
            assert any("/outfit/" in url and url.endswith(".woff2") for url in served)
            assert any("/fonts/KaTeX_" in url for url in served)
            size, color_type, pixels = _decode_png_pixels(image)
            assert size == (360, 220)
            stride = 4 if color_type == 6 else 3
            # Each color requires the corresponding generated DOM and loaded styles.
            for color in (b"\xd0\x22\x33", b"\x22\x44\xee"):
                assert sum(pixels[i:i+3] == color for i in range(0, len(pixels), stride)) > 50
        finally:
            await render.terminate()

    asyncio.run(scenario())


def test_fast_png_matches_standard_dimensions_and_dpr_and_transparency():
    async def scenario():
        render = Text2ImgRender(Settings(_env_file=None, RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=2))
        try:
            html = "<style>body{margin:0;background:transparent}h1{margin:0;color:#222}</style><h1>Fast PNG 你好</h1>"
            for level, scale, expected in [
                ("normal", "device", (320, 240)),
                ("high", "device", (416, 312)),
                ("ultra", "device", (576, 432)),
                ("ultra", "css", (320, 240)),
            ]:
                base_kwargs = dict(
                    viewport_width=320,
                    viewport_height=240,
                    device_scale_factor_level=level,
                    scale=scale,
                    omit_background=True,
                )
                std_img = await render.html2pic_bytes(html, ScreenshotOptions(encoding="default", **base_kwargs))
                fast_img = await render.html2pic_bytes(html, ScreenshotOptions(encoding="fast", **base_kwargs))
                std_size, std_ct, std_hash, std_px = _decode_png_rgba_first_pixel_and_hash(std_img)
                fast_size, fast_ct, fast_hash, fast_px = _decode_png_rgba_first_pixel_and_hash(fast_img)
                assert std_size == fast_size == expected
                assert std_ct == fast_ct == 6  # RGBA
                assert fast_px[3] == 0  # verified truly transparent background pixel
                assert fast_hash == std_hash  # bit-for-bit identical decoded RGBA pixels!
            # Verify 2-browser pool renders concurrently with zero leaked contexts.
            imgs = await asyncio.gather(
                render.html2pic_bytes(html, ScreenshotOptions(viewport_width=320, viewport_height=240, encoding="fast")),
                render.html2pic_bytes(html, ScreenshotOptions(viewport_width=320, viewport_height=240, encoding="default")),
            )
            assert [png_size(i) for i in imgs] == [(320, 240), (320, 240)]
            assert all(
                s.browser is None or len(s.browser.contexts) == 0 for s in render._pool
            )
        finally:
            await render.terminate()
    asyncio.run(scenario())
