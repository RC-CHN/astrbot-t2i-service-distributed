# t2i monitoring

Metrics are disabled by default. With `METRICS_ENABLED` unset or false, the
service registers no `t2i_*` collectors and `GET /metrics` returns `404`.

**Enabling metrics with an empty or unset `METRICS_TOKEN` allows anyone who
can reach the service to scrape it without authentication.** Use a strong
random ASCII token in production.

Set both variables in the environment or in a project-root `.env` file.
Docker Compose forwards both settings to the app. For direct execution,
run `python main.py` from the project root. Restart the worker or recreate
the Compose app container after changing the settings.

```env
METRICS_ENABLED=true
METRICS_TOKEN=<strong-random-token>
```

Send `Authorization: Bearer <token>` with each scrape. Prometheus can read
the same token from a file using this block in the scrape job.

```yaml
authorization:
  credentials_file: /path/to/token
```

Each worker runs one scrape at a time. A concurrent authenticated scrape
receives `429` with `Retry-After: 1`. Scrapes are excluded from HTTP metrics.

## Key metrics

HTTP method labels use `GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`,
`OPTIONS`, and `OTHER`. Labels exclude image IDs, template names, HTML,
URLs, process IDs, and exception messages.

- `t2i_http_requests_total` counts requests by method, route template, and
  status, including middleware rejections (408, 413, 429). The label `499`
  records cancellation or a detected client disconnect. Other response
  transmission failures count as `500`.
- `t2i_request_rejections_total` groups rejections by operation, status, and budget.
- `t2i_render_in_progress`, `t2i_render_queue_waiting`, and
  `t2i_render_active_pages` track occupied slots, queued requests, and open pages.
- `t2i_render_duration_seconds` measures render latency by result and scale.
  `t2i_render_viewport_pixels` measures the viewport after device scaling.
- `t2i_browser_pool_size`, `t2i_browser_pool_ready`, and
  `t2i_browser_pool_draining` track configured browser pool slots, connected
  browsers accepting work, and slots draining for staggered rotation.
- `t2i_browser_rotations_total` counts rotations by reason (`max_renders`,
  `max_age`, `context_error`, `disconnected`).
- `t2i_image_storage_operations_total` counts S3 operations by operation and
  result. Both storage and rendering report `result="cancelled"` when the
  caller is cancelled, even if an in-flight transfer completes.
- `t2i_cache_operations_total` tracks Redis hits, misses, successful writes,
  unavailability, and errors.
- `t2i_cgroup_memory_usage_ratio` measures the worker cgroup's memory usage
  relative to its limit. Unlimited cgroups omit the limit and ratio.
  `t2i_cgroup_memory_events_total{event="oom_kill"}` counts OOM kills.
- `t2i_chromium_resident_memory_bytes` sums RSS across Chromium descendants.
  Shared pages can be counted more than once, so the estimated memory share
  below can exceed 100%. Process metrics require readable Linux `/proc` entries.

## Useful queries

```promql
# Memory usage as a percentage of the cgroup limit
100 * t2i_cgroup_memory_usage_ratio

# Successful renders per second by pod
sum by (pod) (rate(t2i_render_requests_total{result="success"}[5m]))

# p95 latency of successful renders in seconds
histogram_quantile(
  0.95,
  sum by (le) (rate(t2i_render_duration_seconds_bucket{result="success"}[10m]))
)

# Redis cache hit ratio among completed lookups
(sum(rate(t2i_cache_operations_total{operation="get",result="hit"}[5m])) or vector(0))
/
clamp_min(sum(rate(t2i_cache_operations_total{operation="get",result=~"hit|miss"}[5m])), 1e-9)

# Budget and overload rejections by reason
sum by (budget, status_code) (rate(t2i_request_rejections_total[5m]))

# HTTP 5xx ratio
(sum(rate(t2i_http_requests_total{status_code=~"5.."}[5m])) or vector(0))
/
clamp_min(sum(rate(t2i_http_requests_total[5m])), 1e-9)

# Estimated Chromium share of cgroup memory
t2i_chromium_resident_memory_bytes
/
clamp_min(t2i_cgroup_memory_current_bytes, 1)
```
