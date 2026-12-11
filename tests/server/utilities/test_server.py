import urllib.parse
from typing import Annotated

import pytest
from fastapi import (
    Body,
    Depends,
    FastAPI,
)
from fastapi.testclient import TestClient

from prefect.server.api.server import create_api_app
from prefect.server.utilities.server import (
    PrefectAPIRoute,
    PrefectRouter,
    configure_strict_body_field,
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


def test_configure_strict_body_field_is_idempotent_for_direct_api_routes() -> None:
    async def custom_count(
        items: Annotated[dict[str, str] | None, Body(embed=True)] = None,
    ) -> int:
        return 0 if items is None else len(items)

    direct_route = PrefectAPIRoute(
        "/custom_items/count", custom_count, methods=["POST"]
    )
    first_allowed = configure_strict_body_field(direct_route)
    second_allowed = configure_strict_body_field(direct_route)
    assert first_allowed == second_allowed
    assert first_allowed is not None
    assert {"items", "limit", "offset", "sort"} <= first_allowed

    api_app = create_api_app(
        fast_api_app_kwargs={"routes": [direct_route]},
    )
    schema = api_app.openapi()["components"]["schemas"][
        "Body_custom_count_custom_items_count_post"
    ]
    assert schema.get("additionalProperties") is False
    assert {"items", "limit", "offset", "sort"} <= set(schema["properties"].keys())


def test_included_router_dependency_body_fields_are_accepted_on_strict_routes() -> None:
    captured_tags: list[str | None] = []

    async def require_audit_tag(
        audit_tag: Annotated[str | None, Body(embed=True)] = None,
    ) -> str | None:
        captured_tags.append(audit_tag)
        return audit_tag

    app = FastAPI()
    router = PrefectRouter(prefix="/flows")

    @router.post("/filter")
    async def read_flows(
        flows: Annotated[dict[str, str] | None, Body(embed=True)] = None,
    ) -> list[str]:
        return [] if flows is None else list(flows.keys())

    app.include_router(router, dependencies=[Depends(require_audit_tag)])

    with TestClient(app) as client:
        valid_resp = client.post(
            "/flows/filter",
            json={"flows": {"name": "demo"}, "audit_tag": "ci-audit"},
        )
        assert valid_resp.status_code == 200, valid_resp.text
        assert valid_resp.json() == ["name"]
        assert captured_tags == ["ci-audit"]

        invalid_resp = client.post(
            "/flows/filter",
            json={"audit_tag": "ci-audit", "unknown_extra": 1},
        )
        assert invalid_resp.status_code == 422
        assert any(
            d.get("type") == "extra_forbidden"
            and d.get("loc") == ["body", "unknown_extra"]
            for d in invalid_resp.json().get("detail", [])
        )
