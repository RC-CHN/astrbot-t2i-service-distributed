import asyncio
import base64
import math
import re
import sys
import threading
import time
import types
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal

from jinja2.sandbox import SandboxedEnvironment
from loguru import logger
from playwright.async_api import Browser, Error as PlaywrightError, Playwright, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeout
from pydantic import BaseModel, Field
from typing_extensions import TypedDict

from ..config import settings
from ..core.concurrency import complete_before_cancel
from ..core.util import generate_data_path, utf8_byte_length
from ..observability.metrics import (
    BROWSER_CONNECTED,
    BROWSER_POOL_DRAINING,
    BROWSER_POOL_READY,
    BROWSER_POOL_SIZE,
    BROWSER_ROTATIONS,
    BROWSER_STARTS,
    RENDER_ACTIVE_PAGES,
    RENDER_DURATION,
    RENDER_IN_PROGRESS,
    RENDER_OUTPUT_BYTES,
    RENDER_QUEUE_WAITING,
    RENDER_REQUESTS,
    RENDER_VIEWPORT_PIXELS,
    measure_stage,
    record_template_cache,
)
from .assets import PublicAssetResolver


_JINJA_ENV = SandboxedEnvironment()
_TEMPLATE_CACHE_LOCK = threading.Lock()
_TEMPLATE_CACHE: OrderedDict[str, tuple[object, int]] = OrderedDict()
_TEMPLATE_CACHE_BYTES = 0
_TEMPLATE_CACHE_MAX_ENTRIES = 64
_TEMPLATE_CACHE_MAX_BYTES = 8 * 1024 * 1024
_TEMPLATE_CACHE_MAX_ITEM_BYTES = 4 * 1024 * 1024

_VIEWPORT_WIDTH_RE = re.compile(
    r'<meta\s+[^>]*name=["\']viewport["\'][^>]*'
    r'content=["\'][^"\']*width\s*=\s*(\d+)[^"\']*["\'][^>]*>',
    re.IGNORECASE,
)
_VIEWPORT_HEIGHT_RE = re.compile(
    r'<meta\s+[^>]*name=["\']viewport["\'][^>]*'
    r'content=["\'][^"\']*height\s*=\s*(\d+)[^"\']*["\'][^>]*>',
    re.IGNORECASE,
)

_WAIT_AND_MEASURE_SCRIPT = """async (budget) => {
    const waitImages = () => Promise.all(Array.from(document.images, image => image.complete
        ? Promise.resolve() : new Promise(resolve => {
            image.addEventListener('load', resolve, {once: true});
            image.addEventListener('error', resolve, {once: true});
        })));
    const waitAllAssets = async () => {
        if (document.readyState !== 'complete') {
            await new Promise(resolve => window.addEventListener('load', resolve, {once: true}));
        }
        void document.body?.offsetHeight;
        await Promise.all([document.fonts.ready, waitImages()]);
        // Recheck once after initial settlement in case load handlers or fonts triggered new loads.
        void document.body?.offsetHeight;
        await Promise.all([document.fonts.ready, waitImages()]);
        return true;
    };
    const ready = await Promise.race([
        waitAllAssets(),
        new Promise(resolve => setTimeout(() => resolve(false), budget)),
    ]);
    if (!ready) {
        window.stop();
    }
    return {
        ready,
        width: Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0),
        height: Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0),
    };
}"""

_ASSETS_READY_PREDICATE = (
    "() => { void document.body?.offsetHeight; "
    "return document.readyState === 'complete' "
    "&& document.fonts.status === 'loaded' "
    "&& Array.from(document.images).every(i => i.complete); }"
)

_STOP_AND_MEASURE_SCRIPT = """(stop) => {
    if (stop) {
        window.stop();
    }
    return {
        ready: !stop,
        width: Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0),
        height: Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0),
    };
}"""

_PREPARE_FAST_SCREENSHOT_SCRIPT = """async ({ disableAnimations, hideCaret, jsEnabled }) => {
    const settleAnimations = () => {
        let count = 0;
        if (!disableAnimations || typeof document.getAnimations !== 'function') {
            return count;
        }
        for (const anim of document.getAnimations({ subtree: true })) {
            if (anim.playbackRate === 0) {
                continue;
            }
            count += 1;
            const timing = anim.effect?.getTiming?.();
            const computed = anim.effect?.getComputedTiming?.();
            if (
                computed?.endTime === Infinity
                || timing?.iterations === Infinity
                || timing?.duration === Infinity
            ) {
                anim.cancel();
            } else {
                try { anim.finish(); } catch { anim.cancel(); }
            }
        }
        return count;
    };
    const touched = settleAnimations();
    if (hideCaret) {
        const style = document.createElement('style');
        style.textContent = '*, *::before, *::after { caret-color: transparent !important; }';
        (document.head || document.documentElement).appendChild(style);
    }
    if (touched > 0) {
        // Flush animation finish/cancel handlers and settle any newly triggered animations.
        await Promise.resolve();
        if (jsEnabled && typeof requestAnimationFrame === 'function') {
            await new Promise(resolve => requestAnimationFrame(() => resolve()));
        }
        settleAnimations();
        await Promise.resolve();
    }
    return {
        width: Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0),
        height: Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0),
    };
}"""


def _code_size(code: types.CodeType) -> int:
    total = sys.getsizeof(code) + sys.getsizeof(code.co_code)
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            total += _code_size(const)
        elif isinstance(const, (str, bytes)):
            total += sys.getsizeof(const)
    return total


def _template_retained_bytes(template: str, compiled) -> int:
    # Account for both the Python Unicode key (UCS-1/2/4) and compiled bytecode/constants.
    size = sys.getsizeof(template)
    code = getattr(getattr(compiled, "root_render_func", None), "__code__", None)
    if isinstance(code, types.CodeType):
        size += _code_size(code)
    return size


