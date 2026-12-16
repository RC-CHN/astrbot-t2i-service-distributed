import asyncio
import os
import subprocess
import sys
import threading
from importlib import import_module
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request
from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

from t2i_service.api import middleware
from t2i_service.config import Settings
from t2i_service.observability import metrics
from t2i_service.render import Text2ImgRender, engine
from t2i_service.storage import RedisImageCache

from .test_resource_limits import fake_driver

api = import_module("t2i_service.api.app")


def test_metrics_disabled_by_default_in_settings(monkeypatch):
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    monkeypatch.delenv("METRICS_TOKEN", raising=False)
    cfg = Settings(_env_file=None)
    assert cfg.METRICS_ENABLED is False
    assert cfg.METRICS_TOKEN == ""


def test_settings_accept_compose_env(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("PORT=8999\nREDIS_MAXMEMORY=512mb\nMETRICS_ENABLED=true\n")
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    assert Settings(_env_file=env).METRICS_ENABLED


@pytest.mark.parametrize("enabled", ["true", "false"])
def test_metrics_registration_at_import(enabled):
    # Collector registration happens once at import. Use a fresh interpreter for each mode.
    script = """
import os
from fastapi.testclient import TestClient
from prometheus_client import generate_latest
from t2i_service.api import app
from t2i_service.config import settings
from t2i_service.observability import metrics

assert settings.METRICS_ENABLED == (os.environ["METRICS_ENABLED"] == "true")
metrics.record_stage_duration("screenshot", 0.1)
metrics.record_asset_cache("lru", "hit")
metrics.record_template_cache("miss")
client = TestClient(app)
assert client.get("/healthz").status_code == 200
response = client.get("/metrics")
if settings.METRICS_ENABLED:
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert b't2i_http_requests_total{method="GET",route="/healthz",status_code="200"} 1.0' in response.content
    assert b't2i_http_requests_in_progress{method="GET"} 0.0' in response.content
    assert b't2i_stage_duration_seconds_count{stage="screenshot"} 1.0' in response.content
    assert b't2i_asset_cache_requests_total{result="hit",tier="lru"} 1.0' in response.content
    assert b't2i_template_cache_requests_total{result="miss"} 1.0' in response.content
    assert b't2i_asset_cache_entries 0.0' in response.content
    assert b't2i_asset_cache_bytes 0.0' in response.content
else:
    assert response.status_code == 404
    assert b"t2i_" not in generate_latest()
"""
    src = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ, METRICS_ENABLED=enabled, METRICS_TOKEN="", PYTHONPATH=str(src))
    subprocess.run([sys.executable, "-c", script], env=env, check=True, timeout=15)


@pytest.mark.parametrize("encoding", ["default", "fast"])
def test_all_generation_stages_observed_once(client, monkeypatch, encoding):
    registry = CollectorRegistry()
    histogram = Histogram("stage_seconds", "Duration", ("stage",), registry=registry)
    monkeypatch.setattr(metrics, "METRICS_ENABLED", True)
    monkeypatch.setattr(metrics, "RENDER_STAGE_DURATION", histogram)
    renderer = Text2ImgRender(Settings(_env_file=None))
    monkeypatch.setattr(api, "render", renderer)
    monkeypatch.setattr(renderer, "_capture_fast_png", AsyncMock(return_value=b"png"))
    starter, *_ = fake_driver()
    monkeypatch.setattr(engine, "async_playwright", lambda: starter)
    response = client.post("/text2img/generate", json={
        "tmpl": "Hello {{ name }}", "tmpldata": {"name": "private"},
        "json": True, "options": {"encoding": encoding},
    })
    assert response.status_code == 200
    expected = {
        "body_read", "template", "context_create", "set_content",
        "asset_wait", "screenshot", "redis_set", "s3_put",
    }
    counts = {
        s.labels["stage"]: s.value for f in registry.collect()
        for s in f.samples if s.name == "stage_seconds_count"
    }
    assert counts == dict.fromkeys(expected, 1)
    assert b"private" not in generate_latest(registry)


