"""Exact bundled assets and a per-worker cache of public HTTPS responses."""

import asyncio
import base64
import hashlib
import ipaddress
import json
import re
import socket
import ssl
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from urllib.request import parse_http_list

import aiohttp
import certifi
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.helpers import is_ip_address

from ..config import Settings
from ..observability.metrics import record_asset_cache, record_asset_cache_size

_RESOURCE_TYPES = {"script", "stylesheet", "font", "image"}
_BYPASS_HEADERS = {
    "authorization",
    "cookie",
    "range",
    "if-none-match",
    "if-modified-since",
    "if-match",
    "if-unmodified-since",
    "if-range",
}
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_BUNDLED_DIR = Path(__file__).with_name("bundled_assets")


@dataclass(frozen=True)
class CachedAsset:
    body: bytes
    content_type: str
    headers: dict[str, str]
    expires_at: float | None = None


@dataclass(frozen=True)
class AssetResolution:
    action: Literal["fulfill", "continue", "abort"]
    asset: CachedAsset | None = None
    tier: str | None = None


class BundledAssetStore:
    def __init__(self, directory: Path = _BUNDLED_DIR) -> None:
        self._assets: dict[str, CachedAsset] = {}
        try:
            manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
            for entry in manifest["assets"]:
                path = directory / entry["path"]
                body = path.read_bytes()
                digest = base64.b64encode(hashlib.sha384(body).digest()).decode("ascii")
                if "sha384-" + digest != entry["sha384"]:
                    raise RuntimeError(f"Bundled asset SHA-384 mismatch for {path}")
                self._assets[entry["url"]] = CachedAsset(
                    body, entry["content_type"], entry["headers"]
                )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"Cannot load bundled assets from {directory}: {exc}") from exc

    def get(self, url: str) -> CachedAsset | None:
        return self._assets.get(url)


@cache
def _bundled_store() -> BundledAssetStore:
    return BundledAssetStore()


class _BlockedAddressError(Exception):
    """The target is not a public address."""


_Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _parse_allow_cidrs(raw: str) -> tuple[_Network, ...]:
    networks: list[_Network] = []
    for item in raw.split(","):
        cidr = item.strip()
        if not cidr:
            continue
        networks.append(ipaddress.ip_network(cidr, strict=False))
    return tuple(networks)


def _check_public_address(address: str, allow_networks: tuple[_Network, ...] = ()) -> None:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError as exc:
        raise _BlockedAddressError(address) from exc
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        else:
            if any(ip in net for net in allow_networks):
                return
            if not ip.is_global or ip.is_site_local:
                raise _BlockedAddressError(address)
    if any(ip in net for net in allow_networks):
        return
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise _BlockedAddressError(address)


# aiohttp selects the environment proxy per request, including NO_PROXY exclusions.
_proxy_endpoint: ContextVar[tuple[str | None, int | None] | None] = ContextVar(
    "asset_proxy_endpoint", default=None
)


async def _anonymous_request(
    request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
) -> aiohttp.ClientResponse:
    # trust_env also reads origin credentials from .netrc.
    request.headers.popall("Authorization", None)
    proxy = request.proxy
    token = _proxy_endpoint.set((proxy.raw_host, proxy.port) if proxy else None)
    try:
        return await handler(request)
    finally:
        _proxy_endpoint.reset(token)


class _PublicResolver(AbstractResolver):
    def __init__(self, allow_networks: tuple[_Network, ...] = ()) -> None:
        self._resolver = aiohttp.DefaultResolver()
        self._allow_networks = allow_networks

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        records = await self._resolver.resolve(host, port, family)
        if (host, port) != _proxy_endpoint.get():
            for record in records:
                _check_public_address(record["host"], self._allow_networks)
        return records

    async def close(self) -> None:
        await self._resolver.close()


def _bypass_request(headers: Mapping[str, str]) -> bool:
    for name, value in headers.items():
        name = name.lower()
        if name in _BYPASS_HEADERS:
            return True
        if name == "cache-control" and ("no-store" in value.lower() or "no-cache" in value.lower()):
            return True
    return False


