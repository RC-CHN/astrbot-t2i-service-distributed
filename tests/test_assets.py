"""Static asset resolution without external HTTP traffic."""

import asyncio
import base64
import hashlib
import json
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from multidict import CIMultiDict

from t2i_service.config import Settings
from t2i_service.render import ScreenshotOptions, Text2ImgRender, assets
from t2i_service.render.assets import BundledAssetStore, PublicAssetResolver

from .test_resource_limits import fake_driver

MARKED = "https://cdn.jsdelivr.net/npm/marked@16.4.2/lib/marked.umd.js"
URL = "https://cdn.jsdelivr.net/asset.js"
PUBLIC = {"Cache-Control": "public, max-age=300", "Access-Control-Allow-Origin": "*"}


class Response:
    def __init__(self, status=200, headers=None, chunks=(b"abcd",)):
        self.status = status
        self.headers = CIMultiDict(PUBLIC if headers is None else headers)
        self.chunks = chunks
        self.content = self
        self.reads = 0
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    async def iter_chunked(self, size):
        assert size == 65536
        for chunk in self.chunks:
            self.reads += 1
            yield chunk


def resolver_with(response=None, **kwargs):
    resolver = PublicAssetResolver(Settings(_env_file=None, **kwargs))
    resolver._session = MagicMock(
        get=MagicMock(return_value=response or Response()), close=AsyncMock()
    )
    return resolver


async def resolve(resolver, url=URL, headers=None, **kwargs):
    return await resolver.resolve(url, "GET", "script", headers or {}, **kwargs)


def test_manifest_integrity_and_exact_lookup():
    manifest = json.loads((assets._BUNDLED_DIR / "manifest.json").read_text())
    store = BundledAssetStore()
    assert len({entry["url"] for entry in manifest["assets"]}) == 30
    for entry in manifest["assets"]:
        asset = store.get(entry["url"])
        assert asset.body == (assets._BUNDLED_DIR / entry["path"]).read_bytes()
        assert asset.content_type == entry["content_type"]
        assert asset.headers == entry["headers"]
        assert asset.expires_at is None
        digest = base64.b64encode(hashlib.sha384(asset.body).digest()).decode()
        assert "sha384-" + digest == entry["sha384"]
    assert store.get(MARKED + "?v=2") is None


def test_corrupt_or_missing_bundle_fails_explicitly(tmp_path):
    entry = {"url": MARKED, "path": "script.js", "sha384": "sha384-invalid"}
    (tmp_path / "manifest.json").write_text(json.dumps({"assets": [entry]}))
    with pytest.raises(RuntimeError, match="script.js"):
        BundledAssetStore(tmp_path)
    (tmp_path / "script.js").write_bytes(b"corrupt")
    with pytest.raises(RuntimeError, match="SHA-384"):
        BundledAssetStore(tmp_path)


@pytest.mark.parametrize(
    "options",
    [
        {"RENDER_ASSET_CACHE_ENABLED": False},
        {"RENDER_ASSET_CACHE_HOSTS": ""},
        {"RENDER_ASSET_CACHE_MAX_BYTES": 0},
        {"RENDER_ASSET_CACHE_MAX_ENTRIES": 0},
    ],
)
def test_bundles_independent_of_lru(options):
    async def scenario():
        resolver = PublicAssetResolver(Settings(_env_file=None, **options))
        result = await resolve(resolver, MARKED)
        assert (result.action, result.tier) == ("fulfill", "bundled")
        assert (
            result.asset.body == (assets._BUNDLED_DIR / "marked-16.4.2/marked.umd.js").read_bytes()
        )
        assert result.asset.headers == {
            "Access-Control-Allow-Origin": "*",
            "X-Content-Type-Options": "nosniff",
        }
        assert (await resolve(resolver, MARKED + "?extra")).action == "continue"
        assert resolver._session is None

    asyncio.run(scenario())