def test_cache_outcomes_and_gauges(monkeypatch):
    from .test_assets import MARKED, resolve, resolver_with

    registry = CollectorRegistry()
    monkeypatch.setattr(metrics, "METRICS_ENABLED", True)
    monkeypatch.setattr(metrics, "ASSET_CACHE_REQUESTS",
                        Counter("asset", "Assets", ("tier", "result"), registry=registry))
    monkeypatch.setattr(metrics, "TEMPLATE_CACHE_REQUESTS",
                        Counter("template", "Templates", ("result",), registry=registry))
    monkeypatch.setattr(metrics, "ASSET_CACHE_ENTRIES", Gauge("entries", "Count", registry=registry))
    monkeypatch.setattr(metrics, "ASSET_CACHE_BYTES", Gauge("size", "Size", registry=registry))
    monkeypatch.setattr(engine, "_TEMPLATE_CACHE", engine.OrderedDict())
    monkeypatch.setattr(engine, "_TEMPLATE_CACHE_BYTES", 0)
    renderer = Text2ImgRender()
    sample = registry.get_sample_value
    for _ in range(2):
        renderer.render_template("{{ name }}", {"name": "private"})
    monkeypatch.setattr(engine, "_TEMPLATE_CACHE_MAX_ITEM_BYTES", 100)
    renderer.render_template("x" * 200, {})
    for result in ("hit", "miss", "bypass"):
        assert sample("template_total", {"result": result}) == 1

    async def scenario():
        resolver = resolver_with()
        await resolve(resolver, MARKED)
        await resolve(resolver)
        await resolve(resolver)
        await resolve(resolver, headers={"Cookie": "private"})
        resolver._session.get.side_effect = TimeoutError()
        await resolve(resolver, MARKED + "?variant")
        assert sample("asset_total", {"tier": "bundled", "result": "hit"}) == 1
        for result in ("hit", "miss", "bypass", "error"):
            assert sample("asset_total", {"tier": "lru", "result": result}) == 1
        assert sample("size") == 4 and sample("entries") == 1
        await resolver.close()
        assert sample("size") == sample("entries") == 0
        assert b"private" not in generate_latest(registry)
        assert b"https://" not in generate_latest(registry)

    asyncio.run(scenario())


@pytest.fixture
def scrape(monkeypatch):
    monkeypatch.setattr(api, "METRICS_ENABLED", True)
    monkeypatch.setattr(api.settings, "METRICS_TOKEN", "")

    async def request(auth=b""):
        headers = [(b"authorization", auth)] if auth else []
        return await api.prometheus_metrics(Request({"type": "http", "headers": headers}))

    return request


def test_bearer_auth_rejects_malformed_bytes_and_ignores_scheme_case(scrape, monkeypatch):
    monkeypatch.setattr(api.settings, "METRICS_TOKEN", "secret")
    for auth in (b"", b"Basic secret", b"Bearer wrong", b"Bearer \xff", b"Bearer"):
        response = asyncio.run(scrape(auth))
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
    assert asyncio.run(scrape(b"bEaReR secret")).status_code == 200
    monkeypatch.setattr(api.settings, "METRICS_TOKEN", "非ASCII")
    assert asyncio.run(scrape(b"Bearer wrong")).status_code == 401


def test_scrape_holds_admission_until_collection_thread_exits(scrape, monkeypatch):
    async def scenario():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def collect():
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return b"sample 1\n"

        collector = MagicMock(side_effect=collect)
        monkeypatch.setattr(api, "generate_latest", collector)
        first = asyncio.create_task(scrape())
        try:
            await asyncio.wait_for(started.wait(), 2)
            for _ in range(2):
                first.cancel()
                await asyncio.sleep(0)
                busy = await asyncio.wait_for(scrape(), 1)
                assert busy.status_code == 429
                assert busy.headers["retry-after"] == "1"
                assert not first.done()
            collector.assert_called_once()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert (await scrape()).body == b"sample 1\n"

    asyncio.run(scenario())


@pytest.mark.parametrize("source", ["html", "tmpl", "tmplname"])
def test_disabled_metrics_skip_input_encoding(source, client, monkeypatch):
    class TrackedText(str):
        encodings = 0

        def encode(self, *args, **kwargs):
            self.encodings += 1
            return super().encode(*args, **kwargs)

    monkeypatch.setattr(api, "METRICS_ENABLED", False)
    text = TrackedText("input")
    request = api.GenerateRequest()
    if source == "tmplname":
        request.tmplname = "example"
        monkeypatch.setattr(Path, "read_text", lambda *args, **kwargs: text)
    else:
        setattr(request, source, text)
    assert asyncio.run(api.text2img(request)).status_code == 200
    assert text.encodings == 0


@pytest.fixture
def http_metrics(monkeypatch):
    # Local series keep the assertions independent of other requests and import settings.
    registry = CollectorRegistry()
    monkeypatch.setattr(middleware, "METRICS_ENABLED", True)
    monkeypatch.setattr(
        middleware,
        "HTTP_REQUESTS",
        Counter("requests", "Requests", ("method", "route", "status_code"), registry=registry),
    )
    monkeypatch.setattr(
        middleware,
        "HTTP_REQUEST_DURATION",
        Histogram("duration", "Latency", ("method", "route"), registry=registry),
    )
    monkeypatch.setattr(
        middleware,
        "HTTP_REQUESTS_IN_PROGRESS",
        Gauge("active", "Active requests", ("method",), registry=registry),
    )
    monkeypatch.setattr(
        middleware,
        "REQUEST_REJECTIONS",
        Counter(
            "rejections",
            "Rejected requests",
            ("operation", "status_code", "budget"),
            registry=registry,
        ),
    )
    return registry


