"""Tests for async_dispatch migration in prefect-dbt cloud jobs."""

import asyncio
import inspect
from collections.abc import Coroutine
from unittest.mock import AsyncMock, patch

import pytest
import respx
from httpx import Response
from prefect_dbt.cloud.credentials import DbtCloudCredentials
from prefect_dbt.cloud.exceptions import (
    DbtCloudGetJobFailed,
    DbtCloudGetRunFailed,
    DbtCloudJobRunTriggerFailed,
)
from prefect_dbt.cloud.jobs import DbtCloudJob, DbtCloudJobRun, run_dbt_cloud_job

import prefect
from prefect import flow

HEADERS = {
    "Authorization": "Bearer my_api_key",
    "x-dbt-partner-source": "prefect",
    "user-agent": f"prefect-{prefect.__version__}",
}

JOB_RUN_MIGRATED_METHODS = [
    ("get_run", "aget_run"),
    ("get_status_code", "aget_status_code"),
    ("wait_for_completion", "await_for_completion"),
    ("fetch_result", "afetch_result"),
    ("get_run_artifacts", "aget_run_artifacts"),
    ("retry_failed_steps", "aretry_failed_steps"),
]

JOB_MIGRATED_METHODS = [
    ("get_job", "aget_job"),
    ("trigger", "atrigger"),
]


@pytest.fixture
def dbt_cloud_credentials():
    return DbtCloudCredentials(api_key="my_api_key", account_id=123456789)


@pytest.fixture
def dbt_cloud_job(dbt_cloud_credentials):
    return DbtCloudJob(
        job_id=10000,
        dbt_cloud_credentials=dbt_cloud_credentials,
        interval_seconds=0,
    )


@pytest.fixture
def dbt_cloud_job_run(dbt_cloud_job):
    return DbtCloudJobRun(run_id=20000, dbt_cloud_job=dbt_cloud_job)


class TestDbtCloudAsyncDispatchMetadata:
    """Verify explicit async methods and .aio aliases are exposed on both classes."""

    @pytest.mark.parametrize(("sync_name", "async_name"), JOB_RUN_MIGRATED_METHODS)
    def test_job_run_async_method_and_aio_alias(self, sync_name, async_name):
        async_method = getattr(DbtCloudJobRun, async_name)
        sync_method = getattr(DbtCloudJobRun, sync_name)

        assert inspect.iscoroutinefunction(async_method)
        assert sync_method.aio is async_method

    @pytest.mark.parametrize(("sync_name", "async_name"), JOB_MIGRATED_METHODS)
    def test_job_async_method_and_aio_alias(self, sync_name, async_name):
        async_method = getattr(DbtCloudJob, async_name)
        sync_method = getattr(DbtCloudJob, sync_name)

        assert inspect.iscoroutinefunction(async_method)
        assert sync_method.aio is async_method


