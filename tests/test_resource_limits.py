import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from prometheus_client import CollectorRegistry, Counter, Gauge

from t2i_service.api.app import cache, text2img_image
from t2i_service.api.middleware import RequestBudgetMiddleware
from t2i_service.config import Settings
from t2i_service.render import (
    RenderBusyError,
    RenderLimitError,
    RenderTimeoutError,
    ScreenshotOptions,
    Text2ImgRender,
    engine,
)


def config(**kwargs):
    return Settings(_env_file=None, **kwargs)


@pytest.mark.parametrize("html,options", [
    ("hello" * 30, ScreenshotOptions()),
    ("<meta name='viewport' content='width=9000'>", ScreenshotOptions()),
    ("hi", ScreenshotOptions(viewport_width=2049)),
    ("hi", ScreenshotOptions(clip={"x": 0, "y": 0, "width": 4000, "height": 5000})),
    ("hi", ScreenshotOptions(clip={"x": -1, "y": 0, "width": 100, "height": 100})),
])
def test_rejects_unsafe_input_before_browser_launch(html, options):
    render = Text2ImgRender(config(RENDER_MAX_HTML_BYTES=100))
    with pytest.raises(RenderLimitError):
        asyncio.run(render.html2pic_bytes(html, options))
    assert render.browser is None


def test_template_output_is_bounded():
    render = Text2ImgRender(config(RENDER_MAX_HTML_BYTES=100))
    with pytest.raises(RenderLimitError):
        render.render_template("{% for i in range(1000) %}long output{% endfor %}", {})


def test_device_scale_counts_against_pixel_budget():
    render = Text2ImgRender(config(RENDER_MAX_PIXELS=1000000))
    render._validate_dimensions(800, 1000, 1)
    with pytest.raises(RenderLimitError):
        render._validate_dimensions(800, 1000, 1.8)


@pytest.mark.parametrize("width,height,budget", [
    (800, 20000, "screenshot_dimension"),
    (2000, 10000, "screenshot_pixels"),
])
def test_dimension_errors_identify_budget_and_safe_numeric_details(width, height, budget):
    render = Text2ImgRender(config())
    with pytest.raises(RenderLimitError) as exc:
        render._validate_dimensions(width, height, 1)
    assert exc.value.details["budget"] == budget
    assert exc.value.details["physical_width"] == width
    assert exc.value.details["physical_height"] == height


def test_client_cannot_disable_timeout():
    render = Text2ImgRender(config())
    assert render._screenshot_kwargs(ScreenshotOptions(timeout=0))["timeout"] == 10000
    assert render._screenshot_kwargs(ScreenshotOptions(timeout=999999))["timeout"] == 10000
    assert render._screenshot_kwargs(ScreenshotOptions(timeout=100))["timeout"] == 100


def test_queue_is_bounded_and_recovers_after_cancellation():
    async def scenario():
        render = Text2ImgRender(config(RENDER_CONCURRENCY=1, RENDER_QUEUE_SIZE=1))
        entered, release = asyncio.Event(), asyncio.Event()
        async def capture(*args):
            entered.set()
            await release.wait()
            return b"png"
        render._capture = capture
        first = asyncio.create_task(render.html2pic_bytes("hi", ScreenshotOptions()))
        await entered.wait()
        second = asyncio.create_task(render.html2pic_bytes("hi", ScreenshotOptions()))
        await asyncio.sleep(0)
        with pytest.raises(RenderBusyError):
            await render.html2pic_bytes("hi", ScreenshotOptions())
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        release.set()
        assert await first == b"png"
        assert render._pending == 0
        assert await render.html2pic_bytes("hi", ScreenshotOptions()) == b"png"
    asyncio.run(scenario())


def test_queue_wait_has_deadline():
    async def scenario():
        render = Text2ImgRender(config(RENDER_CONCURRENCY=1, RENDER_QUEUE_TIMEOUT=0.01))
        await render._slots.acquire()
        with pytest.raises(RenderBusyError):
            await render.html2pic_bytes("hi", ScreenshotOptions())
        assert render._pending == 0
        render._slots.release()
    asyncio.run(scenario())