def test_lru_fetch_once_and_preserve_only_safe_headers():
    async def scenario():
        headers = {
            **PUBLIC,
            "Content-Encoding": "br",
            "Content-Length": "20",
            "Transfer-Encoding": "chunked",
            "Content-Type": "text/javascript",
            "X-Content-Type-Options": "nosniff",
            "Cross-Origin-Resource-Policy": "cross-origin",
            "Vary": "Origin, Accept-Encoding",
        }
        resolver = resolver_with(Response(headers=headers), RENDER_BUNDLED_ASSETS_ENABLED=False)
        first = await resolve(resolver, MARKED)
        assert (first.action, first.tier) == ("fulfill", "lru")
        assert first.asset.content_type == "text/javascript"
        assert first.asset.body == b"abcd"
        assert first.asset.headers == {
            "Access-Control-Allow-Origin": "*",
            "X-Content-Type-Options": "nosniff",
            "Cross-Origin-Resource-Policy": "cross-origin",
        }
        assert (await resolve(resolver, MARKED)).asset is first.asset
        resolver._session.get.assert_called_once_with(
            MARKED, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=3, sock_connect=2)
        )

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "limit", [{"RENDER_ASSET_CACHE_MAX_ENTRIES": 2}, {"RENDER_ASSET_CACHE_MAX_BYTES": 8}]
)
def test_lru_eviction_respects_recent_hits(limit):
    async def scenario():
        resolver = resolver_with(**limit)
        for suffix in ("a", "b", "a", "c", "a"):
            assert (await resolve(resolver, URL + suffix)).action == "fulfill"
        assert resolver._session.get.call_count == 3
        assert resolver._bytes == 8
        await resolve(resolver, URL + "b")
        assert resolver._session.get.call_count == 4

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("directives", "age", "expected"),
    [
        ("max-age=20", "7", 13),
        ('MAX-AGE="5"', "0", 5),
        ("s-maxage=6, max-age=20", "2", 4),
        ("max-age=400", "5", 15),
    ],
)
def test_freshness_and_expiration(monkeypatch, directives, age, expected):
    async def scenario():
        clock = SimpleNamespace(monotonic=lambda: now)
        monkeypatch.setattr(assets, "time", clock)
        now = 100
        headers = {**PUBLIC, "Cache-Control": directives, "Age": age}
        resolver = resolver_with(Response(headers=headers), RENDER_ASSET_CACHE_TTL=15)
        first = await resolve(resolver)
        assert first.asset.expires_at == now + expected
        now += expected - 0.01
        assert (await resolve(resolver)).asset is first.asset
        now = 100 + expected
        assert (await resolve(resolver)).asset is not first.asset
        assert resolver._session.get.call_count == 2
        assert resolver._bytes == 4

    asyncio.run(scenario())


def test_expired_entry_evicted_before_live_lru(monkeypatch):
    async def scenario():
        now = 100
        monkeypatch.setattr(assets, "time", SimpleNamespace(monotonic=lambda: now))
        resolver = resolver_with(RENDER_ASSET_CACHE_MAX_ENTRIES=2)
        resolver._session.get.side_effect = [
            Response(),
            Response(headers={**PUBLIC, "Age": "299"}),
            Response(),
        ]
        active = await resolve(resolver, URL + "a")
        await resolve(resolver, URL + "b")
        now += 2
        await resolve(resolver, URL + "c")
        assert (await resolve(resolver, URL + "a")).asset is active.asset

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "changes",
    [
        {"Access-Control-Allow-Origin": None},
        {"Access-Control-Allow-Origin": "https://origin.test"},
        {"Cache-Control": None},
        {"Cache-Control": "public"},
        {"Cache-Control": "max-age=0"},
        {"Cache-Control": 'max-age=600, private="a,b"'},
        {"Cache-Control": "max-age=9, NO-store"},
        {"Cache-Control": "no-cache, s-maxage=9"},
        {"Cache-Control": "max-age=9, s-maxage=0"},
        {"Cache-Control": 'max-age="60'},
        {"Cache-Control": "max-age=9, max-age=12"},
        {"Age": "300"},
        {"Age": "301"},
        {"Age": "-1"},
        {"Age": "invalid"},
        {"Set-Cookie": "session=abc"},
        {"Content-Range": "bytes 0-3/10"},
        {"Vary": "*"},
        {"Vary": "Accept-Encoding, User-Agent"},
        {"Content-Length": "5"},
    ],
)
def test_uncacheable_headers_bypass_before_streaming(changes):
    headers = {k: v for k, v in {**PUBLIC, **changes}.items() if v is not None}
    response = Response(headers=headers)
    resolver = resolver_with(response, RENDER_ASSET_CACHE_MAX_ITEM_BYTES=4)
    assert asyncio.run(resolve(resolver)).action == "continue"
    assert response.closed and response.reads == 0
    assert not resolver._cache