def _freshness(headers: Mapping[str, str], max_bytes: int) -> int:
    """Return remaining public freshness in seconds, or zero to leave the request to Chromium."""
    # Combine repeated fields so a second Cache-Control or Vary cannot evade checks.
    fields: dict[str, str] = {}
    for key, value in headers.items():
        key = key.lower()
        fields[key] = f"{fields[key]},{value}" if key in fields else value
    if "set-cookie" in fields or "content-range" in fields:
        return 0
    if fields.get("access-control-allow-origin", "").strip() != "*":
        return 0
    vary = {token.strip().lower() for token in fields.get("vary", "").split(",") if token.strip()}
    if not vary <= {"accept-encoding", "origin"}:
        return 0

    ages: dict[str, str] = {}
    for directive in parse_http_list(fields.get("cache-control", "")):
        if directive.count('"') % 2:
            return 0
        name, _, value = directive.partition("=")
        name = name.strip().lower()
        if name in {"private", "no-store", "no-cache"}:
            return 0
        if name in {"s-maxage", "max-age"}:
            value = value.strip()
            if name in ages or not re.fullmatch(r'[0-9]+|"[0-9]+"', value):
                return 0
            ages[name] = value.strip('"')
    lifetime = ages.get("s-maxage", ages.get("max-age", ""))
    age = fields.get("age", "0").strip()
    if not lifetime or not age.isdecimal():
        return 0
    try:
        if int(fields.get("content-length", "0")) > max_bytes:
            return 0
        return max(0, int(lifetime) - int(age))
    except ValueError:
        return 0


def _bypass() -> AssetResolution:
    record_asset_cache("lru", "bypass")
    return AssetResolution("continue")


def _error() -> AssetResolution:
    record_asset_cache("lru", "error")
    return AssetResolution("abort", tier="lru")