def test_metric_route_bounds_cardinality():
    assert (
        middleware.metric_route("/text2img/data/rendered/a-unique-id.png") == "/text2img/data/{id}"
    )
    assert middleware.metric_route("/healthz/") == "/healthz"
    assert middleware.metric_route("/readyz") == "/readyz"
    assert middleware.metric_route("/not-found/random-path") == "unmatched"


def test_custom_methods_share_one_label_in_all_http_metrics(client, http_metrics):
    for method in ("CUSTOM-A", "CUSTOM-B", "TRACE"):
        assert client.request(method, "/healthz").status_code == 405
    labels = {"method": "OTHER", "route": "/healthz"}
    sample = http_metrics.get_sample_value
    assert sample("requests_total", dict(labels, status_code="405")) == 3
    assert sample("duration_count", labels) == 3
    assert sample("active", {"method": "OTHER"}) == 0
    assert {s.labels["method"] for f in http_metrics.collect() for s in f.samples} == {"OTHER"}


def test_middleware_counts_trailing_slash_budget_rejections(client, http_metrics, monkeypatch):
    monkeypatch.setattr(api.settings, "RENDER_MAX_REQUEST_BYTES", 32)
    resp = client.post("/text2img/generate/", json={"html": "x" * 100})
    assert resp.status_code == 413
    assert (
        http_metrics.get_sample_value(
            "requests_total",
            {"method": "POST", "route": "/text2img/generate", "status_code": "413"},
        )
        == 1
    )
    assert (
        http_metrics.get_sample_value(
            "rejections_total",
            {"operation": "generate", "status_code": "413", "budget": "request_bytes"},
        )
        == 1
    )


def test_metrics_route_creates_no_http_series(http_metrics, client, monkeypatch):
    monkeypatch.setattr(api, "METRICS_ENABLED", True)
    monkeypatch.setattr(api.settings, "METRICS_TOKEN", "")
    monkeypatch.setattr(api, "generate_latest", lambda: generate_latest(http_metrics))
    assert client.get("/metrics").status_code == 200
    assert all(not family.samples for family in http_metrics.collect())


def test_broken_http_metrics_preserve_budget_rejections(http_metrics, client, monkeypatch):
    monkeypatch.setattr(api.settings, "RENDER_MAX_REQUEST_BYTES", 1)
    for metric in (
        middleware.HTTP_REQUESTS,
        middleware.HTTP_REQUESTS_IN_PROGRESS,
        middleware.REQUEST_REJECTIONS,
    ):
        monkeypatch.setattr(metric, "labels", MagicMock(side_effect=RuntimeError))
    assert client.post("/text2img/generate", content=b"xx").status_code == 413


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("cancel", "499"),
        ("disconnect", "499"),
        ("http.response.start", "500"),
        ("http.response.body", "500"),
        ("broken_pipe", "499"),
    ],
)
def test_incomplete_http_requests_are_counted(http_metrics, failure, expected):
    async def downstream(scope, receive, send):
        if failure == "cancel":
            raise asyncio.CancelledError
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b"data"})

    async def send(message):
        if failure == "broken_pipe":
            raise BrokenPipeError
        if message["type"] == failure:
            raise RuntimeError("send failed")

    app = middleware.MetricsMiddleware(middleware.RequestBudgetMiddleware(downstream))
    scope = {"type": "http", "method": "POST", "path": "/text2img/generate"}
    message = "http.disconnect" if failure == "disconnect" else "http.request"
    request = app(scope, AsyncMock(return_value={"type": message}), send)
    if failure == "disconnect":
        asyncio.run(request)
    else:
        error = {"cancel": asyncio.CancelledError, "broken_pipe": BrokenPipeError}.get(
            failure, RuntimeError
        )
        with pytest.raises(error):
            asyncio.run(request)

    labels = {"method": "POST", "route": "/text2img/generate"}
    sample = http_metrics.get_sample_value
    assert sample("requests_total", dict(labels, status_code=expected)) == 1
    assert sample("duration_count", labels) == 1
    assert sample("active", {"method": "POST"}) == 0


def test_cache_operations_record_hit_miss_and_unavailable(monkeypatch):
    registry = CollectorRegistry()
    counter = Counter("cache", "Cache operations", ("operation", "result"), registry=registry)
    monkeypatch.setattr("t2i_service.storage.cache.CACHE_OPERATIONS", counter)

    async def scenario():
        cache = RedisImageCache()
        cache._redis = MagicMock(getrange=AsyncMock(side_effect=[b"img", b""]))
        assert await cache.get("k1") == b"img"
        assert await cache.get("k2") is None
        offline = RedisImageCache()
        with patch.object(offline, "connect", AsyncMock()):
            assert await offline.get("k3") is None

    asyncio.run(scenario())
    for result in ("hit", "miss", "unavailable"):
        assert registry.get_sample_value("cache_total", {"operation": "get", "result": result}) == 1