def _get_cached_template(template: str):
    if sys.getsizeof(template) > _TEMPLATE_CACHE_MAX_ITEM_BYTES:
        return None
    with _TEMPLATE_CACHE_LOCK:
        entry = _TEMPLATE_CACHE.get(template)
        if entry is not None:
            _TEMPLATE_CACHE.move_to_end(template)
            return entry[0]
    return None


def _store_cached_template(template: str, compiled, retained: int) -> None:
    global _TEMPLATE_CACHE_BYTES
    with _TEMPLATE_CACHE_LOCK:
        if template in _TEMPLATE_CACHE:
            _TEMPLATE_CACHE.move_to_end(template)
            return
        _TEMPLATE_CACHE[template] = (compiled, retained)
        _TEMPLATE_CACHE_BYTES += retained
        while (
            len(_TEMPLATE_CACHE) > _TEMPLATE_CACHE_MAX_ENTRIES
            or _TEMPLATE_CACHE_BYTES > _TEMPLATE_CACHE_MAX_BYTES
        ):
            _, (_, evicted_size) = _TEMPLATE_CACHE.popitem(last=False)
            _TEMPLATE_CACHE_BYTES -= evicted_size


class RenderError(Exception):
    status_code = 500

    def __init__(self, message, **details):
        super().__init__(message)
        self.details = details


class RenderLimitError(RenderError):
    status_code = 413


class RenderBusyError(RenderError):
    status_code = 429


class RenderTimeoutError(RenderError):
    status_code = 504


class FloatRect(TypedDict):
    x: float
    y: float
    width: float
    height: float


class ScreenshotOptions(BaseModel):
    """Playwright 截图参数

    详见：https://playwright.dev/python/docs/api/class-page#page-screenshot

    Args:
        timeout (float, optional): 截图超时时间.
        type (Literal["jpeg", "png"], optional): 截图图片类型.
        path (Union[str, Path]], optional): 截图保存路径，如不需要则留空.
        quality (int, optional): 截图质量，仅适用于 JPEG 格式图片.
        omit_background (bool, optional): 是否允许隐藏默认的白色背景，这样就可以截透明图了，仅适用于 PNG 格式.
        full_page (bool, optional): 是否截整个页面而不是仅设置的视口大小，默认为 True.
        clip (FloatRect, optional): 截图后裁切的区域，xy为起点.
        animations: (Literal["allow", "disabled"], optional): 是否允许播放 CSS 动画.
        caret: (Literal["hide", "initial"], optional): 当设置为 `hide` 时，截图时将隐藏文本插入符号，默认为 `hide`.
        scale: (Literal["css", "device"], optional): 页面缩放设置.
            当设置为 `css` 时，则将设备分辨率与 CSS 中的像素一一对应，在高分屏上会使得截图变小.
            当设置为 `device` 时，则根据设备的屏幕缩放设置或当前 Playwright 的 Page/Context 中的
            device_scale_factor 参数来缩放.
        viewport_width: (int, optional): 自定义视口宽度，用于控制截图宽度.
            优先级：
            1. 显式指定此参数；
            2. 从 HTML 的 <meta name="viewport" content="width=..."> 自动解析；
            3. 未指定时默认为 800px.
        viewport_height: (int, optional): 自定义视口高度，用于控制截图高度.
            优先级：
            1. 显式指定此参数；
            2. 从 HTML 的 <meta name="viewport" content="height=..."> 自动解析；
            3. 未指定时默认为 720px.
        device_scale_factor_level: (Literal["normal", "high", "ultra"], optional): 设备像素比等级.
            - normal: 1.0
            - high: 1.3
            - ultra: 1.8

    @author: Redlnn(https://github.com/GraiaCommunity/graiax-text2img-playwright)
    """

    timeout: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    type: Literal["jpeg", "png", None] = None
    quality: int | None = Field(default=None, ge=0, le=100)
    omit_background: bool | None = None
    full_page: bool | None = True
    clip: FloatRect | None = None
    animations: Literal["allow", "disabled", None] = None
    caret: Literal["hide", "initial", None] = None
    scale: Literal["css", "device", None] = None
    viewport_width: int | None = Field(default=None, gt=0)
    viewport_height: int | None = Field(default=None, gt=0)
    device_scale_factor_level: Literal["normal", "high", "ultra", None] = None
    encoding: Literal["default", "fast", None] = None


class _BrowserSlot:
    """Lifecycle state for one independent Chromium browser in the worker pool."""

    def __init__(self, index: int, first_max_renders: int, first_max_age: float):
        self.index = index
        self.browser: Browser | None = None
        self.browser_gen = 0
        self.driver_gen = 0
        self.lock = asyncio.Lock()
        self.active = 0
        self.renders = 0
        self.started = 0.0
        self.recycle_pending = False
        self.recycle_reason: str | None = None
        self.first_max_renders = first_max_renders
        self.first_max_age = first_max_age
        self.rotated_once = False