def fake_driver():
    page = MagicMock()
    page.set_content = AsyncMock()
    page.wait_for_load_state = AsyncMock()
    page.wait_for_function = AsyncMock()
    page.evaluate = AsyncMock(side_effect=lambda script, *args:
        {"ready": True, "width": 800, "height": 720} if "scrollWidth" in script else True)
    page.screenshot = AsyncMock(return_value=b"png")
    context = MagicMock()
    context.route = AsyncMock()
    context.new_page = AsyncMock(return_value=page)
    context.close = AsyncMock()
    browser = MagicMock()
    browser.new_context = AsyncMock(return_value=context)
    browser.is_connected.return_value = True
    browser.close = AsyncMock()
    driver = MagicMock()
    driver.chromium.launch = AsyncMock(return_value=browser)
    driver.stop = AsyncMock()
    starter = MagicMock()
    starter.start = AsyncMock(return_value=driver)
    return starter, driver, browser, context, page


def test_concurrent_first_renders_launch_one_browser_and_close_all_contexts():
    async def scenario():
        starter, driver, browser, context, page = fake_driver()
        render = Text2ImgRender(config())
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            result = await asyncio.gather(*(render.html2pic_bytes("hi", ScreenshotOptions()) for _ in range(4)))
        assert result == [b"png"] * 4
        driver.chromium.launch.assert_awaited_once()
        assert browser.new_context.await_count == 4
        assert context.close.await_count == 4
        assert render._active == 0
    asyncio.run(scenario())


@pytest.mark.parametrize("failure_stage", ["new_page", "set_content", "screenshot"])
def test_context_cleanup_covers_setup_and_capture_errors(failure_stage):
    async def scenario():
        starter, driver, browser, context, page = fake_driver()
        target = context if failure_stage == "new_page" else page
        getattr(target, failure_stage).side_effect = RuntimeError("injected failure")
        render = Text2ImgRender(config())
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            with pytest.raises(RuntimeError):
                await render.html2pic_bytes("hi", ScreenshotOptions())
        context.close.assert_awaited_once()
        assert render._active == 0 and render._pending == 0
    asyncio.run(scenario())


def test_total_deadline_cleans_context():
    async def scenario():
        starter, driver, browser, context, page = fake_driver()
        async def stuck(**kwargs):
            await asyncio.sleep(100)
        page.screenshot.side_effect = stuck
        render = Text2ImgRender(config(RENDER_TIMEOUT=0.02))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            with pytest.raises(RenderTimeoutError):
                await render.html2pic_bytes("hi", ScreenshotOptions())
        context.close.assert_awaited_once()
        assert render._active == 0 and render._pending == 0
    asyncio.run(scenario())


def test_browser_rotation_preserves_readiness_and_restarts():
    async def scenario():
        starter, driver, browser, context, page = fake_driver()
        render = Text2ImgRender(config(BROWSER_MAX_RENDERS=1))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            await render.html2pic_bytes("hi", ScreenshotOptions())
            assert render.browser is None
            assert render.healthy
            await render.html2pic_bytes("hi", ScreenshotOptions())
        assert driver.chromium.launch.await_count == 2
        assert browser.close.await_count == 2
    asyncio.run(scenario())


def test_http_admission_precedes_body_parsing_and_bounds_memory():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def downstream(scope, receive, send):
            entered.set()
            await release.wait()
            from starlette.responses import Response
            await Response("ok")(scope, receive, send)
        app = RequestBudgetMiddleware(downstream, config(RENDER_CONCURRENCY=1, RENDER_QUEUE_SIZE=0, RENDER_MAX_REQUEST_BYTES=10))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/text2img/generate", content=b"x" * 11)
            assert response.status_code == 413
            first = asyncio.create_task(client.post("/text2img/generate", content=b"hi"))
            await entered.wait()
            response = await client.post("/text2img/generate", content=b"hi")
            assert response.status_code == 429
            assert response.headers["retry-after"] == "2"
            release.set()
            assert (await first).status_code == 200
            assert app.active == 0
    asyncio.run(scenario())


