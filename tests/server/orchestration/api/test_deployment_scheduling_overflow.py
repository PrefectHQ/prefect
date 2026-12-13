import pytest
from httpx import AsyncClient


@pytest.mark.parametrize(
    "body",
    [
        {"min_time": 1e20},
        {"start_time": "9999-12-31T23:59:59Z"},
        {"start_time": "9999-12-31T00:00:00Z", "min_time": 1e6},
    ],
)
async def test_schedule_deployment_rejects_out_of_range_dates(
    client: AsyncClient, deployment, body: dict
):
    response = await client.post(f"/deployments/{deployment.id}/schedule", json=body)

    assert response.status_code == 422
    assert "out of the supported date range" in response.json()["detail"]