@pytest.fixture
def runtime(tmp_path):
    collector = metrics.RuntimeCollector()
    collector.cgroup_root = tmp_path / "cgroup"
    collector.proc_root = tmp_path / "proc"
    collector.cgroup_root.mkdir()
    (collector.proc_root / "self").mkdir(parents=True)
    registry = CollectorRegistry()
    registry.register(collector)
    return collector, registry


def test_nested_cgroup_v2_memory(runtime):
    collector, registry = runtime
    (collector.proc_root / "self/cgroup").write_text("1:cpu:/legacy\n0::/slice/worker\n")
    (collector.cgroup_root / "memory.current").write_text("999")
    group = collector.cgroup_root / "slice/worker"
    group.mkdir(parents=True)
    (group / "memory.current").write_text("512")
    (group / "memory.max").write_text("2048")
    (group / "memory.stat").write_text("anon 400\nfile 100\n")
    (group / "memory.events").write_text("oom 2\noom_kill 1\n")
    sample = registry.get_sample_value
    assert sample("t2i_cgroup_memory_current_bytes") == 512
    assert sample("t2i_cgroup_memory_limit_bytes") == 2048
    assert sample("t2i_cgroup_memory_usage_ratio") == 0.25
    assert sample("t2i_cgroup_memory_stat_bytes", {"type": "anon"}) == 400
    assert sample("t2i_cgroup_memory_events_total", {"event": "oom_kill"}) == 1


def test_cgroup_subtree_mount(runtime):
    collector, registry = runtime
    (collector.proc_root / "self/cgroup").write_text("0::/host/worker\n")
    (collector.proc_root / "self/mountinfo").write_text(
        f"1 2 0:1 /host {collector.cgroup_root} ro - cgroup2 cgroup2 rw\n"
    )
    group = collector.cgroup_root / "worker"
    group.mkdir()
    (group / "memory.current").write_text("42")
    assert registry.get_sample_value("t2i_cgroup_memory_current_bytes") == 42


@pytest.mark.parametrize("membership", [None, "0::/", "0::/missing", "0::/../outside"])
def test_cgroup_root_fallback_omits_unlimited_values(runtime, membership):
    collector, registry = runtime
    if membership:
        (collector.proc_root / "self/cgroup").write_text(membership)
    (collector.cgroup_root.parent / "outside").mkdir()
    (collector.cgroup_root / "memory.current").write_text("100")
    (collector.cgroup_root / "memory.max").write_text("max")
    assert registry.get_sample_value("t2i_cgroup_memory_current_bytes") == 100
    assert registry.get_sample_value("t2i_cgroup_memory_limit_bytes") is None
    assert registry.get_sample_value("t2i_cgroup_memory_usage_ratio") is None


def test_proc_skips_unreadable_entries_and_bounds_descendant_cmdlines(runtime, monkeypatch):
    collector, registry = runtime
    root = os.getpid()

    def process(pid, parent, cmdline):
        directory = collector.proc_root / str(pid)
        directory.mkdir()
        (directory / "status").write_text(f"Name: worker\nPPid: {parent}\n")
        (directory / "statm").write_text("10 2 0")
        (directory / "cmdline").write_bytes(cmdline)
        return directory

    process(root + 1, root, b"worker\0" + b"x" * 4096 + b"chromium")
    process(root + 2, root + 1, b"/bin/headless_shell")
    unrelated = process(root + 3, 0, b"chromium")
    gone = process(root + 4, root, b"chromium")
    unreadable = process(root + 5, root, b"chromium")
    original_open = Path.open

    def proc_open(path, *args, **kwargs):
        if path == gone / "status":
            raise ProcessLookupError
        if path == unreadable / "cmdline":
            raise OSError("I/O error")
        assert path != unrelated / "cmdline"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", proc_open)
    monkeypatch.setattr(os, "sysconf", lambda key: 4096, raising=False)
    samples = {s.name: s.value for family in registry.collect() for s in family.samples}
    assert samples["t2i_child_processes"] == 2
    assert samples["t2i_child_process_resident_memory_bytes"] == 4 * 4096
    assert samples["t2i_chromium_processes"] == 1
    assert samples["t2i_chromium_resident_memory_bytes"] == 2 * 4096


def test_unreadable_proc_omits_process_metrics_but_keeps_memory(runtime):
    collector, registry = runtime
    (collector.cgroup_root / "memory.current").write_text("100")
    with patch.object(Path, "iterdir", side_effect=PermissionError):
        samples = {s.name: s.value for family in registry.collect() for s in family.samples}
    assert samples == {"t2i_cgroup_memory_current_bytes": 100}
