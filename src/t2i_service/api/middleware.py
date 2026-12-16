"""Observe HTTP requests and bound admission before Starlette parses the body."""

import asyncio
import json
import time
from contextlib import suppress

from fastapi.responses import JSONResponse
from loguru import logger
from starlette.requests import ClientDisconnect

from ..config import settings
from ..observability.metrics import (
    HTTP_REQUEST_DURATION,
    HTTP_REQUESTS,
    HTTP_REQUESTS_IN_PROGRESS,
    METRICS_ENABLED,
    REQUEST_REJECTIONS,
    measure_stage,
)

_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def metric_route(path: str) -> str:
    path = path.rstrip("/")
    if path == "/text2img/data" or path.startswith("/text2img/data/"):
        return "/text2img/data/{id}"
    if path in {
        "/text2img/generate",
        "/healthz",
        "/readyz",
        "/metrics",
        "/docs",
        "/redoc",
        "/openapi.json",
    }:
        return path
    return "unmatched"


class MetricsMiddleware:
    """Observe budget rejections and streamed responses without buffering bodies."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not METRICS_ENABLED:
            return await self.app(scope, receive, send)
        route = metric_route(scope["path"])
        if route == "/metrics":
            return await self.app(scope, receive, send)

        method = scope["method"].upper()
        if method not in _HTTP_METHODS:
            method = "OTHER"
        started = time.perf_counter()
        status_code = None
        disconnected = False
        completed = False

        async def receive_wrapper():
            nonlocal disconnected
            try:
                message = await receive()
            except OSError:
                disconnected = True
                raise
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def send_wrapper(message):
            nonlocal status_code, disconnected, completed
            try:
                await send(message)
            except OSError:
                # ASGI servers signal a closed connection on send with OSError.
                disconnected = True
                raise
            if message["type"] == "http.response.start":
                status_code = message["status"]
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                completed = True

        with suppress(Exception):
            HTTP_REQUESTS_IN_PROGRESS.labels(method=method).inc()
        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        except (asyncio.CancelledError, ClientDisconnect):
            status_code = 499
            raise
        except Exception:
            if not completed:
                status_code = None
            raise
        finally:
            if status_code is None or (disconnected and not completed):
                status_code = 499 if disconnected else 500
            with suppress(Exception):
                HTTP_REQUESTS_IN_PROGRESS.labels(method=method).dec()
            with suppress(Exception):
                HTTP_REQUESTS.labels(method=method, route=route, status_code=str(status_code)).inc()
                HTTP_REQUEST_DURATION.labels(method=method, route=route).observe(
                    time.perf_counter() - started
                )


def log_rejection(operation, status, reason, **details):
    # Only caller-supplied numeric budgets and fixed diagnostic messages belong
    # here. Never include HTML, template data, request URLs or credentials.
    with suppress(Exception):
        REQUEST_REJECTIONS.labels(
            operation=operation,
            status_code=str(status),
            budget=str(details.get("budget") or "other"),
        ).inc()
    logger.warning(
        json.dumps(
            {
                "event": "request_rejected",
                "operation": operation,
                "status": status,
                "reason": reason,
                **details,
            },
            ensure_ascii=False,
        )
    )


class RequestBudgetMiddleware:
    def __init__(self, app, config=None):
        self.app = app
        self.config = config or settings
        self.active = 0
        self.downloads = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["method"] == "GET" and scope["path"].startswith("/text2img/data/"):
            if self.downloads >= self.config.IMAGE_DOWNLOAD_CONCURRENCY:
                return await self._error(
                    scope,
                    receive,
                    send,
                    429,
                    "image downloads busy; retry later",
                    budget="download_concurrency",
                    active=self.downloads,
                    limit=self.config.IMAGE_DOWNLOAD_CONCURRENCY,
                )
            self.downloads += 1
            try:
                return await self.app(scope, receive, send)
            finally:
                self.downloads -= 1
        if scope["method"] != "POST" or scope["path"].rstrip("/") != "/text2img/generate":
            return await self.app(scope, receive, send)
        capacity = self.config.RENDER_CONCURRENCY + self.config.RENDER_QUEUE_SIZE
        if self.active >= capacity:
            return await self._error(
                scope,
                receive,
                send,
                429,
                "renderer busy; retry later",
                budget="request_concurrency",
                active=self.active,
                limit=capacity,
            )
        self.active += 1
        try:
            with measure_stage("body_read"):
                outcome = await self._read_body(receive)
            if outcome is None:
                return
            if isinstance(outcome, tuple):
                status, message, details = outcome
                return await self._error(scope, receive, send, status, message, **details)
            payload = outcome
            outcome = None
            delivered = False

            async def buffered_receive():
                nonlocal delivered, payload
                if not delivered:
                    delivered = True
                    # Release our reference immediately so large request bodies can be
                    # reclaimed before Chromium capture and persistence finish.
                    data, payload = payload, b""
                    return {"type": "http.request", "body": data, "more_body": False}
                return await receive()

            await self.app(scope, buffered_receive, send)
        finally:
            self.active -= 1

    async def _read_body(self, receive):
        """Read bounded request body in an isolated frame so chunk locals are freed early."""
        first: bytes | None = None
        buf: bytearray | None = None
        total = 0
        try:
            async with asyncio.timeout(10):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return None
                    chunk = message.get("body", b"")
                    if chunk:
                        total += len(chunk)
                        if total > self.config.RENDER_MAX_REQUEST_BYTES:
                            return (
                                413,
                                "request body exceeds configured byte limit",
                                {
                                    "budget": "request_bytes",
                                    "actual": total,
                                    "limit": self.config.RENDER_MAX_REQUEST_BYTES,
                                },
                            )
                        if buf is not None:
                            buf.extend(chunk)
                        elif first is None:
                            first = chunk
                        else:
                            buf = bytearray(first)
                            first = None
                            buf.extend(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            return (
                408,
                "request body read timed out",
                {"budget": "request_timeout"},
            )
        if buf is not None:
            return bytes(buf)
        return first or b""

    @staticmethod
    async def _error(scope, receive, send, status, message, **details):
        log_rejection(
            "download" if scope["method"] == "GET" else "generate", status, message, **details
        )
        response = JSONResponse(
            status_code=status,
            content={"code": 1, "message": message, "data": {}},
            headers={"Retry-After": "2"} if status == 429 else None,
        )
        await response(scope, receive, send)