class Text2ImgRender:
    SCALE_FACTOR_MAP = {"normal": 1.0, "high": 1.3, "ultra": 1.8}

    def __init__(self, config=None):
        self.config = config or settings
        self.asset_resolver = PublicAssetResolver(self.config)
        self.playwright: Playwright | None = None
        self._driver_lock = asyncio.Lock()
        self._driver_gen = 0
        self._driver_recycle_gen: int | None = None
        self._driver_start_task: asyncio.Task | None = None
        self._browser_gen_seq = 0
        self._in_flight_launches = 0
        self._slots = asyncio.Semaphore(self.config.RENDER_CONCURRENCY)
        self._pending = 0
        self._stopping = False
        pool_size = max(1, min(self.config.RENDER_BROWSER_COUNT, self.config.RENDER_CONCURRENCY))
        # Stagger initial rotation thresholds across pool slots so browsers avoid draining together.
        self._pool = [
            _BrowserSlot(
                index=i,
                first_max_renders=max(1, round(self.config.BROWSER_MAX_RENDERS * (i + 1) / pool_size)),
                first_max_age=self.config.BROWSER_MAX_AGE * (i + 1) / pool_size,
            )
            for i in range(pool_size)
        ]
        self._update_pool_metrics()

    @property
    def _is_driver_recycling(self) -> bool:
        return self.playwright is not None and self._driver_recycle_gen == self._driver_gen

    @property
    def browser(self) -> Browser | None:
        """Primary connected browser (or None when idle/rotated), kept for compatibility."""
        for slot in self._pool:
            if slot.browser is not None and slot.browser.is_connected():
                return slot.browser
        return None

    @property
    def _active(self) -> int:
        return sum(slot.active for slot in self._pool)

    @property
    def healthy(self):
        # Disconnected/recycled browsers recover on the next request. Readiness must
        # not strand an idle worker after routine rotation, but must surface pending
        # global driver recovery.
        return not self._stopping and self.playwright is not None and not self._is_driver_recycling

    def _update_pool_metrics(self) -> None:
        connected = sum(
            1 for slot in self._pool if slot.browser is not None and slot.browser.is_connected()
        )
        draining = sum(1 for slot in self._pool if slot.recycle_pending)
        if self._stopping or self._is_driver_recycling:
            ready = 0
        else:
            ready = sum(
                1
                for slot in self._pool
                if slot.browser is not None
                and slot.browser.is_connected()
                and not slot.recycle_pending
            )
        with suppress(Exception):
            BROWSER_POOL_SIZE.set(len(self._pool))
            BROWSER_POOL_READY.set(ready)
            BROWSER_POOL_DRAINING.set(draining)
            BROWSER_CONNECTED.set(1 if connected > 0 else 0)

    def _mark_driver_recycle(self, driver_gen: int) -> None:
        if self.playwright is not None and driver_gen == self._driver_gen:
            self._driver_recycle_gen = driver_gen
            self._update_pool_metrics()

    @asynccontextmanager
    async def _admit(self):
        # No await between check and increment: admission is atomic on the event loop.
        if self._stopping or self._pending >= self.config.RENDER_CONCURRENCY + self.config.RENDER_QUEUE_SIZE:
            raise RenderBusyError("renderer busy; retry later", budget="render_queue")
        self._pending += 1
        acquired = False
        try:
            with suppress(Exception):
                RENDER_QUEUE_WAITING.inc()
            try:
                async with asyncio.timeout(self.config.RENDER_QUEUE_TIMEOUT):
                    await self._slots.acquire()
                    acquired = True
            except TimeoutError as exc:
                raise RenderBusyError("render queue wait exceeded", budget="render_queue_timeout") from exc
            finally:
                with suppress(Exception):
                    RENDER_QUEUE_WAITING.dec()
            with suppress(Exception):
                RENDER_IN_PROGRESS.inc()
            yield
        finally:
            self._pending -= 1
            if acquired:
                self._slots.release()
                with suppress(Exception):
                    RENDER_IN_PROGRESS.dec()

    def _on_slot_disconnected(self, slot: _BrowserSlot, browser: Browser) -> None:
        if slot.browser is browser:
            self._update_pool_metrics()

    async def _start_driver_owned(self) -> tuple[Playwright, int]:
        """Start Playwright in an owned, bounded task so cancellation/hangs never orphan it."""
        async with self._driver_lock:
            if self._stopping:
                raise RenderBusyError("renderer shutting down", budget="render_shutdown")
            if self._is_driver_recycling:
                raise RenderBusyError("browser recycling; retry shortly", budget="browser_recycling")
            if self.playwright is not None:
                return self.playwright, self._driver_gen
            if self._driver_start_task is None or self._driver_start_task.done():
                async def _launch_driver() -> Playwright:
                    manager = async_playwright()
                    driver: Playwright | None = None
                    try:
                        async with asyncio.timeout(15):
                            driver = await manager.start()
                    except BaseException:
                        # Dispose any partially established Playwright connection even if
                        # terminate() cancels _driver_start_task mid-cleanup.
                        async def _cleanup_partial() -> None:
                            with suppress(Exception):
                                async with asyncio.timeout(5):
                                    await manager.__aexit__(None, None, None)

                        await complete_before_cancel(_cleanup_partial())
                        raise
                    if self._stopping:
                        async def _stop_late() -> None:
                            with suppress(Exception):
                                async with asyncio.timeout(5):
                                    await driver.stop()

                        await complete_before_cancel(_stop_late())
                        raise RenderBusyError("renderer shutting down", budget="render_shutdown")
                    self._driver_gen += 1
                    self._driver_recycle_gen = None
                    self.playwright = driver
                    return driver

                self._driver_start_task = asyncio.create_task(_launch_driver())
            start_task = self._driver_start_task

        try:
            async with asyncio.timeout(15):
                driver = await asyncio.shield(start_task)
        except BaseException:
            if start_task.done() and self._driver_start_task is start_task:
                self._driver_start_task = None
            raise
        if self._driver_start_task is start_task:
            self._driver_start_task = None
        return driver, self._driver_gen

    async def _stop_driver_locked(self):
        pending_start, self._driver_start_task = self._driver_start_task, None
        if pending_start is not None and not pending_start.done():
            pending_start.cancel()

            async def _await_pending() -> None:
                with suppress(BaseException):
                    async with asyncio.timeout(6):
                        await pending_start

            await complete_before_cancel(_await_pending())
        driver = self.playwright
        stopped_gen = self._driver_gen
        if driver is not None:
            for slot in self._pool:
                if slot.driver_gen == stopped_gen:
                    slot.browser = None
                    slot.renders = 0
                    slot.recycle_pending = False
                    slot.recycle_reason = None
            try:
                async def _stop_it() -> None:
                    try:
                        async with asyncio.timeout(5):
                            await driver.stop()
                    except Exception as exc:
                        logger.warning("Playwright driver shutdown failed: {}", exc)

                await complete_before_cancel(_stop_it())
            finally:
                if self.playwright is driver:
                    self.playwright = None
                self._driver_recycle_gen = None
        else:
            self._driver_recycle_gen = None

    async def _close_slot_browser_locked(
        self, slot: _BrowserSlot, *, expected_driver_gen: int | None = None
    ) -> bool:
        """Close one slot's browser with cancellation-preserving timeout. Returns False on failure."""
        if expected_driver_gen is not None and slot.driver_gen != expected_driver_gen:
            return True
        browser, slot.browser = slot.browser, None
        old_driver_gen = slot.driver_gen
        ok = True
        try:
            if browser is not None:
                try:
                    async with asyncio.timeout(5):
                        await browser.close()
                except asyncio.CancelledError:
                    # Interrupted close leaves browser state uncertain; require driver recovery.
                    self._mark_driver_recycle(old_driver_gen)
                    raise
                except Exception as exc:
                    ok = False
                    logger.warning("Browser slot {} close failed: {}", slot.index, exc)
        finally:
            slot.renders = 0
            slot.recycle_pending = False
            slot.recycle_reason = None
            self._update_pool_metrics()
        return ok

    async def _close_draining_slot_locked(self, slot: _BrowserSlot) -> bool:
        """Close a slot that is already draining with zero active reservations. Returns True if driver drain needed."""
        if slot.active != 0 or not slot.recycle_pending:
            return False
        reason = slot.recycle_reason or "other"
        old_driver_gen = slot.driver_gen
        slot.rotated_once = True
        close_ok = await self._close_slot_browser_locked(slot)
        with suppress(Exception):
            BROWSER_ROTATIONS.labels(reason=reason).inc()
        if not close_ok:
            self._mark_driver_recycle(old_driver_gen)
            return True
        return False

    async def _drain_driver_if_idle(self) -> None:
        """Close idle browsers concurrently and stop the shared driver once quiescent."""
        if not self._is_driver_recycling or self._active > 0 or self._in_flight_launches > 0:
            return
        target_gen = self._driver_gen

        async def _close_if_idle(slot: _BrowserSlot) -> bool:
            async with slot.lock:
                if slot.active > 0 or self._in_flight_launches > 0:
                    return False
                if slot.browser is not None and slot.driver_gen == target_gen:
                    await self._close_slot_browser_locked(slot, expected_driver_gen=target_gen)
                return True

        results = await asyncio.gather(*(_close_if_idle(slot) for slot in self._pool))
        if not all(results):
            return
        async with self._driver_lock:
            if (
                self._driver_gen == target_gen
                and self._is_driver_recycling
                and self._active == 0
                and self._in_flight_launches == 0
            ):
                await self._stop_driver_locked()
        self._update_pool_metrics()

    async def _ensure_slot_browser_locked(self, slot: _BrowserSlot) -> tuple[Browser, int]:
        if self._stopping:
            raise RenderBusyError("renderer shutting down", budget="render_shutdown")
        if self._is_driver_recycling:
            raise RenderBusyError("browser recycling; retry shortly", budget="browser_recycling")
        # Rotate an idle browser proactively if its max_age expired while unused.
        expired_idle = False
        if slot.browser is not None and slot.browser.is_connected() and slot.active <= 1:
            _, max_age = self._slot_limits(slot)
            if slot.started and time.monotonic() - slot.started >= max_age:
                expired_idle = True
        if slot.browser is None or not slot.browser.is_connected() or expired_idle:
            if slot.browser is not None:
                reason = "max_age" if expired_idle else "disconnected"
                if expired_idle:
                    slot.rotated_once = True
                with suppress(Exception):
                    BROWSER_ROTATIONS.labels(reason=reason).inc()
            old_driver_gen = slot.driver_gen
            close_ok = await self._close_slot_browser_locked(slot)
            if not close_ok:
                self._mark_driver_recycle(old_driver_gen)
                raise RenderBusyError("browser recycling; retry shortly", budget="browser_recycling")
            self._in_flight_launches += 1
            launched_driver_gen: int | None = None
            try:
                driver, launched_driver_gen = await self._start_driver_owned()
                if self._stopping or self._is_driver_recycling:
                    raise RenderBusyError("browser recycling; retry shortly", budget="browser_recycling")
                async with asyncio.timeout(15):
                    browser = await driver.chromium.launch(headless=True)
            except RenderBusyError:
                raise
            except BaseException:
                # Only recycle the driver generation that actually failed/timed out during launch.
                if launched_driver_gen is not None:
                    self._mark_driver_recycle(launched_driver_gen)
                raise
            finally:
                self._in_flight_launches -= 1
            # If the driver was recycled while launch was in flight, close and discard the orphan.
            if self._stopping or self._driver_gen != launched_driver_gen or self._is_driver_recycling:
                with suppress(Exception):
                    async with asyncio.timeout(5):
                        await browser.close()
                raise RenderBusyError("browser recycling; retry shortly", budget="browser_recycling")
            self._browser_gen_seq += 1
            slot.browser = browser
            slot.browser_gen = self._browser_gen_seq
            slot.driver_gen = launched_driver_gen
            slot.started = time.monotonic()
            browser.on("disconnected", lambda b, s=slot: self._on_slot_disconnected(s, b))
            with suppress(Exception):
                BROWSER_STARTS.inc()
            self._update_pool_metrics()
        return slot.browser, slot.browser_gen

    def _slot_limits(self, slot: _BrowserSlot) -> tuple[int, float]:
        max_renders = self.config.BROWSER_MAX_RENDERS if slot.rotated_once else slot.first_max_renders
        max_age = self.config.BROWSER_MAX_AGE if slot.rotated_once else slot.first_max_age
        return max_renders, max_age

    def _select_slot(self) -> _BrowserSlot:
        # No await here: selecting and reserving slot.active is atomic on the event loop.
        if self._stopping:
            raise RenderBusyError("renderer shutting down", budget="render_shutdown")
        if self._is_driver_recycling:
            raise RenderBusyError("browser recycling; retry shortly", budget="browser_recycling")
        now = time.monotonic()
        candidates = []
        for slot in self._pool:
            if slot.recycle_pending:
                continue
            max_renders, max_age = self._slot_limits(slot)
            # Enforce the 2x hard cap only on busy slots (active > 0). Idle aged browsers
            # stay selectable so _ensure_slot_browser_locked() rotates them cleanly instead
            # of stranding an idle pool in permanent 429s.
            if slot.active > 0 and (
                slot.renders + slot.active >= max_renders * 2
                or (slot.browser is not None and slot.started and now - slot.started >= max_age * 2)
            ):
                continue
            candidates.append(slot)
        if not candidates:
            raise RenderBusyError("browser recycling; retry shortly", budget="browser_recycling")
        # Spread concurrent load across browsers first, then prefer already-connected idle
        # slots so low-traffic workers keep memory low until concurrency arrives.
        slot = min(
            candidates,
            key=lambda s: (
                s.active,
                0 if (s.browser is not None and s.browser.is_connected()) else 1,
                s.renders,
                s.index,
            ),
        )
        slot.active += 1
        return slot

    async def start(self):
        # Service pending driver recovery and bring up primary slot with one bounded retry
        # so an idle monitor recovery after a failed close or launch never leaves a doomed driver.
        primary = self._pool[0]
        for attempt in range(2):
            if self._is_driver_recycling:
                await self._drain_driver_if_idle()
                if self._is_driver_recycling:
                    return
            try:
                async with primary.lock:
                    if primary.recycle_pending or primary.active > 0:
                        return
                    await self._ensure_slot_browser_locked(primary)
                return
            except RenderBusyError:
                if attempt == 0 and self._is_driver_recycling and self._active == 0:
                    continue
                raise
            except BaseException:
                if self._is_driver_recycling and self._active == 0:
                    await self._drain_driver_if_idle()
                raise

    async def terminate(self):
        self._stopping = True
        self._update_pool_metrics()

        async def _close_slot(slot: _BrowserSlot) -> None:
            async with slot.lock:
                await self._close_slot_browser_locked(slot)

        try:
            await asyncio.gather(*(_close_slot(slot) for slot in self._pool), return_exceptions=True)
        finally:
            try:
                async with self._driver_lock:
                    await complete_before_cancel(self._stop_driver_locked())
                self._update_pool_metrics()
            finally:
                await complete_before_cancel(self.asset_resolver.close())

    def _validate_html(self, html):
        size = utf8_byte_length(html)
        if size > self.config.RENDER_MAX_HTML_BYTES:
            raise RenderLimitError("HTML exceeds configured byte limit",
                budget="html_bytes", actual=size, limit=self.config.RENDER_MAX_HTML_BYTES)
        return size

    def render_template(self, template: str, data: dict) -> str:
        self._validate_html(template)
        compiled = _get_cached_template(template)
        retained = 0
        if compiled is not None:
            record_template_cache("hit")
        else:
            compiled = _JINJA_ENV.from_string(template)
            retained = _template_retained_bytes(template, compiled)
            if retained > min(_TEMPLATE_CACHE_MAX_ITEM_BYTES, _TEMPLATE_CACHE_MAX_BYTES):
                retained = 0
                record_template_cache("bypass")
            else:
                record_template_cache("miss")
        # Stream output so repeated template blocks cannot build an unbounded result.
        chunks, size = [], 0
        for chunk in compiled.generate(data):
            size += utf8_byte_length(chunk)
            if size > self.config.RENDER_MAX_HTML_BYTES:
                raise RenderLimitError("rendered template exceeds HTML byte limit",
                    budget="template_bytes", actual=size, limit=self.config.RENDER_MAX_HTML_BYTES)
            chunks.append(chunk)
        # Only retain templates that completed rendering within budget and sandbox rules.
        if retained:
            _store_cached_template(template, compiled, retained)
        return "".join(chunks)

    async def from_jinja_template(self, template: str, data: dict) -> tuple[str, str]:
        return await self.from_html(self.render_template(template, data))

    async def from_html(self, html: str) -> tuple[str, str]:
        self._validate_html(html)
        path, absolute = generate_data_path(suffix="html", namespace="rendered")
        Path(path).write_text(html, encoding="utf-8")
        return path, absolute

    @staticmethod
    def _resolve_viewport_size(
        html_content: str, screenshot_options: ScreenshotOptions
    ) -> tuple[int | None, int | None]:
        """根据 HTML 内容（字符串）推断 viewport 大小（宽, 高）。

        优先级：
        1. 调用方在 ScreenshotOptions 中显式指定 `viewport_width` / `viewport_height`；
        2. 从 HTML 中的 `<meta name="viewport" content="width=...; height=...">` 自动解析；
        3. 未能解析到时返回对应的 None（调用方可选择使用 Playwright 默认值）。
        """

        viewport_width: int | None = screenshot_options.viewport_width
        viewport_height: int | None = screenshot_options.viewport_height

        # 如果两者都有显式值，直接返回
        if viewport_width is not None and viewport_height is not None:
            return viewport_width, viewport_height

        # 未指定时，尝试从 HTML meta 中解析（只读前 4KB 即可命中 <head> 区域）
        try:
            head_snippet = html_content[:4096]

            # 尝试解析宽度和高度（允许任意顺序出现在 content 中）
            if viewport_width is None:
                if m := _VIEWPORT_WIDTH_RE.search(head_snippet):
                    viewport_width = int(m[1])

            if viewport_height is None:
                if m := _VIEWPORT_HEIGHT_RE.search(head_snippet):
                    viewport_height = int(m[1])
        except (re.error, ValueError) as e:
            logger.debug(f"Adjust viewport from meta tag failed: {e}")

        return viewport_width, viewport_height

    def _validate_dimensions(self, width, height, factor):
        if (not math.isfinite(width) or not math.isfinite(height)
                or width <= 0 or height <= 0):
            raise RenderLimitError("screenshot requires finite positive dimensions",
                budget="invalid_dimensions")
        physical_width, physical_height = math.ceil(width * factor), math.ceil(height * factor)
        details = {"width": width, "height": height, "dpr": factor,
                   "physical_width": physical_width, "physical_height": physical_height}
        if max(physical_width, physical_height) > self.config.RENDER_MAX_DIMENSION:
            raise RenderLimitError("screenshot exceeds configured dimension limit",
                budget="screenshot_dimension", limit=self.config.RENDER_MAX_DIMENSION, **details)
        if physical_width * physical_height > self.config.RENDER_MAX_PIXELS:
            raise RenderLimitError("screenshot exceeds configured pixel limit",
                budget="screenshot_pixels", actual=physical_width * physical_height,
                limit=self.config.RENDER_MAX_PIXELS, **details)

    def _viewport(self, html, options):
        width, height = self._resolve_viewport_size(html, options)
        width, height = width or 800, height or 720
        if width > self.config.RENDER_MAX_VIEWPORT_WIDTH or height > self.config.RENDER_MAX_VIEWPORT_HEIGHT:
            raise RenderLimitError("viewport exceeds configured limit", budget="viewport",
                width=width, height=height, max_width=self.config.RENDER_MAX_VIEWPORT_WIDTH,
                max_height=self.config.RENDER_MAX_VIEWPORT_HEIGHT)
        level = options.device_scale_factor_level or "normal"
        self._validate_dimensions(width, height, self.SCALE_FACTOR_MAP[level])
        if options.clip:
            clip = options.clip
            if any(not math.isfinite(v) for v in clip.values()) or clip["x"] < 0 or clip["y"] < 0:
                raise RenderLimitError("clip must have finite non-negative coordinates", budget="invalid_clip")
            factor = 1 if options.scale == "css" else self.SCALE_FACTOR_MAP[level]
            self._validate_dimensions(clip["width"], clip["height"], factor)
            if clip["x"] + clip["width"] > self.config.RENDER_MAX_DIMENSION or clip["y"] + clip["height"] > self.config.RENDER_MAX_DIMENSION:
                raise RenderLimitError("clip extends beyond configured dimension limit",
                    budget="clip_extent", limit=self.config.RENDER_MAX_DIMENSION, **clip)
        return width, height, level

    async def _capture_fast_png(self, context, page, options, viewport, clip_rect) -> bytes:
        width, height, level = viewport
        dpr = self.SCALE_FACTOR_MAP[level]
        disable_animations = (options.animations if options.animations is not None else "disabled") == "disabled"
        hide_caret = (options.caret if options.caret is not None else "hide") == "hide"
        cdp = None
        try:
            clip_w = float(clip_rect["width"])
            clip_h = float(clip_rect["height"])
            if disable_animations or hide_caret:
                post = await page.evaluate(
                    _PREPARE_FAST_SCREENSHOT_SCRIPT,
                    {
                        "disableAnimations": disable_animations,
                        "hideCaret": hide_caret,
                        "jsEnabled": self.config.RENDER_JAVASCRIPT_ENABLED,
                    },
                )
                # Intersect with post-preparation bounds so shrinking animations match Playwright
                # while never exceeding the pre-validated pixel budget.
                if isinstance(post, dict) and post.get("width") and post.get("height"):
                    clip_w = min(clip_w, float(post["width"]))
                    clip_h = min(clip_h, float(post["height"]))
            cdp = await context.new_cdp_session(page)
            if dpr != 1.0:
                await cdp.send(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": width, "height": height, "deviceScaleFactor": dpr, "mobile": False},
                )
            if options.omit_background:
                await cdp.send(
                    "Emulation.setDefaultBackgroundColorOverride",
                    {"color": {"r": 0, "g": 0, "b": 0, "a": 0}},
                )
            params: dict = {
                "format": "png",
                "optimizeForSpeed": True,
                "clip": {
                    "x": float(clip_rect["x"]),
                    "y": float(clip_rect["y"]),
                    "width": clip_w,
                    "height": clip_h,
                    "scale": (1.0 / dpr) if options.scale == "css" else 1.0,
                },
                "captureBeyondViewport": True,
            }
            raw = await cdp.send("Page.captureScreenshot", params)
            return base64.b64decode(raw["data"])
        finally:
            if cdp is not None:
                async def _detach() -> None:
                    with suppress(Exception):
                        async with asyncio.timeout(2):
                            await cdp.detach()

                await complete_before_cancel(_detach())

    async def _capture(self, html, options, viewport):
        loop = asyncio.get_running_loop()
        render_deadline = loop.time() + self.config.RENDER_TIMEOUT
        width, height, level = viewport
        slot: _BrowserSlot | None = None
        context = None
        context_attempted = False
        origin_browser_gen: int | None = None
        page_open = False
        try:
            # Reserve a pool slot atomically without holding a global lock across
            # browser launch or context creation, allowing true multi-browser parallelism.
            slot = self._select_slot()
            async with slot.lock:
                # Revalidate lifecycle state after acquiring slot.lock so a queued
                # reservation never enters an already-draining slot.
                if self._stopping:
                    raise RenderBusyError("renderer shutting down", budget="render_shutdown")
                if self._is_driver_recycling or slot.recycle_pending:
                    raise RenderBusyError("browser recycling; retry shortly", budget="browser_recycling")
                browser, origin_browser_gen = await self._ensure_slot_browser_locked(slot)
                context_attempted = True
                try:
                    with measure_stage("context_create"):
                        context = await browser.new_context(
                            viewport={"width": width, "height": height},
                            device_scale_factor=self.SCALE_FACTOR_MAP[level],
                            java_script_enabled=self.config.RENDER_JAVASCRIPT_ENABLED,
                            service_workers="block",
                            accept_downloads=False,
                        )
                except BaseException:
                    # Mark slot draining while still holding slot.lock so queued waiters
                    # cannot slip in before asynchronous cleanup runs.
                    if slot.browser_gen == origin_browser_gen:
                        slot.recycle_pending = True
                        slot.recycle_reason = slot.recycle_reason or "context_error"
                        self._update_pool_metrics()
                    raise
            requests = 0

            async def route_resource(route):
                nonlocal requests
                requests += 1
                request = route.request
                with suppress(PlaywrightError):
                    # Keep fonts, CSS, scripts, and images for existing templates; prevent
                    # extra documents/media and unbounded request fan-out.
                    if (requests > self.config.RENDER_MAX_RESOURCE_REQUESTS
                            or request.resource_type in {"media", "websocket"}
                            or request.is_navigation_request()
                            or not request.url.startswith(("http://", "https://"))):
                        await route.abort()
                        return
                    has_post_data = request.method == "GET" and request.post_data_buffer is not None
                    if not self.asset_resolver.may_handle(
                        request.url, request.method, request.resource_type, has_post_data
                    ):
                        await route.continue_()
                        return
                    # The abbreviated request.headers omits cookies.
                    resolution = await self.asset_resolver.resolve(
                        request.url, request.method, request.resource_type, await request.all_headers(),
                        has_post_data=has_post_data,
                        timeout_budget=render_deadline - loop.time(),
                    )
                    if resolution.action == "fulfill":
                        asset = resolution.asset
                        assert asset is not None
                        await route.fulfill(
                            status=200, body=asset.body, content_type=asset.content_type, headers=asset.headers
                        )
                    elif resolution.action == "abort":
                        await route.abort()
                    else:
                        await route.continue_()

            await context.route("**/*", route_resource)
            page = await context.new_page()
            page_open = True
            with suppress(Exception):
                RENDER_ACTIVE_PAGES.inc()
            # DOM readiness is independent of analytics/polling connections. Wait for
            # load, fonts, and images up to one bounded budget, then measure in the
            # same IPC roundtrip so static pages avoid redundant waits.
            with measure_stage("set_content"):
                await page.set_content(
                    html, wait_until="domcontentloaded", timeout=self.config.RENDER_TIMEOUT * 1000
                )
            with measure_stage("asset_wait"):
                budget_ms = self.config.RENDER_ASSET_TIMEOUT_MS
                if budget_ms <= 0:
                    layout = await page.evaluate(_STOP_AND_MEASURE_SCRIPT, True)
                elif self.config.RENDER_JAVASCRIPT_ENABLED:
                    layout = await page.evaluate(_WAIT_AND_MEASURE_SCRIPT, budget_ms)
                else:
                    # Chromium pauses DOM timers when java_script_enabled=False, so rely on
                    # Playwright's driver-side timeout for load, fonts, and images.
                    assets_ready = True
                    try:
                        await page.wait_for_function(_ASSETS_READY_PREDICATE, timeout=budget_ms)
                    except PlaywrightTimeout:
                        assets_ready = False
                    layout = await page.evaluate(_STOP_AND_MEASURE_SCRIPT, not assets_ready)
            if not layout["ready"]:
                logger.warning("Asset deadline reached; rendering available content")
            size = {"width": layout["width"], "height": layout["height"]}
            factor = 1 if options.scale == "css" else self.SCALE_FACTOR_MAP[level]
            if options.full_page and not options.clip:
                self._validate_dimensions(size["width"], size["height"], factor)
            kwargs = self._screenshot_kwargs(options)
            if options.full_page and not options.clip:
                # Freeze the checked rectangle so late layout growth cannot bypass
                # the pixel budget between measurement and screenshot.
                kwargs["clip"] = {"x": 0, "y": 0, **size}
            # Use CDP fast PNG only for single-frame, full-page unclipped PNGs (preserving exact
            # Playwright clip-trimming, scroll-offset, and iframe animation semantics otherwise).
            frames = getattr(page, "frames", ())
            single_frame = not isinstance(frames, (list, tuple)) or len(frames) <= 1
            use_fast_png = (
                (options.type or "png") == "png"
                and bool(options.full_page)
                and not options.clip
                and single_frame
                and (
                    options.encoding == "fast"
                    or (options.encoding is None and self.config.RENDER_FAST_PNG)
                )
            )
            with measure_stage("screenshot"):
                if use_fast_png:
                    screenshot_deadline = loop.time() + (kwargs["timeout"] / 1000)
                    async with asyncio.timeout_at(screenshot_deadline):
                        result = await self._capture_fast_png(
                            context, page, options, viewport, kwargs["clip"]
                        )
                        if loop.time() > screenshot_deadline:
                            raise TimeoutError("screenshot deadline exceeded")
                        if len(result) > self.config.RENDER_MAX_IMAGE_BYTES:
                            # Release oversized fast PNG before capturing standard fallback within
                            # the same shared screenshot deadline.
                            result = b""
                            remaining_ms = (screenshot_deadline - loop.time()) * 1000
                            if remaining_ms <= 0:
                                raise TimeoutError("screenshot deadline exceeded")
                            kwargs["timeout"] = remaining_ms
                            result = await page.screenshot(**kwargs)
                            if loop.time() > screenshot_deadline:
                                raise TimeoutError("screenshot deadline exceeded")
                else:
                    result = await page.screenshot(**kwargs)
            if len(result) > self.config.RENDER_MAX_IMAGE_BYTES:
                raise RenderLimitError("encoded image exceeds configured byte limit",
                    budget="image_bytes", actual=len(result), limit=self.config.RENDER_MAX_IMAGE_BYTES)
            return result
        finally:
            try:
                if slot is not None:
                    await complete_before_cancel(
                        self._release_context(slot, context, context_attempted, origin_browser_gen)
                    )
            finally:
                if page_open:
                    with suppress(Exception):
                        RENDER_ACTIVE_PAGES.dec()

    async def _release_context(
        self,
        slot: _BrowserSlot,
        context,
        context_attempted: bool,
        origin_browser_gen: int | None,
    ):
        if not context_attempted and context is None:
            # Reservation never touched the browser; decrement atomically without waiting
            # on a potentially blocked launch/new_context holding slot.lock.
            slot.active -= 1
            self._update_pool_metrics()
            if slot.active == 0 and slot.recycle_pending:
                driver_needs_drain = False
                async with slot.lock:
                    driver_needs_drain = await self._close_draining_slot_locked(slot)
                if driver_needs_drain or self._is_driver_recycling:
                    await self._drain_driver_if_idle()
            elif self._is_driver_recycling and self._active == 0:
                await self._drain_driver_if_idle()
            return
        context_failed = context_attempted and context is None
        close_cancelled = False
        if context is not None:
            try:
                async with asyncio.timeout(5):
                    await context.close()
            except asyncio.CancelledError:
                context_failed = True
                close_cancelled = True
                raise
            except Exception as exc:
                context_failed = True
                logger.warning("Context cleanup failed on slot {}: {}", slot.index, exc)
            finally:
                if close_cancelled:
                    # Ensure reservation accounting still runs even if cleanup itself was cancelled.
                    await self._finalize_slot_release(slot, context_failed, context_attempted, origin_browser_gen)
        await self._finalize_slot_release(slot, context_failed, context_attempted, origin_browser_gen)

    async def _finalize_slot_release(
        self,
        slot: _BrowserSlot,
        context_failed: bool,
        context_attempted: bool,
        origin_browser_gen: int | None,
    ) -> None:
        # Update reservation and rotation accounting atomically on the event loop BEFORE
        # taking slot.lock so a slow monitor launch or sibling new_context can never stall
        # shielded request release.
        slot.active -= 1
        same_gen = (
            origin_browser_gen is not None
            and slot.browser is not None
            and slot.browser_gen == origin_browser_gen
        )
        if same_gen:
            if context_failed:
                slot.recycle_pending = True
                slot.recycle_reason = slot.recycle_reason or "context_error"
            if context_attempted:
                slot.renders += 1
            max_renders, max_age = self._slot_limits(slot)
            due_reason: str | None = None
            if slot.renders >= max_renders:
                due_reason = "max_renders"
            elif slot.started and time.monotonic() - slot.started >= max_age:
                due_reason = "max_age"
            if due_reason is not None and not slot.recycle_pending:
                # Best-effort staggering: defer planned rotation if another pool slot
                # is already draining, bounded by a 2x count/age hard cap.
                sibling_draining = len(self._pool) > 1 and any(
                    s is not slot and s.recycle_pending for s in self._pool
                )
                hard_cap = (
                    slot.renders + slot.active >= max_renders * 2
                    or (slot.started and time.monotonic() - slot.started >= max_age * 2)
                )
                if not sibling_draining or hard_cap:
                    slot.recycle_pending = True
                    slot.recycle_reason = slot.recycle_reason or due_reason
        # Refresh gauges immediately before any awaited browser close.
        self._update_pool_metrics()
        driver_needs_drain = False
        if slot.active == 0 and slot.recycle_pending:
            async with slot.lock:
                driver_needs_drain = await self._close_draining_slot_locked(slot)
        if driver_needs_drain or self._is_driver_recycling:
            await self._drain_driver_if_idle()

    async def html2pic_bytes(self, html_content: str, screenshot_options: ScreenshotOptions) -> bytes:
        level = screenshot_options.device_scale_factor_level or "normal"
        fmt = screenshot_options.type or "png"
        started = time.perf_counter()
        result = "error"
        try:
            self._validate_html(html_content)
            viewport = self._viewport(html_content, screenshot_options)
            scale_factor = self.SCALE_FACTOR_MAP[viewport[2]]
            with suppress(Exception):
                RENDER_VIEWPORT_PIXELS.labels(scale=viewport[2]).observe(
                    viewport[0] * viewport[1] * scale_factor * scale_factor
                )
            async with self._admit():
                try:
                    async with asyncio.timeout(self.config.RENDER_TIMEOUT):
                        image = await self._capture(html_content, screenshot_options, viewport)
                except (TimeoutError, PlaywrightTimeout) as exc:
                    raise RenderTimeoutError("render deadline exceeded", budget="render_timeout") from exc
            with suppress(Exception):
                RENDER_OUTPUT_BYTES.labels(format=fmt).observe(len(image))
            result = "success"
            return image
        except asyncio.CancelledError:
            result = "cancelled"
            raise
        except RenderLimitError:
            result = "limit"
            raise
        except RenderBusyError:
            result = "busy"
            raise
        except RenderTimeoutError:
            result = "timeout"
            raise
        finally:
            with suppress(Exception):
                RENDER_REQUESTS.labels(result=result, format=fmt, scale=level).inc()
                RENDER_DURATION.labels(result=result, scale=level).observe(
                    time.perf_counter() - started
                )

    async def html2pic_file(self, html_content: str, screenshot_options: ScreenshotOptions) -> str:
        image = await self.html2pic_bytes(html_content, screenshot_options)
        path, _ = generate_data_path(suffix=screenshot_options.type or "png", namespace="rendered")
        Path(path).write_bytes(image)
        return path

    async def html2pic(self, html_file_path: str, screenshot_options: ScreenshotOptions) -> str:
        size = Path(html_file_path).stat().st_size
        if size > self.config.RENDER_MAX_HTML_BYTES:
            raise RenderLimitError("HTML file exceeds configured byte limit",
                budget="html_file_bytes", actual=size, limit=self.config.RENDER_MAX_HTML_BYTES)
        return await self.html2pic_file(Path(html_file_path).read_text(encoding="utf-8"), screenshot_options)

    def _screenshot_kwargs(self, opts: ScreenshotOptions) -> dict:
        kwargs = opts.model_dump(exclude_none=True)
        for name in ("viewport_width", "viewport_height", "device_scale_factor_level", "encoding"):
            kwargs.pop(name, None)
        if opts.type != "jpeg":
            kwargs.pop("quality", None)
        # A client timeout of zero must not disable the server's budget.
        kwargs["timeout"] = min(opts.timeout or self.config.RENDER_SCREENSHOT_TIMEOUT_MS,
                                self.config.RENDER_SCREENSHOT_TIMEOUT_MS)
        kwargs.setdefault("animations", "disabled")
        return kwargs