def test_repeated_cache_control_fields_cannot_hide_private_response():
    response = Response()
    response.headers.add("cache-control", "private")
    assert asyncio.run(resolve(resolver_with(response))).action == "continue"
    assert response.reads == 0


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 206, 404, 503])
def test_status_checked_before_streaming(status):
    response = Response(status)
    resolver = resolver_with(response)
    expected = "continue" if 300 <= status < 400 else "abort"
    assert asyncio.run(resolve(resolver)).action == expected
    assert response.closed and response.reads == 0
    resolver._session.get.assert_called_once()


@pytest.mark.parametrize("error", [TimeoutError(), aiohttp.ClientConnectionError(), ssl.SSLError()])
def test_network_failure_aborts_without_retry(error):
    resolver = resolver_with()
    resolver._session.get.side_effect = error
    assert asyncio.run(resolve(resolver)).action == "abort"
    resolver._session.get.assert_called_once()
    assert not resolver._inflight


def test_stream_stops_at_first_oversized_chunk():
    response = Response(chunks=(b"1234", b"5", b"ignored"))
    resolver = resolver_with(response, RENDER_ASSET_CACHE_MAX_ITEM_BYTES=4)
    assert asyncio.run(resolve(resolver)).action == "continue"
    assert response.closed and response.reads == 2
    assert not resolver._cache


@pytest.mark.parametrize(
    "header",
    [
        "Cookie",
        "AUTHORIZATION",
        "Range",
        "If-None-Match",
        "If-Modified-Since",
        "if-match",
        "If-Unmodified-Since",
        "If-Range",
        "Cache-Control",
    ],
)
def test_request_headers_bypass_both_tiers(header):
    async def scenario():
        resolver = resolver_with()
        await resolve(resolver)
        for url in (MARKED, URL, URL + "?new"):
            result = await resolve(resolver, url, headers={header: "public, No-Cache"})
            assert result.action == "continue"
        resolver._session.get.assert_called_once()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("method", "resource", "post"),
    [
        ("POST", "script", False),
        ("GET", "script", True),
        ("GET", "fetch", False),
        ("GET", "xhr", False),
        ("HEAD", "font", False),
    ],
)
def test_nonstatic_requests_skip_both_tiers_and_metrics(method, resource, post):
    resolver = resolver_with()
    with patch.object(assets, "record_asset_cache") as metric:
        assert (
            asyncio.run(resolver.resolve(MARKED, method, resource, {}, post)).action == "continue"
        )
        metric.assert_not_called()
    resolver._session.get.assert_not_called()


@pytest.mark.parametrize(
    ("hosts", "url", "expected"),
    [
        ("*", "https://static.example:443/a", "fulfill"),
        (" foo.test, STATIC.EXAMPLE ", "https://static.example/a", "fulfill"),
        ("static.example", "https://sub.static.example/a", "continue"),
        ("", URL, "continue"),
        ("*", "http://cdn.jsdelivr.net/a", "continue"),
        ("*", "https://user:pass@cdn.jsdelivr.net/a", "continue"),
        ("*", "https://cdn.jsdelivr.net:8443/a", "continue"),
        ("*", "https://cdn.jsdelivr.net:bad/a", "continue"),
        ("*", "https://bad host/a", "continue"),
        ("*", "https:///a", "continue"),
    ],
)
def test_host_allowlist_and_url_rules(hosts, url, expected):
    resolver = resolver_with(RENDER_ASSET_CACHE_HOSTS=hosts)
    assert asyncio.run(resolve(resolver, url)).action == expected
    assert resolver._session.get.call_count == int(expected == "fulfill")


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "169.254.1.1",
        "224.0.0.1",
        "240.0.0.1",
        "[::1]",
        "[fe80::1]",
        "[::ffff:192.168.1.2]",
        "[::ffff:127.0.0.1]",
    ],
)
def test_private_ip_literals_abort_even_when_dns_is_skipped(address):
    resolver = resolver_with(RENDER_ASSET_CACHE_HOSTS="*")
    assert asyncio.run(resolve(resolver, f"https://{address}/a")).action == "abort"
    resolver._session.get.assert_not_called()