def test_deadline_during_cleanup_does_not_leak_active_slot():
    async def scenario():
        starter, driver, browser, context, page = fake_driver()
        closed = asyncio.Event()
        async def slow_close():
            await asyncio.sleep(0.04)
            closed.set()
        context.close.side_effect = slow_close
        render = Text2ImgRender(config(RENDER_TIMEOUT=0.02))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            with pytest.raises(RenderTimeoutError):
                await render.html2pic_bytes("hi", ScreenshotOptions())
        assert closed.is_set()
        assert render._active == 0 and render._pending == 0
    asyncio.run(scenario())


def test_failed_browser_close_stops_driver_before_recovery():
    async def scenario():
        starter, driver, browser, context, page = fake_driver()
        browser.close.side_effect = RuntimeError("browser stuck")
        render = Text2ImgRender(config(BROWSER_MAX_RENDERS=1))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            await render.html2pic_bytes("hi", ScreenshotOptions())
            assert render.playwright is None and render.browser is None
            driver.stop.assert_awaited_once()
            await render.html2pic_bytes("hi", ScreenshotOptions())
            assert starter.start.await_count == 2
    asyncio.run(scenario())


def test_download_budget_is_independent_from_render_and_health_requests():
    from starlette.responses import Response
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def downstream(scope, receive, send):
            if scope["path"].startswith("/text2img/data/"):
                entered.set()
                await release.wait()
            await Response("ok")(scope, receive, send)
        app = RequestBudgetMiddleware(downstream, config(IMAGE_DOWNLOAD_CONCURRENCY=1))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            first = asyncio.create_task(client.get("/text2img/data/one.png"))
            await entered.wait()
            response = await client.get("/text2img/data/two.png")
            assert response.status_code == 429
            assert response.headers["retry-after"] == "2"
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.post("/text2img/generate", content=b"hi")).status_code == 200
            release.set()
            assert (await first).status_code == 200
            assert (await client.get("/text2img/data/two.png")).status_code == 200
            assert app.downloads == 0
    asyncio.run(scenario())


def test_cancelled_download_keeps_admission_until_reader_closes(storage_metrics):
    release = threading.Event()
    async def scenario():
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()
        def download(key):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "test did not release download thread"
            return b"image"
        async def downstream(scope, receive, send):
            response = await text2img_image("one.png")
            await response(scope, receive, send)
        app = RequestBudgetMiddleware(downstream, config(IMAGE_DOWNLOAD_CONCURRENCY=1))
        with (
            patch.object(cache, "get", AsyncMock(return_value=None)),
            patch("t2i_service.api.app._download_image", side_effect=download),
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                first = asyncio.create_task(client.get("/text2img/data/one.png"))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    first.cancel()
                    await asyncio.sleep(0)
                    first.cancel()
                    await asyncio.sleep(0)
                    assert not first.done()
                    assert (await client.get("/text2img/data/two.png")).status_code == 429
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await first
                    assert app.downloads == 0
                finally:
                    release.set()
                    await asyncio.gather(first, return_exceptions=True)
    asyncio.run(scenario())
    assert storage_metrics.get_sample_value(
        "storage_total", {"operation": "get", "result": "cancelled"}
    ) == 1


def test_queue_cancellation_wins_when_slot_becomes_available():
    async def scenario():
        render = Text2ImgRender(config(RENDER_CONCURRENCY=1))
        render._capture = AsyncMock(return_value=b"png")
        await render._slots.acquire()
        task = asyncio.create_task(render.html2pic_bytes("hi", ScreenshotOptions()))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # Wake the semaphore waiter and cancel the request in the same loop turn.
        render._slots.release()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        render._capture.assert_not_awaited()
        assert render._pending == 0
        assert not render._slots.locked()

    asyncio.run(scenario())


def test_repeated_cancellation_during_close_retains_page_and_allows_rotation(monkeypatch):
    registry = CollectorRegistry()
    pages = Gauge("pages", "Open pages", registry=registry)
    renders = Counter("renders", "Renders", ("result", "format", "scale"), registry=registry)
    monkeypatch.setattr(engine, "RENDER_ACTIVE_PAGES", pages)
    monkeypatch.setattr(engine, "RENDER_REQUESTS", renders)

    async def scenario():
        starter, _, browser, context, _ = fake_driver()
        closing, release = asyncio.Event(), asyncio.Event()

        async def close():
            closing.set()
            await release.wait()

        context.close.side_effect = close
        render = Text2ImgRender(config(RENDER_CONCURRENCY=1, BROWSER_MAX_RENDERS=1))
        with patch.object(engine, "async_playwright", return_value=starter):
            task = asyncio.create_task(render.html2pic_bytes("hi", ScreenshotOptions()))
            try:
                await asyncio.wait_for(closing.wait(), 2)
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0)
                assert registry.get_sample_value("pages") == 1
                assert render._slots.locked() and render._active == 1
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert registry.get_sample_value("pages") == 0
            assert registry.get_sample_value(
                "renders_total", {"result": "cancelled", "format": "png", "scale": "normal"}
            ) == 1
            assert render._active == render._pending == 0
            assert not render._slots.locked()
            browser.close.assert_awaited_once()
            assert await render.html2pic_bytes("again", ScreenshotOptions()) == b"png"

    asyncio.run(scenario())


