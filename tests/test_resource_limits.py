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
    defaults = {
        "RENDER_FAST_PNG": False,
        "PERSIST_BINARY_IMAGES": False,
    }
    defaults.update(kwargs)
    return Settings(_env_file=None, **defaults)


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
        render = Text2ImgRender(config(RENDER_BROWSER_COUNT=1))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            result = await asyncio.gather(*(render.html2pic_bytes("hi", ScreenshotOptions()) for _ in range(4)))
        assert result == [b"png"] * 4
        driver.chromium.launch.assert_awaited_once()
        assert browser.new_context.await_count == 4
        assert context.close.await_count == 4
        assert render._active == 0
    asyncio.run(scenario())


def test_browser_pool_spreads_concurrent_renders_and_isolates_slot_failure():
    async def scenario():
        _, _, browser1, ctx1, page1 = fake_driver()
        _, _, browser2, ctx2, page2 = fake_driver()
        _, _, browser1_reborn, ctx1_reborn, _ = fake_driver()
        driver = MagicMock()
        driver.chromium.launch = AsyncMock(side_effect=[browser1, browser2, browser1_reborn])
        driver.stop = AsyncMock()
        starter = MagicMock(start=AsyncMock(return_value=driver))

        started1, started2 = asyncio.Event(), asyncio.Event()
        release2 = asyncio.Event()

        async def fail_shot1(**kwargs):
            started1.set()
            await started2.wait()
            browser1.is_connected.return_value = False
            raise RuntimeError("slot 0 crashed")

        async def slow_shot2(**kwargs):
            started2.set()
            await release2.wait()
            return b"slot2-png"

        page1.screenshot.side_effect = fail_shot1
        page2.screenshot.side_effect = slow_shot2
        ctx1.close.side_effect = RuntimeError("target closed")

        render = Text2ImgRender(config(RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=2))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            t1 = asyncio.create_task(render.html2pic_bytes("one", ScreenshotOptions()))
            t2 = asyncio.create_task(render.html2pic_bytes("two", ScreenshotOptions()))
            try:
                await asyncio.wait_for(started1.wait(), 2)
                await asyncio.wait_for(started2.wait(), 2)
                with pytest.raises(RuntimeError, match="slot 0 crashed"):
                    await t1
            finally:
                release2.set()
            # Sibling slot 1 keeps running unaffected and completes cleanly.
            assert await t2 == b"slot2-png"
            assert render._active == 0
            # Driver was NOT stopped while slot 1 was active.
            driver.stop.assert_not_awaited()
            # Subsequent single render uses healthy connected slot 1 with zero relaunch delay.
            assert await render.html2pic_bytes("healthy-slot", ScreenshotOptions()) == b"slot2-png"
            # Closing slot 1 forces slot 0 to relaunch cleanly on the shared driver.
            browser2.is_connected.return_value = False
            assert await render.html2pic_bytes("recovered", ScreenshotOptions()) == b"png"

    asyncio.run(scenario())


def test_browser_pool_staggers_rotation_without_blocking_sibling():
    async def scenario():
        _, _, b1, ctx1, _ = fake_driver()
        _, _, b2, ctx2, _ = fake_driver()
        driver = MagicMock()
        driver.chromium.launch = AsyncMock(side_effect=[b1, b2])
        driver.stop = AsyncMock()
        starter = MagicMock(start=AsyncMock(return_value=driver))

        closing_browser1, release_browser1 = asyncio.Event(), asyncio.Event()

        async def slow_browser_close1():
            closing_browser1.set()
            await release_browser1.wait()

        b1.close.side_effect = slow_browser_close1
        # Slot 0 rotates after 1 render; slot 1 rotates after 2 renders.
        render = Text2ImgRender(config(RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=2, BROWSER_MAX_RENDERS=2))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            first = asyncio.create_task(render.html2pic_bytes("one", ScreenshotOptions()))
            try:
                await asyncio.wait_for(closing_browser1.wait(), 2)
                # While slot 0 is actively closing its rotated browser, slot 1 serves traffic cleanly.
                assert await render.html2pic_bytes("two", ScreenshotOptions()) == b"png"
            finally:
                release_browser1.set()
            assert await first == b"png"
            b1.close.assert_awaited_once()
            b2.close.assert_not_awaited()

    asyncio.run(scenario())