class TestDbtCloudJobAsyncDispatch:
    """Verify DbtCloudJob sync/async dispatch behavior."""

    def test_get_job_and_trigger_sync_context_return_values(self, dbt_cloud_job):
        with respx.mock(using="httpx") as respx_mock:
            respx_mock.route(host="127.0.0.1").pass_through()
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/jobs/10000/",
                headers=HEADERS,
            ).mock(return_value=Response(200, json={"data": {"id": 10000}}))
            respx_mock.post(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/jobs/10000/run/",
                headers=HEADERS,
            ).mock(
                return_value=Response(
                    200, json={"data": {"id": 20000, "project_id": 12345}}
                )
            )

            @flow
            def sync_flow():
                job = dbt_cloud_job.get_job()
                assert not isinstance(job, Coroutine)
                run = dbt_cloud_job.trigger()
                assert not isinstance(run, Coroutine)
                return job, run

            job, run = sync_flow()
            assert job == {"id": 10000}
            assert isinstance(run, DbtCloudJobRun)
            assert run.run_id == 20000

    async def test_get_job_and_trigger_async_context_and_overrides(self, dbt_cloud_job):
        with respx.mock(using="httpx") as respx_mock:
            respx_mock.route(host="127.0.0.1").pass_through()
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/jobs/10000/",
                headers=HEADERS,
            ).mock(return_value=Response(200, json={"data": {"id": 10000}}))
            respx_mock.post(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/jobs/10000/run/",
                headers=HEADERS,
            ).mock(
                return_value=Response(
                    200, json={"data": {"id": 20000, "project_id": 12345}}
                )
            )

            @flow
            async def async_flow():
                job_via_dispatch = await dbt_cloud_job.get_job()
                job_via_explicit = await dbt_cloud_job.aget_job()
                run_via_explicit = await dbt_cloud_job.atrigger()
                return job_via_dispatch, job_via_explicit, run_via_explicit

            job_via_dispatch, job_via_explicit, run_via_explicit = await async_flow()
            assert job_via_dispatch == {"id": 10000}
            assert job_via_explicit == {"id": 10000}
            assert isinstance(run_via_explicit, DbtCloudJobRun)

            forced_sync = dbt_cloud_job.get_job(_sync=True)
            assert not isinstance(forced_sync, Coroutine)
            assert forced_sync == {"id": 10000}

            forced_async = dbt_cloud_job.get_job(_sync=False)
            assert isinstance(forced_async, Coroutine)
            assert await forced_async == {"id": 10000}

    def test_sync_job_errors_propagate(self, dbt_cloud_job):
        with respx.mock(using="httpx") as respx_mock:
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/jobs/10000/",
                headers=HEADERS,
            ).mock(
                return_value=Response(
                    404, json={"status": {"user_message": "Job missing"}}
                )
            )
            respx_mock.post(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/jobs/10000/run/",
                headers=HEADERS,
            ).mock(
                return_value=Response(
                    403, json={"status": {"user_message": "Forbidden"}}
                )
            )

            with pytest.raises(DbtCloudGetJobFailed, match="Job missing"):
                dbt_cloud_job.get_job()

            with pytest.raises(DbtCloudJobRunTriggerFailed, match="Forbidden"):
                dbt_cloud_job.trigger()


