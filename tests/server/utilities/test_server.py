import tracemalloc
import urllib.parse

import pytest
from fastapi import (
    FastAPI,
)
from fastapi.testclient import TestClient

from prefect.server.utilities.server import (
    MAX_JSON_NESTING_DEPTH,
    PrefectRouter,
    _find_excessive_nesting,
    _find_unpaired_surrogate,
    method_paths_from_routes,
)

pytestmark = pytest.mark.clear_db


class TestParsing:
    @pytest.fixture
    def client(self):
        app = FastAPI()
        router = PrefectRouter()

        @router.get("/{x}")
        def echo(x: str):
            return x

        app.include_router(router)
        client = TestClient(app)
        return client

    def test_url_encoded_variables(self, client):
        """FastAPI automatically handles url-encoded variables"""
        x = "| ; 👍"
        response = client.get(f"/{x}")
        quoted_response = client.get(urllib.parse.quote(f"/{x}"))

        assert x == response.json() == quoted_response.json()


def test_method_paths_from_routes_includes_effective_included_router_paths() -> None:
    app = FastAPI()
    router = PrefectRouter()

    @router.get("/items/{name}")
    def read_item(name: str) -> str:
        return name

    app.include_router(router, prefix="/api")

    assert "GET /api/items/{name}" in method_paths_from_routes(app.router.routes)


def test_find_excessive_nesting_and_surrogate_bounded_memory_on_wide_payload() -> None:
    payload: list[object] = [[] for _ in range(100_000)]
    for _ in range(MAX_JSON_NESTING_DEPTH - 3):
        payload = [payload]
    body = {"parameters": {"x": payload}}

    tracemalloc.start()
    try:
        assert _find_excessive_nesting(body, ("body",)) is None
        _, nesting_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    tracemalloc.start()
    try:
        assert _find_unpaired_surrogate(body, ("body",)) is None
        _, surrogate_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert nesting_peak < 1024 * 1024
    assert surrogate_peak < 1024 * 1024


def test_find_excessive_nesting_and_surrogate_return_first_location() -> None:
    assert _find_excessive_nesting({"a": [{"b": []}]}, ("body",), max_depth=3) is None
    assert _find_excessive_nesting({"a": [{"b": [[]]}]}, ("body",), max_depth=3) == (
        "body",
        "a",
        0,
        "b",
        0,
    )
    assert _find_unpaired_surrogate({"bad\ud800key": ["\udc00"]}, ("body",)) == (
        "body",
    )
    assert _find_unpaired_surrogate({"ok": [{"nested": "\ud800"}]}, ("body",)) == (
        "body",
        "ok",
        0,
        "nested",
    )