def test_monitor_recovery_after_failed_close_never_wedges_renderer():
    """H1 regression: failed close during idle monitor start() must drain & recover cleanly."""
    async def scenario():
        _, _, b1, _, _ = fake_driver()
        _, _, b2, _, _ = fake_driver()
        driver1 = MagicMock(chromium=MagicMock(launch=AsyncMock(return_value=b1)), stop=AsyncMock())
        driver2 = MagicMock(chromium=MagicMock(launch=AsyncMock(return_value=b2)), stop=AsyncMock())
        starter = MagicMock(start=AsyncMock(side_effect=[driver1, driver2]))

        render = Text2ImgRender(config(RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=2))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            await render.start()
            assert render.healthy
            # Disconnect primary browser and make its close() fail.
            b1.is_connected.return_value = False
            b1.close.side_effect = RuntimeError("stuck close")
            # Monitor calls start(): must drain doomed driver1 and bring up healthy driver2 + b2.
            await render.start()
            driver1.stop.assert_awaited_once()
            assert render.healthy
            assert not render._is_driver_recycling
            assert await render.html2pic_bytes("after-recovery", ScreenshotOptions()) == b"png"

    asyncio.run(scenario())


def test_cancelled_slot_waiter_does_not_retire_healthy_browser():
    """M1 regression: cancelling while waiting for slot.lock must not mark context_error."""
    async def scenario():
        starter, _, browser, context, _ = fake_driver()
        in_new_context, release = asyncio.Event(), asyncio.Event()

        async def slow_new_context(**kwargs):
            in_new_context.set()
            await release.wait()
            return context

        browser.new_context.side_effect = slow_new_context
        render = Text2ImgRender(config(RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=1, BROWSER_MAX_RENDERS=10))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            await render.start()
            t1 = asyncio.create_task(render.html2pic_bytes("one", ScreenshotOptions()))
            try:
                await asyncio.wait_for(in_new_context.wait(), 2)
                t2 = asyncio.create_task(render.html2pic_bytes("two", ScreenshotOptions()))
                await asyncio.sleep(0)
                t2.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await t2
            finally:
                release.set()
            assert await t1 == b"png"
            # Healthy browser was NOT retired and only 1 real render was counted.
            browser.close.assert_not_awaited()
            assert render._pool[0].renders == 1
            assert not render._pool[0].recycle_pending
            assert render._active == 0

    asyncio.run(scenario())


def test_old_browser_delayed_cleanup_cannot_retire_replacement():
    """M3 regression: delayed failure on browser gen 1 must not poison replacement gen 2."""
    async def scenario():
        _, _, b1, ctx1, _ = fake_driver()
        _, _, b2, ctx2, _ = fake_driver()
        driver = MagicMock(chromium=MagicMock(launch=AsyncMock(side_effect=[b1, b2])), stop=AsyncMock())
        starter = MagicMock(start=AsyncMock(return_value=driver))

        closing1, release1 = asyncio.Event(), asyncio.Event()

        async def delayed_fail_close1():
            closing1.set()
            await release1.wait()
            raise RuntimeError("old context dead")

        ctx1.close.side_effect = delayed_fail_close1
        render = Text2ImgRender(config(RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=1, BROWSER_MAX_RENDERS=10))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            t1 = asyncio.create_task(render.html2pic_bytes("one", ScreenshotOptions()))
            try:
                await asyncio.wait_for(closing1.wait(), 2)
                b1.is_connected.return_value = False
                # Second render replaces disconnected b1 with b2 while t1's old ctx1 is still closing.
                assert await render.html2pic_bytes("two", ScreenshotOptions()) == b"png"
                assert render._pool[0].browser is b2
            finally:
                release1.set()
            assert await t1 == b"png"
            # Replacement b2 remains healthy and was not recycled by b1's delayed failure.
            assert render._pool[0].browser is b2
            assert not render._pool[0].recycle_pending
            b2.close.assert_not_awaited()

    asyncio.run(scenario())


