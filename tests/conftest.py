"""Shared fixtures for the test suite."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from prometheus_client import CollectorRegistry, Counter

# Patch before test collection imports the module-level storage service.
_patch_boto3 = patch("boto3.client")
_patch_boto3.start()


@pytest.fixture
def storage_metrics(monkeypatch):
    from t2i_service.observability import metrics

    registry = CollectorRegistry()
    counter = Counter("storage", "S3 operations", ("operation", "result"), registry=registry)
    monkeypatch.setattr(metrics, "IMAGE_STORAGE_OPERATIONS", counter)
    return registry


@pytest.fixture
def mock_cache():
    """A fully mocked RedisImageCache for API tests."""
    mock = MagicMock()
    mock.get = AsyncMock(return_value=None)  # cache miss by default
    mock.set = AsyncMock(return_value=True)
    return mock


@pytest.fixture
def mock_storage():
    """A fully mocked StorageService for API tests."""
    mock = MagicMock()
    mock.download_stream = MagicMock(return_value=None)
    mock.aio_upload = AsyncMock(return_value=True)
    mock.aio_put_bytes = AsyncMock(return_value=True)
    return mock


@pytest.fixture
def mock_render():
    """Mock the in-memory renderer used by the API."""
    mock = MagicMock()
    mock.render_template.side_effect = lambda tmpl, data: (
        f"<html><body>{data.get('body', data)}</body></html>"
    )
    mock.html2pic_bytes = AsyncMock(return_value=b"\x89PNG\r\n\x1a\nfake-bytes")
    return mock


@pytest.fixture
def client(mock_storage, mock_render, mock_cache):
    """FastAPI TestClient with render, storage, and cache fully mocked."""
    with (
        patch("t2i_service.api.app.storage_service", mock_storage),
        patch("t2i_service.api.app.render", mock_render),
        patch("t2i_service.api.app.cache", mock_cache),
    ):
        from fastapi.testclient import TestClient

        from t2i_service.api import app

        yield TestClient(app)


@pytest.fixture
def sample_template():
    return """<html>
<head><meta name="viewport" content="width=600"></head>
<body><h1>{{ title }}</h1><p>{{ body }}</p></body>
</html>"""


@pytest.fixture
def sample_html():
    return """<html>
<head><meta name="viewport" content="width=800"></head>
<body><h1>Hello</h1></body>
</html>"""
