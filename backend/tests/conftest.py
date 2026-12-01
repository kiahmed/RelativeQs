"""Shared test fixtures."""
import pytest

from app.services.cache import MemoryCache


@pytest.fixture(autouse=True)
def _fresh_process_cache():
    """MemoryCache is process-wide (that is the point in production: the poll
    loop and the API share it). Tests each want an isolated cache, so wipe that
    shared state before and after every test."""
    MemoryCache._local.clear()
    yield
    MemoryCache._local.clear()