def test_old_gen_final_release_completes_draining_replacement():
    """R2-H1 regression: delayed old-gen release reaching active==0 must close draining replacement."""
    async def scenario():
        _, _, b1, ctx1, _ = fake_driver()
        _, _, b2, ctx2, _ = fake_driver()
        driver = MagicMock(chromium=MagicMock(launch=AsyncMock(side_effect=[b1, b2])), stop=AsyncMock())
        starter = MagicMock(start=AsyncMock(return_value=driver))

        closing1, release1 = asyncio.Event(), asyncio.Event()

        async def delayed_close1():
            closing1.set()
            await release1.wait()

        ctx1.close.side_effect = delayed_close1
        render = Text2ImgRender(config(RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=1, BROWSER_MAX_RENDERS=1))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            t1 = asyncio.create_task(render.html2pic_bytes("one", ScreenshotOptions()))
            try:
                await asyncio.wait_for(closing1.wait(), 2)
                b1.is_connected.return_value = False
                # B runs on replacement b2 and marks b2 draining while A still holds active==1.
                assert await render.html2pic_bytes("two", ScreenshotOptions()) == b"png"
                assert render._pool[0].recycle_pending
                b2.close.assert_not_awaited()
            finally:
                release1.set()
            assert await t1 == b"png"
            # When A's old-gen cleanup finishes and active hits 0, b2 MUST be closed cleanly.
            b2.close.assert_awaited_once()
            assert not render._pool[0].recycle_pending
            assert render._active == 0

    asyncio.run(scenario())