class PublicAssetResolver:
    def __init__(self, config: Settings) -> None:
        self.config = config
        self._bundled = _bundled_store() if config.RENDER_BUNDLED_ASSETS_ENABLED else None
        self._hosts = {
            host.strip().lower()
            for host in config.RENDER_ASSET_CACHE_HOSTS.split(",")
            if host.strip()
        }
        if not (
            config.RENDER_ASSET_CACHE_ENABLED
            and config.RENDER_ASSET_CACHE_MAX_BYTES
            and config.RENDER_ASSET_CACHE_MAX_ENTRIES
        ):
            self._hosts.clear()
        self._allow_networks = _parse_allow_cidrs(config.RENDER_ASSET_CACHE_ALLOW_CIDRS)
        self._cache: OrderedDict[str, CachedAsset] = OrderedDict()
        self._bytes = 0
        self._inflight: dict[str, asyncio.Task[AssetResolution]] = {}
        self._semaphore = asyncio.Semaphore(config.RENDER_ASSET_CACHE_MAX_CONCURRENT)
        self._session: aiohttp.ClientSession | None = None
        self._resolver: _PublicResolver | None = None
        self._closed = False

    def _allowed_host(self, url: str) -> str | None:
        if not self._hosts:
            return None
        try:
            parts = urlsplit(url)
            host = parts.hostname
            if (
                parts.scheme != "https"
                or not host
                or parts.username is not None
                or parts.port not in (None, 443)
            ):
                return None
        except ValueError:
            return None
        if "*" not in self._hosts and host not in self._hosts:
            return None
        if not is_ip_address(host) and (
            len(host) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in host.split("."))
        ):
            return None
        return host

    def may_handle(
        self, url: str, method: str, resource_type: str, has_post_data: bool = False
    ) -> bool:
        if method != "GET" or has_post_data or resource_type not in _RESOURCE_TYPES:
            return False
        if self._bundled is not None and self._bundled.get(url) is not None:
            return True
        return self._allowed_host(url) is not None

    async def resolve(
        self,
        url: str,
        method: str,
        resource_type: str,
        headers: Mapping[str, str],
        has_post_data: bool = False,
        timeout_budget: float | None = None,
    ) -> AssetResolution:
        if method != "GET" or has_post_data or resource_type not in _RESOURCE_TYPES:
            return AssetResolution("continue")
        if _bypass_request(headers):
            return _bypass() if self._allowed_host(url) else AssetResolution("continue")
        if self._bundled is not None:
            asset = self._bundled.get(url)
            if asset is not None:
                record_asset_cache("bundled", "hit")
                return AssetResolution("fulfill", asset, "bundled")
            record_asset_cache("bundled", "miss")

        host = self._allowed_host(url)
        if host is None:
            return AssetResolution("continue")
        if self._closed:
            return AssetResolution("abort")
        # TCPConnector skips its DNS resolver for numeric hosts.
        if is_ip_address(host):
            try:
                _check_public_address(host, self._allow_networks)
            except _BlockedAddressError:
                return _error()

        asset = self._cache.get(url)
        if asset is not None:
            if asset.expires_at is not None and time.monotonic() < asset.expires_at:
                self._cache.move_to_end(url)
                record_asset_cache("lru", "hit")
                return AssetResolution("fulfill", asset, "lru")
            self._bytes -= len(self._cache.pop(url).body)
            record_asset_cache_size(self._bytes, len(self._cache))

        timeout = self.config.RENDER_ASSET_CACHE_FETCH_TIMEOUT
        if timeout_budget is not None:
            timeout = min(timeout, timeout_budget)
        if timeout <= 0:
            return _error()
        task = self._inflight.get(url)
        if task is None:
            task = asyncio.create_task(self._fetch_and_cache(url))
            self._inflight[url] = task
        try:
            async with asyncio.timeout(timeout):
                return await asyncio.shield(task)
        except TimeoutError:
            # The shared fetch records its own outcome, even if a caller stops waiting.
            return AssetResolution("abort", tier="lru")

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._resolver = _PublicResolver(self._allow_networks)
            connector = aiohttp.TCPConnector(
                resolver=self._resolver,
                # Never reuse a proxy's exempt DNS result for a direct request.
                use_dns_cache=False,
                ssl=ssl.create_default_context(cafile=certifi.where()),
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                cookie_jar=aiohttp.DummyCookieJar(),
                trust_env=True,
                auto_decompress=True,
                middlewares=(_anonymous_request,),
            )
        return self._session

    async def _fetch_and_cache(self, url: str) -> AssetResolution:
        timeout = self.config.RENDER_ASSET_CACHE_FETCH_TIMEOUT
        try:
            # Bound queued work too, independently of any one render's remaining budget.
            async with asyncio.timeout(timeout), self._semaphore:
                async with self._get_session().get(
                    url,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=min(2.0, timeout)),
                ) as response:
                    return await self._read_response(url, response)
        except (_BlockedAddressError, aiohttp.ClientError, OSError):
            return _error()
        finally:
            self._inflight.pop(url, None)

    async def _read_response(self, url: str, response: aiohttp.ClientResponse) -> AssetResolution:
        if response.status in (301, 302, 303, 307, 308):
            return _bypass()
        if response.status != 200:
            return _error()
        limit = self.config.RENDER_ASSET_CACHE_MAX_ITEM_BYTES
        freshness = _freshness(response.headers, limit)
        if not freshness:
            return _bypass()
        expires_at = time.monotonic() + min(self.config.RENDER_ASSET_CACHE_TTL, freshness)
        body = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            if len(body) + len(chunk) > limit:
                return _bypass()
            body.extend(chunk)

        headers = {"Access-Control-Allow-Origin": "*"}
        for name in ("X-Content-Type-Options", "Cross-Origin-Resource-Policy"):
            if name in response.headers:
                headers[name] = response.headers[name]
        asset = CachedAsset(
            bytes(body),
            response.headers.get("Content-Type", "application/octet-stream"),
            headers,
            expires_at,
        )
        if not self._closed:
            self._store(url, asset)
        record_asset_cache("lru", "miss")
        return AssetResolution("fulfill", asset, "lru")

    def _store(self, url: str, asset: CachedAsset) -> None:
        if len(asset.body) > self.config.RENDER_ASSET_CACHE_MAX_BYTES:
            return
        now = time.monotonic()
        if (previous := self._cache.pop(url, None)) is not None:
            self._bytes -= len(previous.body)
        self._cache[url] = asset
        self._bytes += len(asset.body)
        expired = [
            key
            for key, item in self._cache.items()
            if item.expires_at is not None and item.expires_at <= now
        ]
        for key in expired:
            self._bytes -= len(self._cache.pop(key).body)
        while (
            len(self._cache) > self.config.RENDER_ASSET_CACHE_MAX_ENTRIES
            or self._bytes > self.config.RENDER_ASSET_CACHE_MAX_BYTES
        ):
            _, evicted = self._cache.popitem(last=False)
            self._bytes -= len(evicted.body)
        record_asset_cache_size(self._bytes, len(self._cache))

    async def close(self) -> None:
        self._closed = True
        tasks = tuple(self._inflight.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=2)
        self._inflight.clear()
        self._cache.clear()
        self._bytes = 0
        record_asset_cache_size(0, 0)
        session, self._session = self._session, None
        resolver, self._resolver = self._resolver, None
        if session is not None:
            await session.close()
        elif resolver is not None:
            await resolver.close()