def test_browser_disconnect_only_updates_current_browser(monkeypatch):
    registry = CollectorRegistry()
    monkeypatch.setattr(engine, "BROWSER_CONNECTED", Gauge("connected", "Browser", registry=registry))

    async def scenario():
        starter, driver, original, _, _ = fake_driver()
        replacement = MagicMock()
        driver.chromium.launch.side_effect = [original, replacement]
        render = Text2ImgRender(config())
        with patch.object(engine, "async_playwright", return_value=starter):
            await render.start()
            event, disconnect = original.on.call_args.args
            assert event == "disconnected"
            assert registry.get_sample_value("connected") == 1
            original.is_connected.return_value = False
            disconnect(original)
            assert registry.get_sample_value("connected") == 0
            await render.start()
            disconnect(original)
            assert registry.get_sample_value("connected") == 1

    asyncio.run(scenario())


def test_metric_failures_cannot_leak_context_or_slot(monkeypatch):
    async def scenario():
        starter, _, browser, context, _ = fake_driver()
        render = Text2ImgRender(config(RENDER_CONCURRENCY=1, BROWSER_MAX_RENDERS=1))
        for name in ("RENDER_ACTIVE_PAGES", "RENDER_IN_PROGRESS", "RENDER_QUEUE_WAITING"):
            gauge = MagicMock()
            gauge.dec.side_effect = RuntimeError("metric unavailable")
            monkeypatch.setattr(engine, name, gauge)
        with patch.object(engine, "async_playwright", return_value=starter):
            assert await render.html2pic_bytes("hi", ScreenshotOptions()) == b"png"
        context.close.assert_awaited_once()
        browser.close.assert_awaited_once()
        assert render._active == render._pending == 0
        assert not render._slots.locked()

    asyncio.run(scenario())


def test_template_cache_reuses_compiled_template_and_bounds_retained_memory(monkeypatch):
    render = Text2ImgRender(config(RENDER_MAX_HTML_BYTES=4096))
    tmpl = "<div>{{ x }}</div>" + ("a" * 20)
    compiled = engine._JINJA_ENV.from_string(tmpl)
    unit_cost = engine._template_retained_bytes(tmpl, compiled)
    assert unit_cost > len(tmpl.encode("utf-8"))  # accounts for Python key + compiled code

    monkeypatch.setattr(engine, "_TEMPLATE_CACHE", engine.OrderedDict())
    monkeypatch.setattr(engine, "_TEMPLATE_CACHE_BYTES", 0)
    monkeypatch.setattr(engine, "_TEMPLATE_CACHE_MAX_BYTES", int(unit_cost * 1.5))
    monkeypatch.setattr(engine, "_TEMPLATE_CACHE_MAX_ITEM_BYTES", int(unit_cost * 1.2))

    with patch.object(engine._JINJA_ENV, "from_string", wraps=engine._JINJA_ENV.from_string) as compile_fn:
        assert render.render_template(tmpl, {"x": 1}).startswith("<div>1</div>")
        assert render.render_template(tmpl, {"x": 2}).startswith("<div>2</div>")
        assert compile_fn.call_count == 1

        # Templates rejected for excessive rendered output must not remain cached.
        rejected = "{% for i in range(600) %}overflow{% endfor %}"
        with pytest.raises(RenderLimitError):
            render.render_template(rejected, {})
        assert rejected not in engine._TEMPLATE_CACHE

        # A second template pushes retained bytes over budget and evicts the first.
        tmpl2 = "<p>{{ x }}</p>" + ("b" * 20)
        assert render.render_template(tmpl2, {"x": 3}).startswith("<p>3</p>")
        assert engine._TEMPLATE_CACHE_BYTES <= int(unit_cost * 1.5)
        assert tmpl not in engine._TEMPLATE_CACHE

        # Templates whose retained size exceeds per-item cap bypass the cache.
        oversized = "<span>{{ x }}</span>" + ("🌏" * 400)
        assert render.render_template(oversized, {"x": 4}).startswith("<span>4</span>")
        assert oversized not in engine._TEMPLATE_CACHE


