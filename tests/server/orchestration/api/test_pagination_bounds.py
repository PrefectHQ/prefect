import pytest
from httpx import AsyncClient

from prefect.server.api.dependencies import MAX_OFFSET

TOO_LARGE = 10**20

PAGINATE_PATHS = [
    "/flows/paginate",
    "/flow_runs/paginate",
    "/deployments/paginate",
    "/task_runs/paginate",
]


@pytest.mark.parametrize(
    "path", ["/flows/filter", "/flow_runs/filter", "/work_pools/filter", "/logs/filter"]
)
async def test_offset_beyond_database_range_is_rejected(client: AsyncClient, path: str):
    response = await client.post(path, json={"offset": TOO_LARGE})

    assert response.status_code == 422


@pytest.mark.parametrize("path", PAGINATE_PATHS)
async def test_page_beyond_database_range_is_rejected(client: AsyncClient, path: str):
    response = await client.post(path, json={"page": TOO_LARGE})

    assert response.status_code == 422


@pytest.mark.parametrize("path", PAGINATE_PATHS)
@pytest.mark.parametrize(
    ("page", "expected_status"),
    [
        pytest.param(2**31, 200, id="page-past-32-bit-with-small-offset"),
        pytest.param(MAX_OFFSET + 1, 200, id="largest-page-whose-offset-fits"),
        pytest.param(MAX_OFFSET + 2, 422, id="smallest-page-whose-offset-overflows"),
    ],
)
async def test_page_is_checked_against_the_offset_it_produces(
    client: AsyncClient, path: str, page: int, expected_status: int
):
    response = await client.post(path, json={"page": page, "limit": 1})

    assert response.status_code == expected_status


@pytest.mark.parametrize(
    ("offset", "expected_status"),
    [
        pytest.param(MAX_OFFSET - 1, 200, id="offset-plus-limit-at-maximum"),
        pytest.param(MAX_OFFSET, 422, id="offset-plus-limit-past-maximum"),
    ],
)
async def test_concurrency_limit_filter_checks_offset_plus_limit(
    client: AsyncClient, offset: int, expected_status: int
):
    response = await client.post(
        "/concurrency_limits/filter", json={"offset": offset, "limit": 1}
    )

    assert response.status_code == expected_status