def test_mixed_dns_result_aborts_before_connecting(monkeypatch):
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")

    async def scenario():
        resolver = PublicAssetResolver(Settings(_env_file=None))
        records = [{"host": "8.8.8.8"}, {"host": "::ffff:169.254.169.254"}]
        try:
            with patch.object(aiohttp.DefaultResolver, "resolve", return_value=records) as dns:
                assert (await resolve(resolver)).action == "abort"
                dns.assert_awaited_once()
            session = resolver._session
            assert session.trust_env and isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        finally:
            await resolver.close()
        assert session.closed

    asyncio.run(scenario())


def test_proxy_exception_scoped_to_actual_proxy_and_no_origin_credentials(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://proxy.test:8000")
    monkeypatch.setenv("no_proxy", "unrelated.test")

    async def scenario():
        resolver = PublicAssetResolver(Settings(_env_file=None))

        async def check_connection(request, **kwargs):
            assert "Authorization" not in request.headers
            assert "Cookie" not in request.headers
            assert request.proxy.host == "proxy.test"
            assert await resolver._resolver.resolve("proxy.test", 8000) == records
            with pytest.raises(assets._BlockedAddressError):
                await resolver._resolver.resolve("cdn.jsdelivr.net", 443)
            raise aiohttp.ClientConnectionError()

        records = [{"host": "10.0.0.1"}]
        try:
            with (
                patch.object(aiohttp.DefaultResolver, "resolve", return_value=records),
                patch.object(
                    aiohttp.ClientSession, "_get_netrc_auth", return_value=aiohttp.BasicAuth("user")
                ),
                patch.object(
                    aiohttp.TCPConnector, "connect", side_effect=check_connection
                ) as connect,
            ):
                assert (await resolve(resolver)).action == "abort"
                connect.assert_awaited_once()
                with pytest.raises(assets._BlockedAddressError):
                    await resolver._resolver.resolve("proxy.test", 8000)
        finally:
            await resolver.close()

    asyncio.run(scenario())


class DelayedResponse(Response):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def iter_chunked(self, size):
        self.started.set()
        await self.release.wait()
        yield b"asset"


def test_singleflight_waiters_cancel_or_time_out_independently():
    async def scenario():
        response = DelayedResponse()
        resolver = resolver_with(response)
        first = asyncio.create_task(resolve(resolver))
        await asyncio.wait_for(response.started.wait(), 1)
        second = asyncio.create_task(resolve(resolver))
        third = asyncio.create_task(resolve(resolver))
        timed_out = await resolve(resolver, timeout_budget=0.01)
        assert timed_out.action == "abort"
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not response.closed and not second.done()
        response.release.set()
        results = await asyncio.gather(second, third)
        assert all(r.action == "fulfill" and r.asset.body == b"asset" for r in results)
        assert (await resolve(resolver)).asset is results[0].asset
        resolver._session.get.assert_called_once()
        assert not resolver._inflight

    asyncio.run(scenario())


def test_queued_fetch_has_its_own_deadline():
    async def scenario():
        resolver = resolver_with(
            RENDER_ASSET_CACHE_MAX_CONCURRENT=1, RENDER_ASSET_CACHE_FETCH_TIMEOUT=0.05
        )
        async with resolver._semaphore:
            caller = asyncio.create_task(resolve(resolver, timeout_budget=0.01))
            await asyncio.sleep(0)
            fetch = resolver._inflight[URL]
            assert (await caller).action == "abort"
            assert (await asyncio.wait_for(fetch, 1)).action == "abort"
        resolver._session.get.assert_not_called()
        assert not resolver._inflight

    asyncio.run(scenario())


def test_fetch_concurrency_and_shutdown():
    async def scenario():
        response = DelayedResponse()
        resolver = resolver_with(RENDER_ASSET_CACHE_MAX_CONCURRENT=1)
        await resolve(resolver, URL + "?warm")
        session = resolver._session
        session.get.return_value = response
        first = asyncio.create_task(resolve(resolver))
        await asyncio.wait_for(response.started.wait(), 1)
        queued = asyncio.create_task(resolve(resolver, URL + "?queued"))
        await asyncio.sleep(0)
        assert len(resolver._inflight) == 2
        assert session.get.call_count == 2  # Warmup and the first delayed request.
        await resolver.close()
        results = await asyncio.gather(first, queued, return_exceptions=True)
        assert all(isinstance(result, asyncio.CancelledError) for result in results)
        assert response.closed
        session.close.assert_awaited_once()
        assert not resolver._cache and not resolver._inflight and resolver._bytes == 0

    asyncio.run(scenario())


def test_renderer_cancellation_preserves_resolver_cleanup():
    async def scenario():
        renderer = Text2ImgRender()
        entered, finish = asyncio.Event(), asyncio.Event()

        async def close():
            entered.set()
            await finish.wait()

        with patch.object(renderer.asset_resolver, "close", side_effect=close) as cleanup:
            shutdown = asyncio.create_task(renderer.terminate())
            await asyncio.wait_for(entered.wait(), 1)
            shutdown.cancel()
            await asyncio.sleep(0)
            assert not shutdown.done()
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await shutdown
            cleanup.assert_awaited_once()

    asyncio.run(scenario())


def test_bundled_and_lru_hits_count_toward_route_budget():
    async def scenario():
        starter, _, _, context, page = fake_driver()
        render = Text2ImgRender(Settings(_env_file=None, RENDER_MAX_RESOURCE_REQUESTS=2))
        resolver = render.asset_resolver
        session = MagicMock(get=MagicMock(return_value=Response()), close=AsyncMock())
        resolver._session = session
        warm = await resolve(resolver)

        async def request_resources(*args, **kwargs):
            handler = context.route.await_args.args[1]
            for url, asset in [
                (MARKED, resolver._bundled.get(MARKED)),
                (URL, warm.asset),
                (URL, None),
            ]:
                route = MagicMock(
                    fulfill=AsyncMock(),
                    abort=AsyncMock(),
                    continue_=AsyncMock(),
                    request=MagicMock(
                        url=url,
                        method="GET",
                        resource_type="script",
                        post_data_buffer=None,
                        all_headers=AsyncMock(return_value={}),
                        is_navigation_request=lambda: False,
                    ),
                )
                await handler(route)
                if asset is None:
                    route.abort.assert_awaited_once()
                    route.fulfill.assert_not_awaited()
                else:
                    route.fulfill.assert_awaited_once_with(
                        status=200,
                        body=asset.body,
                        content_type=asset.content_type,
                        headers=asset.headers,
                    )
                    route.abort.assert_not_awaited()
                route.continue_.assert_not_awaited()

        page.set_content.side_effect = request_resources
        with (
            patch("t2i_service.render.engine.async_playwright", return_value=starter),
            patch.object(resolver, "resolve", wraps=resolver.resolve) as lookup,
        ):
            try:
                assert await render.html2pic_bytes("hi", ScreenshotOptions()) == b"png"
                assert lookup.await_count == 2
                for call in lookup.await_args_list:
                    assert 0 < call.kwargs["timeout_budget"] <= render.config.RENDER_TIMEOUT
                session.get.assert_called_once()
            finally:
                await render.terminate()
        session.close.assert_awaited_once()
        assert resolver._session is None

    asyncio.run(scenario())


def test_store_overwrite_oversized_total_and_idempotent_close():
    async def scenario():
        resolver = resolver_with(
            RENDER_ASSET_CACHE_MAX_BYTES=6, RENDER_ASSET_CACHE_MAX_ITEM_BYTES=10
        )
        first = assets.CachedAsset(b"1234", "text/javascript", {"Access-Control-Allow-Origin": "*"}, 999999999.0)
        resolver._store(URL + "a", first)
        assert resolver._bytes == 4
        # Overwriting same URL must subtract old size and preserve exact byte count.
        updated = assets.CachedAsset(b"12", "text/javascript", {"Access-Control-Allow-Origin": "*"}, 999999999.0)
        resolver._store(URL + "a", updated)
        assert resolver._bytes == 2
        # Entry larger than total cache budget must not wipe healthy cached entries.
        too_big = assets.CachedAsset(b"1234567", "text/javascript", {"Access-Control-Allow-Origin": "*"}, 999999999.0)
        resolver._store(URL + "b", too_big)
        assert list(resolver._cache.keys()) == [URL + "a"]
        assert resolver._bytes == 2
        session = resolver._session
        await resolver.close()
        await resolver.close()
        session.close.assert_awaited_once()
        assert resolver._session is None

    asyncio.run(scenario())


def test_route_skips_all_headers_for_ineligible_and_suppresses_closed_page():
    from playwright.async_api import Error as PlaywrightError

    async def scenario():
        starter, _, _, context, page = fake_driver()
        render = Text2ImgRender(Settings(_env_file=None, RENDER_ASSET_CACHE_ENABLED=False))

        async def request_resources(*args, **kwargs):
            handler = context.route.await_args.args[1]
            # Unbundled external image when LRU is disabled must skip all_headers() IPC.
            other = MagicMock(
                fulfill=AsyncMock(),
                abort=AsyncMock(),
                continue_=AsyncMock(),
                request=MagicMock(
                    url="https://unlisted.example/photo.png",
                    method="GET",
                    resource_type="image",
                    post_data_buffer=None,
                    all_headers=AsyncMock(return_value={}),
                    is_navigation_request=lambda: False,
                ),
            )
            await handler(other)
            other.request.all_headers.assert_not_awaited()
            other.continue_.assert_awaited_once()

            # Closed page during fulfill must not leak unhandled PlaywrightError.
            closed = MagicMock(
                fulfill=AsyncMock(side_effect=PlaywrightError("Target closed")),
                abort=AsyncMock(),
                continue_=AsyncMock(),
                request=MagicMock(
                    url=MARKED,
                    method="GET",
                    resource_type="script",
                    post_data_buffer=None,
                    all_headers=AsyncMock(return_value={}),
                    is_navigation_request=lambda: False,
                ),
            )
            await handler(closed)
            closed.fulfill.assert_awaited_once()

        page.set_content.side_effect = request_resources
        with patch("t2i_service.render.engine.async_playwright", return_value=starter):
            try:
                assert await render.html2pic_bytes("hi", ScreenshotOptions()) == b"png"
            finally:
                await render.terminate()

    asyncio.run(scenario())


def test_allow_cidrs_permits_transparent_fake_ip_while_blocking_other_private_ips(monkeypatch):
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("NO_PROXY", "*")

    async def scenario():
        # Default rejects RFC 2544 benchmark / fake-IP range (198.18.0.0/15).
        strict = PublicAssetResolver(Settings(_env_file=None))
        try:
            with patch.object(
                aiohttp.DefaultResolver, "resolve", return_value=[{"host": "198.18.0.13"}]
            ):
                assert (await resolve(strict)).action == "abort"
        finally:
            await strict.close()

        # Opt-in CIDR allows 198.18.0.0/15 (and IPv4-mapped ::ffff:198.18.0.13) while still
        # blocking loopback, RFC1918 cluster IPs, and cloud metadata.
        proxy_net = PublicAssetResolver(
            Settings(_env_file=None, RENDER_ASSET_CACHE_ALLOW_CIDRS="198.18.0.0/15")
        )
        resolver = assets._PublicResolver(proxy_net._allow_networks)
        try:
            for allowed in ("198.18.0.13", "::ffff:198.18.0.13"):
                with patch.object(
                    aiohttp.DefaultResolver, "resolve", return_value=[{"host": allowed}]
                ):
                    assert await resolver.resolve("cdn.jsdelivr.net", 443) == [{"host": allowed}]
            for blocked in ("127.0.0.1", "10.42.1.131", "192.168.44.201", "169.254.169.254"):
                with patch.object(
                    aiohttp.DefaultResolver, "resolve", return_value=[{"host": blocked}]
                ):
                    with pytest.raises(assets._BlockedAddressError):
                        await resolver.resolve("cdn.jsdelivr.net", 443)
        finally:
            await resolver.close()
            await proxy_net.close()

    asyncio.run(scenario())