class TestDbtCloudJobRunAsyncDispatch:
    """Verify DbtCloudJobRun sync/async dispatch and internal async delegation."""

    def test_job_run_methods_sync_context_return_values(self, dbt_cloud_job_run):
        with respx.mock(using="httpx") as respx_mock:
            respx_mock.route(host="127.0.0.1").pass_through()
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/runs/20000/",
                headers=HEADERS,
            ).mock(
                return_value=Response(
                    200,
                    json={
                        "data": {
                            "id": 20000,
                            "status": 10,
                            "run_steps": [],
                        }
                    },
                )
            )
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/runs/20000/artifacts/",
                headers=HEADERS,
            ).mock(return_value=Response(200, json={"data": ["manifest.json"]}))
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/runs/20000/artifacts/manifest.json",
                headers=HEADERS,
            ).mock(return_value=Response(200, json={"nodes": {}}))
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/jobs/10000/",
                headers=HEADERS,
            ).mock(
                return_value=Response(
                    200,
                    json={
                        "data": {
                            "id": 10000,
                            "generate_docs": False,
                            "generate_sources": False,
                        }
                    },
                )
            )

            @flow
            def sync_flow():
                run_data = dbt_cloud_job_run.get_run()
                assert not isinstance(run_data, Coroutine)

                status = dbt_cloud_job_run.get_status_code()
                assert not isinstance(status, Coroutine)

                waited = dbt_cloud_job_run.wait_for_completion()
                assert not isinstance(waited, Coroutine)

                result = dbt_cloud_job_run.fetch_result()
                assert not isinstance(result, Coroutine)

                artifact = dbt_cloud_job_run.get_run_artifacts("manifest.json")
                assert not isinstance(artifact, Coroutine)

                retried = dbt_cloud_job_run.retry_failed_steps()
                assert not isinstance(retried, Coroutine)

                return run_data, status, result, artifact, retried

            run_data, status, result, artifact, retried = sync_flow()
            assert run_data["id"] == 20000
            assert status == 10
            assert result["artifact_paths"] == ["manifest.json"]
            assert artifact == {"nodes": {}}
            assert retried["id"] == 20000

    async def test_sync_flow_called_from_async_context_returns_value(
        self, dbt_cloud_job_run
    ):
        with respx.mock(using="httpx") as respx_mock:
            respx_mock.route(host="127.0.0.1").pass_through()
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/runs/20000/",
                headers=HEADERS,
            ).mock(
                return_value=Response(200, json={"data": {"id": 20000, "status": 10}})
            )

            @flow
            def sync_flow():
                status = dbt_cloud_job_run.get_status_code()
                assert not isinstance(status, Coroutine)
                return status

            assert sync_flow() == 10

    async def test_async_methods_delegate_to_explicit_async_siblings(
        self, dbt_cloud_job, dbt_cloud_job_run
    ):
        with patch.object(
            DbtCloudJobRun,
            "aget_run",
            new_callable=AsyncMock,
            return_value={"id": 20000, "status": 10, "run_steps": []},
        ) as mock_aget_run:
            assert await dbt_cloud_job_run.aget_status_code() == 10
            mock_aget_run.assert_awaited_once()

        with patch.object(
            DbtCloudJobRun, "aget_status_code", new_callable=AsyncMock, return_value=10
        ) as mock_aget_status:
            await dbt_cloud_job_run.await_for_completion()
            mock_aget_status.assert_awaited_once()

        with (
            patch.object(
                DbtCloudJob,
                "aget_job",
                new_callable=AsyncMock,
                return_value={
                    "id": 10000,
                    "generate_docs": False,
                    "generate_sources": False,
                },
            ) as mock_aget_job,
            patch.object(
                DbtCloudJobRun,
                "aget_run",
                new_callable=AsyncMock,
                return_value={
                    "id": 20000,
                    "status": 20,
                    "run_steps": [
                        {
                            "index": 4,
                            "name": "Invoke dbt with `dbt run`",
                            "status_humanized": "Error",
                        }
                    ],
                },
            ) as mock_aget_run,
            patch.object(
                DbtCloudJobRun,
                "aget_run_artifacts",
                new_callable=AsyncMock,
                return_value={
                    "results": [
                        {
                            "status": "fail",
                            "unique_id": "model.jaffle_shop.orders",
                        }
                    ]
                },
            ) as mock_aget_artifacts,
            patch.object(
                DbtCloudJob,
                "atrigger",
                new_callable=AsyncMock,
                return_value=DbtCloudJobRun(run_id=20001, dbt_cloud_job=dbt_cloud_job),
            ) as mock_atrigger,
        ):
            retried = await dbt_cloud_job_run.aretry_failed_steps()
            assert retried.run_id == 20001
            mock_aget_job.assert_awaited_once()
            mock_aget_run.assert_awaited_once()
            mock_aget_artifacts.assert_awaited_once_with("run_results.json", 4)
            mock_atrigger.assert_awaited_once()

    def test_sync_run_error_propagates(self, dbt_cloud_job_run):
        with respx.mock(using="httpx") as respx_mock:
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/runs/20000/",
                headers=HEADERS,
            ).mock(
                return_value=Response(
                    404, json={"status": {"user_message": "Run missing"}}
                )
            )

            with pytest.raises(DbtCloudGetRunFailed, match="Run missing"):
                dbt_cloud_job_run.get_run()

    def test_aio_alias_executes_explicit_async_method(self, dbt_cloud_job_run):
        with respx.mock(using="httpx") as respx_mock:
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/runs/20000/",
                headers=HEADERS,
            ).mock(
                return_value=Response(200, json={"data": {"id": 20000, "status": 10}})
            )

            coro = dbt_cloud_job_run.get_run.aio(dbt_cloud_job_run)
            assert isinstance(coro, Coroutine)
            assert asyncio.run(coro)["id"] == 20000

    async def test_run_dbt_cloud_job_flow_works_via_aio(self, dbt_cloud_job):
        with respx.mock(using="httpx") as respx_mock:
            respx_mock.route(host="127.0.0.1").pass_through()
            respx_mock.post(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/jobs/10000/run/",
                headers=HEADERS,
            ).mock(
                return_value=Response(
                    200, json={"data": {"id": 20000, "project_id": 12345}}
                )
            )
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/runs/20000/",
                headers=HEADERS,
            ).mock(
                return_value=Response(200, json={"data": {"id": 20000, "status": 10}})
            )
            respx_mock.get(
                "https://cloud.getdbt.com/api/v2/accounts/123456789/runs/20000/artifacts/",
                headers=HEADERS,
            ).mock(return_value=Response(200, json={"data": ["manifest.json"]}))

            result = await run_dbt_cloud_job(dbt_cloud_job=dbt_cloud_job)
            assert result == {
                "id": 20000,
                "status": 10,
                "artifact_paths": ["manifest.json"],
            }
