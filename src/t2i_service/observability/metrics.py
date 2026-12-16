"""Opt-in Prometheus instrumentation and container/Chromium memory metrics."""

from __future__ import annotations

import os
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Literal

from prometheus_client import REGISTRY, Counter, Gauge, Histogram
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

from ..config import settings

METRICS_ENABLED = settings.METRICS_ENABLED


class _DisabledMetric:
    """Prometheus metric compatible no-op used when metrics are disabled."""

    def labels(self, *args, **kwargs):
        return self

    def inc(self, *args, **kwargs):
        return None

    def dec(self, *args, **kwargs):
        return None

    def set(self, *args, **kwargs):
        return None

    def observe(self, *args, **kwargs):
        return None


def _metric(metric_type, *args, **kwargs):
    if not METRICS_ENABLED:
        return _DisabledMetric()
    return metric_type(*args, **kwargs)


HTTP_REQUESTS = _metric(
    Counter,
    "t2i_http_requests_total",
    "HTTP requests handled by the t2i service.",
    ("method", "route", "status_code"),
)
HTTP_REQUEST_DURATION = _metric(
    Histogram,
    "t2i_http_request_duration_seconds",
    "HTTP request duration in seconds.",
    ("method", "route"),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)
HTTP_REQUESTS_IN_PROGRESS = _metric(
    Gauge,
    "t2i_http_requests_in_progress",
    "HTTP requests currently being handled.",
    ("method",),
)
REQUEST_REJECTIONS = _metric(
    Counter,
    "t2i_request_rejections_total",
    "Requests rejected by admission, resource budget, or render deadline controls.",
    ("operation", "status_code", "budget"),
)

