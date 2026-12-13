import pytest
from httpx import AsyncClient

TOO_LARGE = 10**20


@pytest.mark.parametrize(
    "path", ["/flows/filter", "/flow_runs/filter", "/work_pools/filter", "/logs/filter"]
)
async def test_offset_beyond_database_range_is_rejected(client: AsyncClient, path: str):
    response = await client.post(path, json={"offset": TOO_LARGE})

    assert response.status_code == 422


@pytest.mark.parametrize(
    "path",
    [
        "/flows/paginate",
        "/flow_runs/paginate",
        "/deployments/paginate",
        "/task_runs/paginate",
    ],
)
async def test_page_beyond_database_range_is_rejected(client: AsyncClient, path: str):
    response = await client.post(path, json={"page": TOO_LARGE})

    assert response.status_code == 422