def test_large_template_offload_retains_admission_until_worker_finishes(monkeypatch):
    import importlib
    import threading

    api_app = importlib.import_module("t2i_service.api.app")
    from t2i_service.api.middleware import RequestBudgetMiddleware

    monkeypatch.setattr(api_app, "_TEMPLATE_OFFLOAD_CHARS", 16)
    entered, release = threading.Event(), threading.Event()
    finished = threading.Event()

    def slow_template(tmpl, data):
        entered.set()
        release.wait(2)
        finished.set()
        return "<p>ok</p>"

    async def scenario():
        middleware = RequestBudgetMiddleware(api_app.app, config(RENDER_CONCURRENCY=1, RENDER_QUEUE_SIZE=0))
        with patch.object(api_app.render, "render_template", side_effect=slow_template):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=middleware), base_url="http://test"
            ) as client:
                first = asyncio.create_task(
                    client.post("/text2img/generate", json={"tmpl": "x" * 32, "tmpldata": {}})
                )
                try:
                    await asyncio.to_thread(entered.wait, 2)
                    assert entered.is_set()
                    assert middleware.active == 1
                    first.cancel()
                    await asyncio.sleep(0.05)
                    # Admission must stay held while the background template thread is still running.
                    assert not finished.is_set()
                    assert middleware.active == 1
                    assert (await client.post("/text2img/generate", json={"html": "hi"})).status_code == 429
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await first
                    assert finished.is_set()
                    assert middleware.active == 0
                finally:
                    release.set()
                    await asyncio.gather(first, return_exceptions=True)

    asyncio.run(scenario())


def test_middleware_releases_buffered_body_from_closure_and_frame():
    import inspect
    from t2i_service.api.middleware import RequestBudgetMiddleware

    delivered_chunks = []

    async def inner(scope, receive, send):
        first = await receive()
        delivered_chunks.append(first["body"])
        assert all(cell.cell_contents is not first["body"] for cell in (receive.__closure__ or ()))
        # Neither the closure nor the suspended middleware frame should pin the payload.
        frame = inspect.currentframe().f_back
        while frame is not None:
            if frame.f_code.co_name == "__call__" and isinstance(
                frame.f_locals.get("self"), RequestBudgetMiddleware
            ):
                assert all(val is not first["body"] for val in frame.f_locals.values())
                break
            frame = frame.f_back
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    middleware = RequestBudgetMiddleware(inner, config())
    raw = b'{"html":"hello"}'

    async def run_case(incoming_chunks):
        delivered_chunks.clear()
        it = iter(incoming_chunks)

        async def receive():
            try:
                body, more = next(it)
                return {"type": "http.request", "body": body, "more_body": more}
            except StopIteration:
                return {"type": "http.disconnect"}

        async def send(message):
            pass

        scope = {"type": "http", "method": "POST", "path": "/text2img/generate"}
        await middleware(scope, receive, send)
        return delivered_chunks[0]

    single = asyncio.run(run_case([(raw, False)]))
    assert single is raw  # single-chunk zero-copy fast path
    multi = asyncio.run(run_case([(b'{"html":', True), (b'"hello"}', False)]))
    assert multi == raw