RENDER_REQUESTS = _metric(
    Counter,
    "t2i_render_requests_total",
    "Completed screenshot renders.",
    ("result", "format", "scale"),
)
RENDER_DURATION = _metric(
    Histogram,
    "t2i_render_duration_seconds",
    "Screenshot render duration in seconds.",
    ("result", "scale"),
    buckets=(0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 13, 21, 34, 55, 90),
)
RENDER_STAGE_DURATION = _metric(
    Histogram,
    "t2i_stage_duration_seconds",
    "Time spent in each stage of image generation.",
    ("stage",),
    buckets=(0.0001, 0.0005, 0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
)
ASSET_CACHE_REQUESTS = _metric(
    Counter,
    "t2i_asset_cache_requests_total",
    "Static asset lookups by cache tier and outcome.",
    ("tier", "result"),
)
ASSET_CACHE_BYTES = _metric(Gauge, "t2i_asset_cache_bytes", "Body bytes in the asset LRU.")
ASSET_CACHE_ENTRIES = _metric(Gauge, "t2i_asset_cache_entries", "Entries in the asset LRU.")
TEMPLATE_CACHE_REQUESTS = _metric(
    Counter,
    "t2i_template_cache_requests_total",
    "Compiled template cache lookups.",
    ("result",),
)
RENDER_IN_PROGRESS = _metric(
    Gauge,
    "t2i_render_in_progress",
    "Screenshot renders currently holding a render slot.",
)
RENDER_QUEUE_WAITING = _metric(
    Gauge,
    "t2i_render_queue_waiting",
    "Render requests currently waiting for a render slot.",
)
RENDER_ACTIVE_PAGES = _metric(
    Gauge,
    "t2i_render_active_pages",
    "Chromium pages currently open for screenshot rendering.",
)
RENDER_INPUT_BYTES = _metric(
    Histogram,
    "t2i_render_input_bytes",
    "Size of HTML or template input in bytes.",
    ("source",),
    buckets=(1_024, 4_096, 16_384, 65_536, 262_144, 1_048_576, 4_194_304, 16_777_216),
)
RENDER_OUTPUT_BYTES = _metric(
    Histogram,
    "t2i_render_output_bytes",
    "Size of generated images in bytes.",
    ("format",),
    buckets=(16_384, 65_536, 262_144, 1_048_576, 4_194_304, 16_777_216),
)
RENDER_VIEWPORT_PIXELS = _metric(
    Histogram,
    "t2i_render_viewport_pixels",
    "Effective viewport pixels after applying the device scale factor.",
    ("scale",),
    buckets=(250_000, 500_000, 1_000_000, 2_000_000, 4_000_000, 8_000_000, 16_000_000),
)

BROWSER_CONNECTED = _metric(
    Gauge,
    "t2i_browser_connected",
    "Whether at least one managed Chromium browser is connected (1 or 0).",
)
BROWSER_POOL_SIZE = _metric(
    Gauge,
    "t2i_browser_pool_size",
    "Configured Chromium browser pool slots for this worker.",
)
BROWSER_POOL_READY = _metric(
    Gauge,
    "t2i_browser_pool_ready",
    "Connected Chromium browsers currently accepting work.",
)
BROWSER_POOL_DRAINING = _metric(
    Gauge,
    "t2i_browser_pool_draining",
    "Chromium browsers currently draining for rotation.",
)
BROWSER_STARTS = _metric(
    Counter,
    "t2i_browser_starts_total",
    "Chromium browser process starts.",
)
BROWSER_ROTATIONS = _metric(
    Counter,
    "t2i_browser_rotations_total",
    "Chromium browser rotations triggered by lifecycle limits or failures.",
    ("reason",),
)

IMAGE_STORAGE_OPERATIONS = _metric(
    Counter,
    "t2i_image_storage_operations_total",
    "S3 image storage operations.",
    ("operation", "result"),
)
IMAGE_STORAGE_DURATION = _metric(
    Histogram,
    "t2i_image_storage_duration_seconds",
    "S3 image storage operation duration in seconds.",
    ("operation",),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
CACHE_OPERATIONS = _metric(
    Counter,
    "t2i_cache_operations_total",
    "Redis image cache operations.",
    ("operation", "result"),
)


Stage = Literal[
    "body_read", "template", "context_create", "set_content", "asset_wait", "screenshot",
    "redis_set", "s3_put",
]


def record_stage_duration(stage: Stage, duration: float) -> None:
    if METRICS_ENABLED:
        with suppress(Exception):
            RENDER_STAGE_DURATION.labels(stage=stage).observe(duration)


@contextmanager
def measure_stage(stage: Stage) -> Iterator[None]:
    if not METRICS_ENABLED:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        record_stage_duration(stage, time.perf_counter() - started)


def record_asset_cache(
    tier: Literal["bundled", "lru"], result: Literal["hit", "miss", "bypass", "error"]
) -> None:
    if METRICS_ENABLED:
        with suppress(Exception):
            ASSET_CACHE_REQUESTS.labels(tier=tier, result=result).inc()


def record_asset_cache_size(size: int, entries: int) -> None:
    if METRICS_ENABLED:
        with suppress(Exception):
            ASSET_CACHE_BYTES.set(size)
            ASSET_CACHE_ENTRIES.set(entries)


def record_template_cache(result: Literal["hit", "miss", "bypass"]) -> None:
    if METRICS_ENABLED:
        with suppress(Exception):
            TEMPLATE_CACHE_REQUESTS.labels(result=result).inc()


def record_storage_operation(operation: str, result: str, duration: float) -> None:
    with suppress(Exception):
        IMAGE_STORAGE_OPERATIONS.labels(operation=operation, result=result).inc()
        IMAGE_STORAGE_DURATION.labels(operation=operation).observe(duration)


def _read_number(path: Path) -> float | None:
    try:
        return float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        # cgroup v2 uses "max" for an unlimited controller.
        return None


def _read_key_values(path: Path) -> dict[str, float]:
    values: dict[str, float] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return values
    for line in lines:
        fields = line.split()
        if len(fields) != 2:
            continue
        try:
            values[fields[0]] = float(fields[1])
        except ValueError:
            continue
    return values


def _process_tree(proc_root: Path) -> dict[int, list[tuple[int, str]]]:
    """Index each process by parent once, without reading unrelated command lines."""
    children = defaultdict(list)
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            name = ""
            with (entry / "status").open(encoding="utf-8", errors="replace") as status:
                for line in status:
                    if line.startswith("Name:"):
                        name = line[5:].strip()
                    elif line.startswith("PPid:"):
                        children[int(line[5:])].append((int(entry.name), name))
                        break
        except (OSError, ValueError):
            # Processes can disappear or change permissions between reads.
            continue
    return children


def _descendants(proc_root: Path, root_pid: int) -> list[tuple[bool, int]] | None:
    """Return (is Chromium, resident bytes) per descendant, or None without procfs."""
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        children = _process_tree(proc_root)
    except (AttributeError, OSError, ValueError):
        return None
    if not children:
        return None

    processes = []
    pending = [root_pid]
    seen = {root_pid}
    while pending:
        parent = pending.pop()
        for pid, name in children.get(parent, ()):
            if pid in seen:
                continue
            seen.add(pid)
            pending.append(pid)
            entry = proc_root / str(pid)
            try:
                statm = (entry / "statm").read_text(encoding="ascii").split()
                resident_bytes = int(statm[1]) * page_size
                with (entry / "cmdline").open("rb") as stream:
                    cmdline = stream.read(4096).decode("utf-8", errors="replace")
            except (OSError, ValueError, IndexError):
                continue
            command = f"{name} {cmdline}".lower()
            processes.append(("chrom" in command or "headless_shell" in command, resident_bytes))
    return processes


class RuntimeCollector:
    """Collect container and Chromium memory without high-cardinality PID labels."""

    cgroup_root = Path("/sys/fs/cgroup")
    proc_root = Path("/proc")

    def _worker_cgroup(self) -> Path:
        try:
            membership = (self.proc_root / "self/cgroup").read_text(encoding="utf-8")
            path = next(
                (line[3:] for line in membership.splitlines() if line.startswith("0::/")), "/"
            )
            group = Path(path)
            if ".." in group.parts:
                return self.cgroup_root
            candidate = self.cgroup_root / group.relative_to("/")
            if candidate.is_dir():
                return candidate

            # A bind mount can expose only a subtree of the host hierarchy.
            with (self.proc_root / "self/mountinfo").open(encoding="utf-8") as mounts:
                for line in mounts:
                    if " - cgroup2 " in line:
                        fields = line.split()
                        if fields[4] == str(self.cgroup_root):
                            candidate = self.cgroup_root / group.relative_to(fields[3])
                            if candidate.is_dir():
                                return candidate
        except (OSError, ValueError, IndexError):
            pass
        # Private cgroup namespaces often mount the worker at the root.
        return self.cgroup_root

    def describe(self):
        # Avoid traversing /proc while the registry is importing this collector.
        return []

    def collect(self):
        cgroup = self._worker_cgroup()
        current = _read_number(cgroup / "memory.current")
        maximum = _read_number(cgroup / "memory.max")

        current_metric = GaugeMetricFamily(
            "t2i_cgroup_memory_current_bytes",
            "Current memory charged to the t2i container cgroup.",
        )
        if current is not None:
            current_metric.add_metric([], current)
        yield current_metric

        maximum_metric = GaugeMetricFamily(
            "t2i_cgroup_memory_limit_bytes",
            "Memory limit of the t2i container cgroup.",
        )
        if maximum is not None:
            maximum_metric.add_metric([], maximum)
        yield maximum_metric

        ratio_metric = GaugeMetricFamily(
            "t2i_cgroup_memory_usage_ratio",
            "Current cgroup memory divided by its configured limit.",
        )
        if current is not None and maximum:
            ratio_metric.add_metric([], current / maximum)
        yield ratio_metric

        memory_stat = _read_key_values(cgroup / "memory.stat")
        breakdown_metric = GaugeMetricFamily(
            "t2i_cgroup_memory_stat_bytes",
            "Selected cgroup v2 memory.stat values.",
            labels=["type"],
        )
        for key in ("anon", "file", "kernel", "shmem", "sock"):
            if key in memory_stat:
                breakdown_metric.add_metric([key], memory_stat[key])
        yield breakdown_metric

        events_metric = CounterMetricFamily(
            "t2i_cgroup_memory_events",
            "Cgroup v2 memory events since the container started.",
            labels=["event"],
        )
        for event, value in _read_key_values(cgroup / "memory.events").items():
            events_metric.add_metric([event], value)
        yield events_metric

        children = _descendants(self.proc_root, os.getpid())
        if children is None:
            return
        chromium = [rss for is_chromium, rss in children if is_chromium]

        yield GaugeMetricFamily(
            "t2i_child_processes",
            "Number of descendant processes owned by the t2i worker.",
            value=len(children),
        )
        yield GaugeMetricFamily(
            "t2i_child_process_resident_memory_bytes",
            "Summed resident memory of descendant processes.",
            value=sum(rss for _, rss in children),
        )
        yield GaugeMetricFamily(
            "t2i_chromium_processes",
            "Number of Chromium descendant processes.",
            value=len(chromium),
        )
        yield GaugeMetricFamily(
            "t2i_chromium_resident_memory_bytes",
            "Summed resident memory of Chromium descendant processes.",
            value=sum(chromium),
        )


RUNTIME_COLLECTOR = RuntimeCollector()
if METRICS_ENABLED:
    REGISTRY.register(RUNTIME_COLLECTOR)