def test_failed_new_context_marks_slot_draining_before_releasing_lock():
    """R2-M3 regression: queued waiter must not enter browser after new_context() fails."""
    async def scenario():
        starter, _, browser, context, _ = fake_driver()
        in_new_ctx, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def fail_first(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                in_new_ctx.set()
                await release.wait()
                raise RuntimeError("context alloc failed")
            return context

        browser.new_context.side_effect = fail_first
        render = Text2ImgRender(config(RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=1, BROWSER_MAX_RENDERS=10))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            await render.start()
            t1 = asyncio.create_task(render.html2pic_bytes("one", ScreenshotOptions()))
            try:
                await asyncio.wait_for(in_new_ctx.wait(), 2)
                t2 = asyncio.create_task(render.html2pic_bytes("two", ScreenshotOptions()))
                await asyncio.sleep(0)
            finally:
                release.set()
            with pytest.raises(RuntimeError, match="context alloc failed"):
                await t1
            with pytest.raises(RenderBusyError):
                await t2
            assert calls == 1
            browser.close.assert_awaited_once()
            assert render._active == 0

    asyncio.run(scenario())


def test_failed_start_retry_drains_doomed_driver():
    """R2-M2 regression: failing launch on retry inside start() still drains doomed driver."""
    async def scenario():
        _, _, b1, _, _ = fake_driver()
        driver1 = MagicMock(chromium=MagicMock(launch=AsyncMock(return_value=b1)), stop=AsyncMock())
        driver2 = MagicMock(
            chromium=MagicMock(launch=AsyncMock(side_effect=RuntimeError("launch boom"))),
            stop=AsyncMock(),
        )
        starter = MagicMock(start=AsyncMock(side_effect=[driver1, driver2]))

        render = Text2ImgRender(config(RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=2))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            await render.start()
            b1.is_connected.return_value = False
            b1.close.side_effect = RuntimeError("stuck")
            with pytest.raises(RuntimeError, match="launch boom"):
                await render.start()
            driver1.stop.assert_awaited_once()
            driver2.stop.assert_awaited_once()
            assert render.playwright is None
            assert not render._is_driver_recycling

    asyncio.run(scenario())


def test_idle_aged_pool_rotates_cleanly_instead_of_returning_429():
    """R2-M4 regression: idle browsers aged past 2x BROWSER_MAX_AGE must rotate, not 429."""
    async def scenario():
        starter, driver, browser, _, _ = fake_driver()
        render = Text2ImgRender(config(RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=2, BROWSER_MAX_AGE=10))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            await render.start()
            await asyncio.gather(
                render.html2pic_bytes("one", ScreenshotOptions()),
                render.html2pic_bytes("two", ScreenshotOptions()),
            )
            # Age both idle slots well past 2 * BROWSER_MAX_AGE.
            for slot in render._pool:
                slot.started -= 100
            assert await render.html2pic_bytes("after-idle-age", ScreenshotOptions()) == b"png"
            assert browser.close.await_count >= 1
            assert render.healthy

    asyncio.run(scenario())


def test_pool_metrics_exclude_draining_and_driver_recovery(monkeypatch):
    """M10 regression: ready gauge excludes draining slots and global driver recovery."""
    registry = CollectorRegistry()
    g_size = Gauge("pool_size", "size", registry=registry)
    g_ready = Gauge("pool_ready", "ready", registry=registry)
    g_draining = Gauge("pool_draining", "draining", registry=registry)
    g_conn = Gauge("pool_conn", "conn", registry=registry)
    monkeypatch.setattr(engine, "BROWSER_POOL_SIZE", g_size)
    monkeypatch.setattr(engine, "BROWSER_POOL_READY", g_ready)
    monkeypatch.setattr(engine, "BROWSER_POOL_DRAINING", g_draining)
    monkeypatch.setattr(engine, "BROWSER_CONNECTED", g_conn)

    async def scenario():
        starter, _, _, _, _ = fake_driver()
        render = Text2ImgRender(config(RENDER_CONCURRENCY=2, RENDER_BROWSER_COUNT=2))
        assert registry.get_sample_value("pool_size") == 2
        assert registry.get_sample_value("pool_ready") == 0
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            await render.start()
            assert registry.get_sample_value("pool_ready") == 1
            assert registry.get_sample_value("pool_conn") == 1
            render._pool[0].recycle_pending = True
            render._update_pool_metrics()
            assert registry.get_sample_value("pool_ready") == 0
            assert registry.get_sample_value("pool_draining") == 1
            assert registry.get_sample_value("pool_conn") == 1
            render._pool[0].recycle_pending = False
            render._mark_driver_recycle(render._driver_gen)
            assert registry.get_sample_value("pool_ready") == 0
            assert not render.healthy

    asyncio.run(scenario())


def test_fast_png_shares_screenshot_deadline_and_falls_back_when_oversized():
    import base64

    async def scenario():
        starter, _, _, context, page = fake_driver()
        cdp = MagicMock()
        cdp.send = AsyncMock(
            side_effect=lambda method, params=None: (
                {"data": base64.b64encode(b"x" * 20).decode()}
                if method == "Page.captureScreenshot"
                else {}
            )
        )
        cdp.detach = AsyncMock()
        context.new_cdp_session = AsyncMock(return_value=cdp)
        page.screenshot = AsyncMock(return_value=b"small")

        render = Text2ImgRender(config(RENDER_MAX_IMAGE_BYTES=10))
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            img = await render.html2pic_bytes(
                "hi", ScreenshotOptions(type="png", encoding="fast", timeout=500)
            )
        assert img == b"small"
        page.screenshot.assert_awaited_once()
        assert "encoding" not in page.screenshot.call_args.kwargs
        assert 0 < page.screenshot.call_args.kwargs["timeout"] <= 500
        cdp.detach.assert_awaited_once()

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
