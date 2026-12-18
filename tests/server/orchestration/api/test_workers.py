import asyncio
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any, List
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from httpx import AsyncClient, Headers
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.status import (
    WS_1002_PROTOCOL_ERROR,
    WS_1008_POLICY_VIOLATION,
    WS_1011_INTERNAL_ERROR,
)
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import prefect
import prefect.server
import prefect.server.database.orm_models
from prefect._internal.compatibility.starlette import status
from prefect._internal.testing import retry_asserts
from prefect.client.schemas.actions import WorkPoolCreate
from prefect.client.schemas.objects import WorkPool, WorkQueue
from prefect.client.schemas.worker_channel import (
    CLEANUP_DELIVERY_CAPABILITY,
    WORK_POOL_SNAPSHOT_CAPABILITY,
    WORK_POOL_WORKER_CHANNEL_VERSION,
    WORKER_HEARTBEAT_CAPABILITY,
    WorkerChannelCloseReason,
    WorkerReadyFrame,
    WorkPoolSnapshot,
    WorkPoolSnapshotFrame,
)
from prefect.server import models, schemas
from prefect.server.database import provide_database_interface
from prefect.server.events.clients import AssertingEventsClient
from prefect.server.schemas.core import WorkPoolStorageConfiguration
from prefect.server.schemas.statuses import DeploymentStatus, WorkQueueStatus
from prefect.server.utilities import worker_channel as worker_channel_utils
from prefect.settings import PREFECT_SERVER_API_AUTH_STRING, temporary_settings
from prefect.utilities.pydantic import parse_obj_as

pytestmark = pytest.mark.clear_db

RESERVED_POOL_NAMES = [
    "Prefect",
    "Prefect Pool",
    "PrefectPool",
    "Prefect-Pool",
    "prefect",
    "prefect pool",
    "prefectpool",
    "prefect-pool",
]


@pytest.fixture(autouse=True)
def patch_events_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "prefect.server.models.work_queues.PrefectServerEventsClient",
        AssertingEventsClient,
    )
    monkeypatch.setattr(
        "prefect.server.models.workers.PrefectServerEventsClient",
        AssertingEventsClient,
    )


@pytest.fixture
async def invalid_work_pool(session):
    work_pool = await models.workers.create_work_pool(
        session=session,
        work_pool=schemas.actions.WorkPoolCreate.model_construct(
            _fields_set=schemas.actions.WorkPoolCreate.model_fields_set,
            name="wp-1",
            type="invalid",
            description="I have an invalid base job template!",
            base_job_template={
                "job_configuration": {
                    "thing_one": "{{ expected_variable_1 }}",
                    "thing_two": "{{ expected_variable_2 }}",
                },
                "variables": {
                    "properties": {
                        "not_expected_variable_1": {},
                        "expected_variable_2": {},
                    },
                    "required": [],
                },
            },
        ),
    )
    await session.commit()
    return work_pool


def assert_status_events(resource_name: str, events: List[str]):
    # Status assertions only care about status transitions; lifecycle
    # created/updated/deleted events (e.g. from creating the work pool and its
    # default queue) are emitted separately and are not counted here.
    found_events = [
        event
        for item in AssertingEventsClient.all
        for event in item.events
        if not event.event.endswith((".created", ".updated", ".deleted"))
    ]
    assert len(events) == len(found_events)

    for i, event in enumerate(events):
        assert event == found_events[i].event
        assert found_events[i].resource.name == resource_name


@pytest.fixture
def commit_after_work_pool_read(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[threading.Thread]]:
    """Have another connection commit a write right after each work pool read.

    A deferred SQLite transaction that reads and then writes fails with
    "database is locked" (`SQLITE_BUSY_SNAPSHOT`) if another connection commits
    in between. A transaction started with `BEGIN IMMEDIATE` makes the other
    writer wait until it commits instead.
    """
    db = provide_database_interface()
    if db.dialect.name != "sqlite":
        pytest.skip("Covers SQLite write-lock upgrade behavior")

    database = sa.engine.make_url(db.database_config.connection_url).database
    assert database is not None
    original_read_work_pool_by_name = models.workers.read_work_pool_by_name
    writers: list[threading.Thread] = []

    def commit_write(work_pool_name: str, settled: threading.Event) -> None:
        # With no busy timeout, `BEGIN IMMEDIATE` either commits right away or
        # fails because the heartbeat transaction already holds the write lock.
        connection = sqlite3.connect(database, timeout=0, isolation_level=None)
        try:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError:
                settled.set()
                connection.execute("PRAGMA busy_timeout = 60000")
                connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE work_pool SET description = ? WHERE name = ?",
                (str(uuid.uuid4()), work_pool_name),
            )
            connection.execute("COMMIT")
        finally:
            settled.set()
            connection.close()

    async def read_then_commit_elsewhere(*args, **kwargs):
        work_pool = await original_read_work_pool_by_name(*args, **kwargs)
        settled = threading.Event()
        writer = threading.Thread(
            target=commit_write, args=(kwargs["work_pool_name"], settled)
        )
        writers.append(writer)
        writer.start()
        assert await asyncio.to_thread(settled.wait, 60)
        return work_pool

    monkeypatch.setattr(
        models.workers, "read_work_pool_by_name", read_then_commit_elsewhere
    )
    yield writers
    for writer in writers:
        writer.join(timeout=60)
        assert not writer.is_alive()


def _worker_channel_frame(frame_type: str, payload: dict) -> dict:
    return {
        "type": frame_type,
        "id": str(uuid.uuid4()),
        "sent_at": datetime.now(timezone.utc).isoformat(),
        "payload": payload,
    }


def _worker_hello_payload(**overrides) -> dict:
    payload = {
        "consumer_id": str(uuid.uuid4()),
        "worker_name": "test-worker",
        "worker_type": "process",
        "heartbeat_interval_seconds": 30,
        "supported_channel_versions": [WORK_POOL_WORKER_CHANNEL_VERSION],
        "requested_capabilities": [
            WORKER_HEARTBEAT_CAPABILITY,
            WORK_POOL_SNAPSHOT_CAPABILITY,
        ],
        "work_queue_names": [],
        "handled_cleanup_kinds": [],
        "max_cleanup_concurrency": 0,
        "create_pool_if_not_found": False,
        "default_base_job_template": {},
        "worker_metadata": None,
    }
    payload.update(overrides)
    return payload


def _worker_hello_frame(**payload_overrides) -> dict:
    return _worker_channel_frame(
        "worker.hello.v1", _worker_hello_payload(**payload_overrides)
    )


def _worker_heartbeat_frame(
    consumer_id: str,
    worker_name: str = "test-worker",
    heartbeat_interval_seconds: int = 30,
) -> dict:
    return _worker_channel_frame(
        "worker.heartbeat.v1",
        {
            "consumer_id": consumer_id,
            "worker_name": worker_name,
            "heartbeat_interval_seconds": heartbeat_interval_seconds,
        },
    )


def _valid_base_job_template(default: list[str] | None = None) -> dict:
    return {
        "job_configuration": {
            "command": "{{ command }}",
        },
        "variables": {
            "properties": {
                "command": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": default or ["echo", "hello"],
                }
            },
            "required": [],
        },
    }


def _authenticate_worker_channel(websocket) -> None:
    websocket.send_json({"type": "auth", "token": None})
    assert websocket.receive_json() == {"type": "auth_success"}


def _connect_worker_channel(
    test_client: TestClient,
    work_pool_name: str,
    *,
    subprotocols: tuple[str, ...] | None = ("prefect",),
    headers: Headers | None = None,
):
    return test_client.websocket_connect(
        f"/api/work_pools/{work_pool_name}/workers/connect",
        subprotocols=subprotocols,
        headers=headers if headers is not None else {},
    )


class TestCreateWorkPool:
    async def test_create_work_pool(self, session, client):
        response = await client.post(
            "/work_pools/",
            json=dict(
                name="Pool 1",
                type="test",
            ),
        )
        assert response.status_code == status.HTTP_201_CREATED, response.text
        result = parse_obj_as(WorkPool, response.json())
        assert result.name == "Pool 1"
        assert result.is_paused is False
        assert result.concurrency_limit is None
        assert result.base_job_template == {}

        model = await models.workers.read_work_pool(
            session=session, work_pool_id=result.id
        )
        assert model
        assert model.name == "Pool 1"
        assert model.storage_configuration == WorkPoolStorageConfiguration()

        assert_status_events("Pool 1", ["prefect.work-pool.not-ready"])

    async def test_create_work_pool_with_storage_configuration(self, client):
        bundle_upload_step = {
            "prefect_aws.experimental.bundles.upload": {
                "requires": "prefect-aws",
                "bucket": "MY_BUCKET_NAME",
                "aws_credentials_block_name": "MY_CREDS_BLOCK_NAME",
            },
        }
        bundle_execution_step = {
            "prefect_aws.experimental.bundles.execute": {
                "requires": "prefect-aws",
                "bucket": "MY_BUCKET_NAME",
                "aws_credentials_block_name": "MY_CREDS_BLOCK_NAME",
            },
        }
        default_result_storage_block_id = uuid.uuid4()
        data = schemas.actions.WorkPoolCreate(
            name="olympic",
            type="kubernetes",
            storage_configuration=schemas.core.WorkPoolStorageConfiguration(
                bundle_upload_step=bundle_upload_step,
                bundle_execution_step=bundle_execution_step,
                default_result_storage_block_id=default_result_storage_block_id,
            ),
        ).model_dump(mode="json")
        response = await client.post(
            "/work_pools/",
            json=data,
        )
        assert response.status_code == 201
        assert response.json()["storage_configuration"] == {
            "bundle_upload_step": bundle_upload_step,
            "bundle_execution_step": bundle_execution_step,
            "default_result_storage_block_id": str(default_result_storage_block_id),
        }

    async def test_create_work_pool_with_invalid_storage_configuration_key(
        self,
        client,
    ):
        response = await client.post(
            "/work_pools/",
            json={"storage_configuration": {"invalid_key": "invalid_value"}},
        )
        assert response.status_code == 422

    async def test_create_work_pool_with_options(self, client):
        response = await client.post(
            "/work_pools/",
            json=dict(name="Pool 1", type="test", is_paused=True, concurrency_limit=5),
        )
        assert response.status_code == status.HTTP_201_CREATED, response.text
        result = parse_obj_as(WorkPool, response.json())
        assert result.name == "Pool 1"
        assert result.is_paused is True
        assert result.concurrency_limit == 5

    async def test_create_work_pool_with_template(self, client):
        base_job_template = {
            "job_configuration": {
                "command": "{{ command }}",
            },
            "variables": {
                "properties": {
                    "command": {
                        "type": "array",
                        "title": "Command",
                        "items": {"type": "string"},
                        "default": ["echo", "hello"],
                    }
                },
                "required": [],
            },
        }

        response = await client.post(
            "/work_pools/",
            json=dict(name="Pool 1", type="test", base_job_template=base_job_template),
        )
        assert response.status_code == status.HTTP_201_CREATED, response.text
        result = parse_obj_as(WorkPool, response.json())
        assert result.base_job_template == base_job_template

    async def test_create_duplicate_work_pool(self, client, work_pool):
        response = await client.post(
            "/work_pools/",
            json=dict(name=work_pool.name, type="PROCESS"),
        )
        assert response.status_code == status.HTTP_409_CONFLICT, response.text

    @pytest.mark.parametrize("name", ["", "hi/there", "hi%there"])
    async def test_create_work_pool_with_invalid_name(self, client, name):
        response = await client.post("/work_pools/", json=dict(name=name))
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )

    @pytest.mark.parametrize("name", [None, {}, ["a"], 1])
    async def test_create_work_pool_with_non_string_name_returns_422(
        self, client: AsyncClient, name: Any
    ):
        response = await client.post("/work_pools/", json=dict(name=name))
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )

    @pytest.mark.parametrize("name", ["''", " ", "' ' "])
    async def test_create_work_pool_with_emptyish_name(self, client, name):
        response = await client.post("/work_pools/", json=dict(name=name))
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )
        assert "name cannot be an empty string" in response.content.decode()

    @pytest.mark.parametrize("type", ["PROCESS", "K8S", "AGENT"])
    async def test_create_typed_work_pool(self, session, client, type):
        response = await client.post(
            "/work_pools/", json=dict(name="Pool 1", type=type)
        )
        assert response.status_code == status.HTTP_201_CREATED, response.text
        result = parse_obj_as(WorkPool, response.json())
        assert result.type == type

    @pytest.mark.parametrize("name", RESERVED_POOL_NAMES)
    async def test_create_reserved_pool_fails(self, session, client, name):
        response = await client.post("/work_pools/", json=dict(name=name))
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.text
        assert "reserved for internal use" in response.json()["detail"]

    async def test_create_work_pool_template_validation_missing_keys(self, client):
        response = await client.post(
            "/work_pools/",
            json=dict(name="Pool 1", base_job_template={"foo": "bar", "x": ["y"]}),
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )
        assert (
            "The `base_job_template` must contain both a `job_configuration` key and a"
            " `variables` key." in response.json()["exception_detail"][0]["msg"]
        )

    async def test_create_work_pool_template_validation_missing_variables(self, client):
        missing_variable_template = {
            "job_configuration": {
                "command": "{{ other_variable }}",
            },
            "variables": {
                "properties": {
                    "command": {
                        "type": "array",
                        "title": "Command",
                        "items": {"type": "string"},
                        "default": ["echo", "hello"],
                    },
                },
                "required": [],
            },
        }
        response = await client.post(
            "/work_pools/",
            json=dict(name="Pool 1", base_job_template=missing_variable_template),
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )
        assert (
            "The variables specified in the job configuration template must be "
            "present as properties in the variables schema. "
            "Your job configuration uses the following undeclared "
            "variable(s): other_variable."
            in response.json()["exception_detail"][0]["msg"]
        )

    async def test_create_work_pool_template_validation_missing_nested_variables(
        self, client
    ):
        missing_variable_template = {
            "job_configuration": {
                "config": {
                    "command": "{{ missing_variable }}",
                }
            },
            "variables": {
                "properties": {
                    "command": {
                        "type": "array",
                        "title": "Command",
                        "items": {"type": "string"},
                        "default": ["echo", "hello"],
                    },
                },
                "required": [],
            },
        }
        response = await client.post(
            "/work_pools/",
            json=dict(name="Pool 1", base_job_template=missing_variable_template),
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )
        assert (
            "The variables specified in the job configuration template must be "
            "present as properties in the variables schema. "
            "Your job configuration uses the following undeclared "
            "variable(s): missing_variable."
            in response.json()["exception_detail"][0]["msg"]
        )

    async def test_create_work_pool_template_validation_missing_block_document(
        self,
        client,
    ):
        missing_block_doc_ref_template = {
            "job_configuration": {
                "block": "{{ block_string }}",
            },
            "variables": {
                "properties": {
                    "block_string": {
                        "type": "string",
                        "title": "Block String",
                        "default": {"$ref": {"block_document_id": "non-existing"}},
                    },
                },
                "required": ["block_string"],
            },
        }
        response = await client.post(
            "/work_pools/",
            json=dict(name="Pool 1", base_job_template=missing_block_doc_ref_template),
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.text
        assert "Block not found" in response.json()["detail"]

    async def test_create_work_pool_template_validation_rejects_block_document_reference_incorrect_type(
        self,
        client,
        block_document,
    ):
        missing_block_doc_ref_template = {
            "job_configuration": {
                "block": "{{ block_string }}",
            },
            "variables": {
                "properties": {
                    "block_string": {
                        "type": "string",
                        "title": "Block String",
                        "default": {
                            "$ref": {"block_document_id": str(block_document.id)}
                        },
                    },
                },
                "required": ["block_string"],
            },
        }
        response = await client.post(
            "/work_pools/",
            json=dict(name="Pool 1", base_job_template=missing_block_doc_ref_template),
        )
        assert (
            "Failure reason: {'foo': 'bar'} is not of type 'string'"
            in response.json()["detail"]
        )
        assert response.status_code == 422, response.text

    async def test_create_work_pool_template_validation_accepts_valid_block_document_reference(
        self,
        client,
        block_document,
    ):
        missing_block_doc_ref_template = {
            "job_configuration": {
                "block": "{{ block_object }}",
            },
            "variables": {
                "properties": {
                    "block_object": {
                        "type": "object",
                        "title": "Block Object",
                        "default": {
                            "$ref": {"block_document_id": str(block_document.id)}
                        },
                    },
                },
                "required": ["block_object"],
            },
        }
        response = await client.post(
            "/work_pools/",
            json=dict(name="Pool 1", base_job_template=missing_block_doc_ref_template),
        )
        assert response.status_code == 201, response.text

    async def test_create_work_pool_with_3_3_7_client_version_does_not_include_default_result_storage_block_id(
        self,
        client: AsyncClient,
    ):
        response = await client.post(
            "/work_pools/",
            headers={"User-Agent": "prefect/3.3.7 (API 0.8.4)"},
            json=schemas.actions.WorkPoolCreate(
                name="test",
                type="kubernetes",
            ).model_dump(mode="json"),
        )
        assert response.status_code == 201
        assert response.json()["storage_configuration"] == {
            "bundle_upload_step": None,
            "bundle_execution_step": None,
        }


class TestDeleteWorkPool:
    async def test_delete_work_pool(self, client, work_pool, session):
        work_pool_id = work_pool.id
        response = await client.delete(f"/work_pools/{work_pool.name}")
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
        assert not await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool_id
        )

    async def test_nonexistent_work_pool(self, client):
        response = await client.delete("/work_pools/does-not-exist")
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.text

    @pytest.mark.parametrize("name", RESERVED_POOL_NAMES)
    async def test_delete_reserved_pool_fails(self, session, client, name):
        assert await models.workers.create_work_pool(
            session=session, work_pool=WorkPoolCreate(name=name)
        )
        await session.commit()

        response = await client.delete(f"/work_pools/{name}")
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.text
        assert "reserved for internal use" in response.json()["detail"]

    async def test_delete_work_pool_waits_for_concurrent_sqlite_write(
        self,
        client: AsyncClient,
        session: AsyncSession,
        work_pool,
        commit_after_work_pool_read: list[threading.Thread],
    ):
        work_pool_id = work_pool.id
        response = await client.delete(f"/work_pools/{work_pool.name}")
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
        assert len(commit_after_work_pool_read) == 1
        assert not await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool_id
        )


class TestUpdateWorkPool:
    async def test_update_work_pool(self, client, session, work_pool):
        AssertingEventsClient.reset()
        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json=dict(is_paused=True, concurrency_limit=5),
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

        session.expunge_all()
        result = await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool.id
        )
        assert result.is_paused is True
        assert result.concurrency_limit == 5

        # Expect both status event and updated event for concurrency_limit
        found_events = [
            event for item in AssertingEventsClient.all for event in item.events
        ]
        assert len(found_events) == 2
        event_types = {event.event for event in found_events}
        assert "prefect.work-pool.paused" in event_types
        assert "prefect.work-pool.updated" in event_types

    async def test_update_work_pool_waits_for_concurrent_sqlite_write(
        self,
        client: AsyncClient,
        session: AsyncSession,
        work_pool,
        commit_after_work_pool_read: list[threading.Thread],
    ):
        updated_template = _valid_base_job_template(["echo", "probe"])
        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json=schemas.actions.WorkPoolUpdate(
                base_job_template=updated_template,
            ).model_dump(mode="json", exclude_unset=True),
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
        assert len(commit_after_work_pool_read) == 1

        session.expunge_all()
        result = await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool.id
        )
        assert result is not None
        assert result.base_job_template == updated_template

    async def test_update_work_pool_propagates_snapshot_publish_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client_without_exceptions: AsyncClient,
        work_pool,
    ) -> None:
        async def fail_publish(
            invalidation: worker_channel_utils.WorkerChannelSnapshotInvalidation,
        ) -> None:
            raise RuntimeError("broker unavailable")

        monkeypatch.setattr(
            worker_channel_utils,
            "publish_snapshot_invalidation",
            fail_publish,
        )

        response = await client_without_exceptions.patch(
            f"/work_pools/{work_pool.name}",
            json=schemas.actions.WorkPoolUpdate(
                base_job_template=_valid_base_job_template(["echo", "updated"])
            ).model_dump(mode="json", exclude_unset=True),
        )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

    async def test_update_work_pool_storage_configuration(self, client, work_pool):
        bundle_upload_step = {
            "prefect_aws.experimental.bundles.upload": {
                "requires": "prefect-aws",
                "bucket": "MY_BUCKET_NAME",
                "aws_credentials_block_name": "MY_CREDS_BLOCK_NAME",
            },
        }
        bundle_execution_step = {
            "prefect_aws.experimental.bundles.execute": {
                "requires": "prefect-aws",
                "bucket": "MY_BUCKET_NAME",
                "aws_credentials_block_name": "MY_CREDS_BLOCK_NAME",
            },
        }
        default_result_storage_block_id = uuid.uuid4()
        response = await client.get(f"/work_pools/{work_pool.name}")
        assert response.status_code == 200
        assert response.json()["storage_configuration"] == {
            "bundle_upload_step": None,
            "bundle_execution_step": None,
            "default_result_storage_block_id": None,
        }

        new_data = schemas.actions.WorkPoolUpdate(
            storage_configuration=schemas.core.WorkPoolStorageConfiguration(
                bundle_upload_step=bundle_upload_step,
                bundle_execution_step=bundle_execution_step,
                default_result_storage_block_id=default_result_storage_block_id,
            ),
        ).model_dump(mode="json", exclude_unset=True)
        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json=new_data,
        )
        assert response.status_code == 204
        work_pool_response = await client.get(f"/work_pools/{work_pool.name}")
        assert work_pool_response.json()["storage_configuration"] == {
            "bundle_upload_step": bundle_upload_step,
            "bundle_execution_step": bundle_execution_step,
            "default_result_storage_block_id": str(default_result_storage_block_id),
        }

    async def test_update_work_pool_storage_configuration_with_invalid_key(
        self,
        client,
        work_pool,
    ):
        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json={"storage_configuration": {"invalid_key": "invalid_value"}},
        )
        assert response.status_code == 422
        work_pool_response = await client.get(f"/work_pools/{work_pool.name}")
        assert work_pool_response.json()["storage_configuration"] == {
            "bundle_upload_step": None,
            "bundle_execution_step": None,
            "default_result_storage_block_id": None,
        }

    async def test_clear_work_pool_storage_configuration(
        self,
        client,
    ):
        bundle_upload_step = {
            "prefect_aws.experimental.bundles.upload": {
                "requires": "prefect-aws",
                "bucket": "MY_BUCKET_NAME",
                "aws_credentials_block_name": "MY_CREDS_BLOCK_NAME",
            },
        }
        bundle_execution_step = {
            "prefect_aws.experimental.bundles.execute": {
                "requires": "prefect-aws",
                "bucket": "MY_BUCKET_NAME",
                "aws_credentials_block_name": "MY_CREDS_BLOCK_NAME",
            },
        }
        default_result_storage_block_id = uuid.uuid4()
        create_response = await client.post(
            "/work_pools/",
            json={
                "name": "olympic",
                "type": "kubernetes",
                "storage_configuration": {
                    "bundle_upload_step": bundle_upload_step,
                    "bundle_execution_step": bundle_execution_step,
                    "default_result_storage_block_id": str(
                        default_result_storage_block_id
                    ),
                },
            },
        )
        assert create_response.status_code == 201
        assert create_response.json()["storage_configuration"] == {
            "bundle_upload_step": bundle_upload_step,
            "bundle_execution_step": bundle_execution_step,
            "default_result_storage_block_id": str(default_result_storage_block_id),
        }
        response = await client.patch(
            "/work_pools/olympic",
            json={"storage_configuration": {}},
        )
        assert response.status_code == 204
        work_pool_response = await client.get("/work_pools/olympic")
        assert work_pool_response.json()["storage_configuration"] == {
            "bundle_upload_step": None,
            "bundle_execution_step": None,
            "default_result_storage_block_id": None,
        }

    async def test_work_pool_storage_configuration_not_cleared_on_unrelated_update(
        self, client
    ):
        bundle_upload_step = {
            "prefect_aws.experimental.bundles.upload": {
                "requires": "prefect-aws",
                "bucket": "MY_BUCKET_NAME",
                "aws_credentials_block_name": "MY_CREDS_BLOCK_NAME",
            },
        }
        bundle_execution_step = {
            "prefect_aws.experimental.bundles.execute": {
                "requires": "prefect-aws",
                "bucket": "MY_BUCKET_NAME",
                "aws_credentials_block_name": "MY_CREDS_BLOCK_NAME",
            },
        }
        default_result_storage_block_id = uuid.uuid4()
        await client.post(
            "/work_pools/",
            json={
                "name": "olympic",
                "type": "kubernetes",
                "storage_configuration": {
                    "bundle_upload_step": bundle_upload_step,
                    "bundle_execution_step": bundle_execution_step,
                    "default_result_storage_block_id": str(
                        default_result_storage_block_id
                    ),
                },
            },
        )
        response = await client.patch(
            "/work_pools/olympic",
            json={"description": "literally the newest"},
        )
        assert response.status_code == 204
        work_pool_response = await client.get("/work_pools/olympic")
        assert work_pool_response.json()["storage_configuration"] == {
            "bundle_upload_step": bundle_upload_step,
            "bundle_execution_step": bundle_execution_step,
            "default_result_storage_block_id": str(default_result_storage_block_id),
        }

    async def test_update_work_pool_with_no_workers(self, client, work_pool):
        assert work_pool.is_paused is False
        assert work_pool.status == schemas.statuses.WorkPoolStatus.NOT_READY.value

        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json=schemas.actions.WorkPoolUpdate(is_paused=True).model_dump(
                mode="json", exclude_unset=True
            ),
        )

        assert response.status_code == 204, response.text

        response = await client.get(f"/work_pools/{work_pool.name}")

        assert response.json()["is_paused"] is True
        assert response.json()["status"] == schemas.statuses.WorkPoolStatus.PAUSED.value

        # Unpause the work pool
        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json=schemas.actions.WorkPoolUpdate(is_paused=False).model_dump(
                mode="json", exclude_unset=True
            ),
        )
        assert response.status_code == 204, response.text

        response = await client.get(f"/work_pools/{work_pool.name}")

        assert response.json()["is_paused"] is False
        assert (
            response.json()["status"] == schemas.statuses.WorkPoolStatus.NOT_READY.value
        )

        assert_status_events(
            work_pool.name, ["prefect.work-pool.paused", "prefect.work-pool.not-ready"]
        )

    async def test_unpause_work_pool_with_online_workers(self, client, work_pool):
        # Heartbeat a worker to make the work pool ready
        heartbeat_response = await client.post(
            f"/work_pools/{work_pool.name}/workers/heartbeat",
            json=dict(name="test-worker"),
        )
        assert heartbeat_response.status_code == status.HTTP_204_NO_CONTENT

        work_pool_response = await client.get(f"/work_pools/{work_pool.name}")
        assert work_pool_response.status_code == status.HTTP_200_OK
        assert (
            work_pool_response.json()["status"]
            == schemas.statuses.WorkPoolStatus.READY.value
        )

        # Pause the work pool
        pause_response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json=schemas.actions.WorkPoolUpdate(is_paused=True).model_dump(
                mode="json", exclude_unset=True
            ),
        )
        assert pause_response.status_code == 204

        work_pool_response = await client.get(f"/work_pools/{work_pool.name}")

        assert work_pool_response.json()["is_paused"] is True
        assert (
            work_pool_response.json()["status"]
            == schemas.statuses.WorkPoolStatus.PAUSED.value
        )

        # Unpause the work pool
        unpause_response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json=schemas.actions.WorkPoolUpdate(is_paused=False).model_dump(
                mode="json", exclude_unset=True
            ),
        )
        assert unpause_response.status_code == 204

        work_pool_response = await client.get(f"/work_pools/{work_pool.name}")

        assert work_pool_response.json()["is_paused"] is False
        assert (
            work_pool_response.json()["status"]
            == schemas.statuses.WorkPoolStatus.READY.value
        )

        assert_status_events(
            work_pool.name,
            [
                "prefect.work-pool.ready",
                "prefect.work-pool.paused",
                "prefect.work-pool.ready",
            ],
        )

    async def test_update_work_pool_zero_concurrency(
        self, client, session, work_pool, db
    ):
        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json=dict(concurrency_limit=0),
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

        async with db.session_context() as session:
            result = await models.workers.read_work_pool(
                session=session, work_pool_id=work_pool.id
            )
        assert result.concurrency_limit == 0

    async def test_update_work_pool_invalid_concurrency(
        self, client, session, work_pool
    ):
        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json=dict(concurrency_limit=-5),
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )

        session.expunge_all()
        result = await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool.id
        )
        assert result.concurrency_limit is None

    @pytest.mark.parametrize("name", RESERVED_POOL_NAMES)
    async def test_update_reserved_pool(self, session, client, name):
        assert await models.workers.create_work_pool(
            session=session, work_pool=WorkPoolCreate(name=name)
        )
        await session.commit()

        # fails if we try to update the description
        response = await client.patch(
            f"/work_pools/{name}",
            json=dict(description=name, is_paused=True, concurrency_limit=5),
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.text
        assert "reserved for internal use" in response.json()["detail"]

        # succeeds if just pause and concurrency
        response = await client.patch(
            f"/work_pools/{name}",
            json=dict(is_paused=True, concurrency_limit=5),
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

    async def test_update_work_pool_template(self, session, client):
        name = "Pool 1"

        base_job_template = {
            "job_configuration": {
                "command": "{{ command }}",
            },
            "variables": {
                "properties": {
                    "command": {
                        "type": "array",
                        "title": "Command",
                        "items": {"type": "string"},
                        "default": ["echo", "hello"],
                    },
                },
                "required": [],
            },
        }
        pool = await models.workers.create_work_pool(
            session=session,
            work_pool=WorkPoolCreate(name=name, base_job_template=base_job_template),
        )
        await session.commit()

        base_job_template["variables"]["properties"]["command"]["default"] = ["woof!"]
        response = await client.patch(
            f"/work_pools/{name}",
            json=dict(base_job_template=base_job_template),
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

        session.expunge_all()
        result = await models.workers.read_work_pool(
            session=session, work_pool_id=pool.id
        )
        assert result.base_job_template["variables"]["properties"]["command"][
            "default"
        ] == ["woof!"]

    async def test_update_work_pool_template_validation_missing_keys(
        self, client, session
    ):
        name = "Pool 1"

        await models.workers.create_work_pool(
            session=session,
            work_pool=WorkPoolCreate(name=name),
        )
        await session.commit()

        session.expunge_all()

        response = await client.patch(
            f"/work_pools/{name}",
            json=dict(name=name, base_job_template={"foo": "bar", "x": ["y"]}),
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )
        assert (
            "The `base_job_template` must contain both a `job_configuration` key and a"
            " `variables` key." in response.json()["exception_detail"][0]["msg"]
        )

    async def test_update_work_pool_template_validation_missing_variables(
        self, client, session
    ):
        name = "Pool 1"
        missing_variable_template = {
            "job_configuration": {
                "command": "{{ other_variable }}",
            },
            "variables": {
                "properties": {
                    "command": {
                        "type": "array",
                        "title": "Command",
                        "items": {"type": "string"},
                        "default": ["echo", "hello"],
                    },
                },
                "required": [],
            },
        }
        await models.workers.create_work_pool(
            session=session,
            work_pool=WorkPoolCreate(name=name),
        )
        await session.commit()

        session.expunge_all()

        response = await client.patch(
            f"/work_pools/{name}",
            json=dict(name=name, base_job_template=missing_variable_template),
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )
        assert (
            "The variables specified in the job configuration template must be "
            "present as properties in the variables schema. "
            "Your job configuration uses the following undeclared "
            "variable(s): other_variable."
            in response.json()["exception_detail"][0]["msg"]
        )

    async def test_update_work_pool_template_validation_missing_nested_variables(
        self, client, session
    ):
        name = "Pool 1"
        missing_variable_template = {
            "job_configuration": {
                "config": {
                    "command": "{{ missing_variable }}",
                }
            },
            "variables": {
                "properties": {
                    "command": {
                        "type": "array",
                        "title": "Command",
                        "items": {"type": "string"},
                        "default": ["echo", "hello"],
                    },
                },
                "required": [],
            },
        }

        await models.workers.create_work_pool(
            session=session,
            work_pool=WorkPoolCreate(name=name),
        )
        await session.commit()

        session.expunge_all()

        response = await client.patch(
            f"/work_pools/{name}",
            json=dict(name="Pool 1", base_job_template=missing_variable_template),
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )
        assert (
            "The variables specified in the job configuration template must be "
            "present as properties in the variables schema. "
            "Your job configuration uses the following undeclared "
            "variable(s): missing_variable."
            in response.json()["exception_detail"][0]["msg"]
        )


class TestReadWorkPool:
    async def test_read_work_pool(self, client, work_pool):
        response = await client.get(f"/work_pools/{work_pool.name}")
        assert response.status_code == status.HTTP_200_OK, response.text
        result = parse_obj_as(WorkPool, response.json())
        assert result.name == work_pool.name
        assert result.id == work_pool.id
        assert result.status == schemas.statuses.WorkPoolStatus.NOT_READY.value

    async def test_read_invalid_config(self, client):
        response = await client.get("/work_pools/does-not-exist")
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.text

    async def test_read_work_pool_that_fails_validation(
        self,
        client,
        invalid_work_pool,
    ):
        response = await client.get(f"/work_pools/{invalid_work_pool.name}")
        assert response.status_code == 200, response.text
        assert response.json()["id"] == str(invalid_work_pool.id)
        assert response.json()["name"] == "wp-1"

    async def test_read_work_pool_with_3_3_7_client_version_does_not_include_default_result_storage_block_id(
        self, client: AsyncClient, work_pool: WorkPool
    ):
        response = await client.get(
            f"/work_pools/{work_pool.name}",
            headers={"User-Agent": "prefect/3.3.7 (API 0.8.4)"},
        )
        assert response.status_code == 200
        assert response.json()["storage_configuration"] == {
            "bundle_upload_step": None,
            "bundle_execution_step": None,
        }


class TestWorkPoolActiveSlots:
    async def test_create_with_limit_returns_zero(self, client):
        response = await client.post(
            "/work_pools/",
            json=dict(name="limited-pool", type="test", concurrency_limit=5),
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["active_slots"] == 0

    async def test_create_without_limit_returns_none(self, client):
        response = await client.post(
            "/work_pools/",
            json=dict(name="unlimited-pool", type="test"),
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["active_slots"] is None

    async def test_active_slots_none_when_no_concurrency_limit(self, client, work_pool):
        response = await client.get(f"/work_pools/{work_pool.name}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["active_slots"] is None

    async def test_active_slots_populated_when_concurrency_limit_set(
        self, client, session, work_pool, flow
    ):
        await models.workers.update_work_pool(
            session=session,
            work_pool_id=work_pool.id,
            work_pool=schemas.actions.WorkPoolUpdate(concurrency_limit=10),
            emit_status_change=None,
        )
        wq = await models.workers.create_work_queue(
            session=session,
            work_pool_id=work_pool.id,
            work_queue=schemas.actions.WorkQueueCreate(name="q1"),
        )
        await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id, state=schemas.states.Running(), work_queue_id=wq.id
            ),
        )
        await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id, state=schemas.states.Pending(), work_queue_id=wq.id
            ),
        )
        await session.commit()

        response = await client.get(f"/work_pools/{work_pool.name}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["active_slots"] == 2

    async def test_active_slots_in_filter_response(
        self, client, session, work_pool, flow
    ):
        await models.workers.update_work_pool(
            session=session,
            work_pool_id=work_pool.id,
            work_pool=schemas.actions.WorkPoolUpdate(concurrency_limit=5),
            emit_status_change=None,
        )
        wq = await models.workers.create_work_queue(
            session=session,
            work_pool_id=work_pool.id,
            work_queue=schemas.actions.WorkQueueCreate(name="q1"),
        )
        await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id, state=schemas.states.Running(), work_queue_id=wq.id
            ),
        )
        await session.commit()

        response = await client.post("/work_pools/filter")
        assert response.status_code == status.HTTP_200_OK
        pools = response.json()
        matching = [p for p in pools if p["id"] == str(work_pool.id)]
        assert len(matching) == 1
        assert matching[0]["active_slots"] == 1


class TestWorkQueueActiveSlots:
    async def test_create_with_limit_returns_zero(self, client, work_pool):
        response = await client.post(
            f"/work_pools/{work_pool.name}/queues",
            json=dict(name="limited-q", concurrency_limit=5),
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["active_slots"] == 0

    async def test_create_without_limit_returns_none(self, client, work_pool):
        response = await client.post(
            f"/work_pools/{work_pool.name}/queues",
            json=dict(name="unlimited-q"),
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["active_slots"] is None

    async def test_active_slots_none_when_no_concurrency_limit(
        self, client, session, work_pool
    ):
        wq = await models.workers.create_work_queue(
            session=session,
            work_pool_id=work_pool.id,
            work_queue=schemas.actions.WorkQueueCreate(name="q1"),
        )
        await session.commit()

        response = await client.get(f"/work_pools/{work_pool.name}/queues/{wq.name}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["active_slots"] is None

    async def test_active_slots_populated_when_concurrency_limit_set(
        self, client, session, work_pool, flow
    ):
        wq = await models.workers.create_work_queue(
            session=session,
            work_pool_id=work_pool.id,
            work_queue=schemas.actions.WorkQueueCreate(name="q1", concurrency_limit=10),
        )
        await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id, state=schemas.states.Running(), work_queue_id=wq.id
            ),
        )
        await session.commit()

        response = await client.get(f"/work_pools/{work_pool.name}/queues/{wq.name}")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["active_slots"] == 1

    async def test_active_slots_in_filter_response(
        self, client, session, work_pool, flow
    ):
        wq = await models.workers.create_work_queue(
            session=session,
            work_pool_id=work_pool.id,
            work_queue=schemas.actions.WorkQueueCreate(name="q1", concurrency_limit=5),
        )
        await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id, state=schemas.states.Running(), work_queue_id=wq.id
            ),
        )
        await session.commit()

        response = await client.post(f"/work_pools/{work_pool.name}/queues/filter")
        assert response.status_code == status.HTTP_200_OK
        queues = response.json()
        matching = [q for q in queues if q["id"] == str(wq.id)]
        assert len(matching) == 1
        assert matching[0]["active_slots"] == 1


class TestReadWorkPools:
    @pytest.fixture(autouse=True)
    async def create_work_pools(self, client):
        for name in ["C", "B", "A"]:
            await client.post("/work_pools/", json=dict(name=name, type="test"))

    async def test_read_work_pools(self, client, session):
        response = await client.post("/work_pools/filter")
        assert response.status_code == status.HTTP_200_OK, response.text
        result = parse_obj_as(List[WorkPool], response.json())
        assert [r.name for r in result] == ["A", "B", "C"]

    async def test_read_work_pools_with_limit(self, client, session):
        response = await client.post("/work_pools/filter", json=dict(limit=2))
        assert response.status_code == status.HTTP_200_OK, response.text
        result = parse_obj_as(List[WorkPool], response.json())
        assert [r.name for r in result] == ["A", "B"]

    async def test_read_work_pools_with_offset(self, client, session):
        response = await client.post("/work_pools/filter", json=dict(offset=1))
        assert response.status_code == status.HTTP_200_OK, response.text
        result = parse_obj_as(List[WorkPool], response.json())
        assert [r.name for r in result] == ["B", "C"]

    async def test_read_work_pool_with_work_pool_that_fails_validation(
        self,
        client,
        invalid_work_pool,
    ):
        response = await client.post("/work_pools/filter")
        assert response.status_code == 200, response.text
        assert len(response.json()) == 4

    async def test_read_work_pool_with_3_3_7_client_version_does_not_include_default_result_storage_block_id(
        self,
        client: AsyncClient,
    ):
        response = await client.post(
            "/work_pools/filter",
            headers={"User-Agent": "prefect/3.3.7 (API 0.8.4)"},
        )
        assert response.status_code == 200
        for work_pool in response.json():
            assert work_pool["storage_configuration"] == {
                "bundle_upload_step": None,
                "bundle_execution_step": None,
            }


class TestCountWorkPools:
    @pytest.fixture(autouse=True)
    async def create_work_pools(self, client):
        for name in ["C", "B", "A"]:
            await client.post("/work_pools/", json=dict(name=name, type="test"))

    async def test_count_work_pools(self, client):
        response = await client.post("/work_pools/count")
        assert response.status_code == status.HTTP_200_OK, response.text
        assert response.json() == 3

    async def test_count_work_pools_applies_filter(self, client):
        response = await client.post(
            "/work_pools/count", json={"work_pools": {"name": {"any_": ["A"]}}}
        )
        assert response.status_code == status.HTTP_200_OK, response.text
        assert response.json() == 1


class TestCreateWorkQueue:
    async def test_create_work_queue(self, client, work_pool):
        response = await client.post(
            f"/work_pools/{work_pool.name}/queues",
            json=dict(name="test-queue", description="test queue"),
        )
        assert response.status_code == status.HTTP_201_CREATED, response.text
        result = parse_obj_as(WorkQueue, response.json())
        assert result.name == "test-queue"
        assert result.description == "test queue"
        assert result.work_pool_name == work_pool.name

    async def test_create_work_queue_with_priority(
        self,
        client,
        session,
        work_pool,
    ):
        data = dict(name="my-wpq", priority=99)
        response = await client.post(
            f"work_pools/{work_pool.name}/queues",
            json=data,
        )
        assert response.status_code == 201, response.text
        assert response.json()["priority"] == 99
        work_queue_id = response.json()["id"]

        work_queue = await models.workers.read_work_queue(
            session=session, work_queue_id=work_queue_id
        )
        assert work_queue.priority == 99

    async def test_create_work_queue_with_no_priority_when_low_priority_set(
        self,
        client,
        work_pool,
    ):
        response = await client.post(
            f"work_pools/{work_pool.name}/queues", json=dict(name="wpq-1")
        )
        # priority 2 because the default queue exists
        assert response.json()["priority"] == 2

        response2 = await client.post(
            f"work_pools/{work_pool.name}/queues", json=dict(name="wpq-2")
        )
        assert response2.json()["priority"] == 3

    async def test_create_work_queue_with_no_priority_when_high_priority_set(
        self,
        client,
        session,
        work_pool,
    ):
        response = await client.post(
            f"work_pools/{work_pool.name}/queues", json=dict(name="wpq-1", priority=99)
        )
        assert response.json()["priority"] == 99
        work_queue_id = response.json()["id"]

        response2 = await client.post(
            f"work_pools/{work_pool.name}/queues", json=dict(name="wpq-2")
        )
        assert response2.json()["priority"] == 2

        work_queue = await models.workers.read_work_queue(
            session=session, work_queue_id=work_queue_id
        )
        assert work_queue.priority == 99

    async def test_create_work_queue_with_duplicate_name_reports_work_pool(
        self,
        client: AsyncClient,
        work_pool: prefect.server.database.orm_models.WorkPool,
    ):
        response = await client.post(
            f"/work_pools/{work_pool.name}/queues", json=dict(name="wpq-1")
        )
        assert response.status_code == status.HTTP_201_CREATED, response.text

        response2 = await client.post(
            f"/work_pools/{work_pool.name}/queues", json=dict(name="wpq-1")
        )
        assert response2.status_code == status.HTTP_409_CONFLICT, response2.text
        assert response2.json()["detail"] == (
            "A work queue with this name already exists in work pool"
            f" {work_pool.name!r}."
        )


class TestReadWorkQueue:
    async def test_read_work_queue(self, client, work_pool):
        # Create work pool queue
        create_response = await client.post(
            f"/work_pools/{work_pool.name}/queues",
            json=dict(name="test-queue", description="test queue"),
        )
        assert create_response.status_code == status.HTTP_201_CREATED

        read_response = await client.get(
            f"/work_pools/{work_pool.name}/queues/test-queue"
        )
        assert read_response.status_code == status.HTTP_200_OK
        result = parse_obj_as(WorkQueue, read_response.json())
        assert result.name == "test-queue"
        assert result.description == "test queue"
        assert result.work_pool_name == work_pool.name


class TestUpdateWorkQueue:
    @pytest.fixture
    async def paused_work_queue(self, session: AsyncSession):
        work_queue = await models.work_queues.create_work_queue(
            session=session,
            work_queue=schemas.actions.WorkQueueCreate(
                name="wq-xyz", description="All about my work queue"
            ),
        )
        work_queue.status = WorkQueueStatus.PAUSED
        await session.commit()
        return work_queue

    @pytest.fixture
    async def ready_work_queue(self, session: AsyncSession):
        work_queue = await models.work_queues.create_work_queue(
            session=session,
            work_queue=schemas.actions.WorkQueueCreate(
                name="wq-zzz", description="All about my work queue"
            ),
        )

        work_queue.status = WorkQueueStatus.READY
        await session.commit()
        return work_queue

    async def test_update_work_queue(self, client, work_pool):
        # Create work pool queue
        create_response = await client.post(
            f"/work_pools/{work_pool.name}/queues",
            json=dict(name="test-queue", description="test queue"),
        )
        assert create_response.status_code == status.HTTP_201_CREATED
        create_result = parse_obj_as(WorkQueue, create_response.json())
        assert not create_result.is_paused

        # Update work pool queue
        update_response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/test-queue",
            json=dict(
                name="updated-test-queue",
                description="updated test queue",
                is_paused=True,
            ),
        )
        assert update_response.status_code == status.HTTP_204_NO_CONTENT

        # Read updated work pool queue
        read_response = await client.get(
            f"/work_pools/{work_pool.name}/queues/updated-test-queue"
        )
        assert read_response.status_code == status.HTTP_200_OK
        result = parse_obj_as(WorkQueue, read_response.json())
        assert result.name == "updated-test-queue"
        assert result.description == "updated test queue"
        assert result.is_paused

    async def test_update_work_queue_with_invalid_characters_fails(
        self, client: AsyncClient, work_pool: WorkPool
    ):
        await client.post(
            f"/work_pools/{work_pool.name}/queues", json=dict(name="test-queue")
        )

        update_response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/test-queue",
            json=dict(name="test/queue"),
        )
        assert update_response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

        # the pool's queues can still be listed
        read_response = await client.post(f"/work_pools/{work_pool.name}/queues/filter")
        assert read_response.status_code == status.HTTP_200_OK
        assert "test-queue" in [queue["name"] for queue in read_response.json()]

    async def test_update_work_queue_to_paused(
        self,
        client,
        work_queue_1,
        work_pool,
    ):
        assert work_queue_1.is_paused is False
        assert work_queue_1.concurrency_limit is None
        assert work_queue_1.status == "NOT_READY"

        # Only count events from the update below, not work-pool/queue creation
        AssertingEventsClient.reset()

        new_data = schemas.actions.WorkQueueUpdate(
            is_paused=True, concurrency_limit=3
        ).model_dump(mode="json", exclude_unset=True)
        response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
            json=new_data,
        )

        assert response.status_code == 204, response.text

        response = await client.get(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
        )

        assert response.json()["is_paused"] is True
        assert response.json()["concurrency_limit"] == 3
        assert response.json()["status"] == "PAUSED"

        # Expect both status event and updated event for concurrency_limit
        found_events = [
            event for item in AssertingEventsClient.all for event in item.events
        ]
        assert len(found_events) == 2
        event_types = {event.event for event in found_events}
        assert "prefect.work-queue.paused" in event_types
        assert "prefect.work-queue.updated" in event_types

    async def test_update_work_queue_to_paused_sets_paused_status(
        self,
        client,
        work_queue_1,
        work_pool,
    ):
        assert work_queue_1.status == "NOT_READY"

        # Only count events from the update below, not work-pool/queue creation
        AssertingEventsClient.reset()

        new_data = schemas.actions.WorkQueueUpdate(
            is_paused=True, concurrency_limit=3
        ).model_dump(mode="json", exclude_unset=True)
        response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
            json=new_data,
        )

        assert response.status_code == 204, response.text

        response = await client.get(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
        )

        assert response.json()["is_paused"] is True
        assert response.json()["concurrency_limit"] == 3

        work_queue_response = await client.get(
            f"/work_queues/{work_queue_1.id}",
        )

        assert work_queue_response.status_code == 200
        assert work_queue_response.json()["status"] == "PAUSED"

        # Expect both status event and updated event for concurrency_limit
        found_events = [
            event for item in AssertingEventsClient.all for event in item.events
        ]
        assert len(found_events) == 2
        event_types = {event.event for event in found_events}
        assert "prefect.work-queue.paused" in event_types
        assert "prefect.work-queue.updated" in event_types

    async def test_update_work_queue_to_paused_when_already_paused_does_not_emit_event(
        self,
        client,
        paused_work_queue,
    ):
        assert paused_work_queue.status == "PAUSED"

        # Only count events from the update below, not work-queue creation
        AssertingEventsClient.reset()

        new_data = schemas.actions.WorkQueueUpdate(
            is_paused=True,
            concurrency_limit=3,  # type: ignore
        ).model_dump(mode="json", exclude_unset=True)
        work_queue_response = await client.patch(
            f"/work_queues/{paused_work_queue.id}",
            json=new_data,
        )

        assert work_queue_response.status_code == 204

        work_queue_response = await client.get(f"/work_queues/{paused_work_queue.id}")

        assert work_queue_response.json()["is_paused"] is True
        assert work_queue_response.json()["concurrency_limit"] == 3
        assert work_queue_response.status_code == 200
        assert work_queue_response.json()["status"] == "PAUSED"

        # Since concurrency_limit changed, we should get an updated event
        # (status didn't change, so no status event)
        AssertingEventsClient.assert_emitted_event_count(1)
        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-queue.updated",
            resource={
                "prefect.resource.id": f"prefect.work-queue.{paused_work_queue.id}",
                "prefect.resource.name": paused_work_queue.name,
                "prefect.resource.role": "work-queue",
            },
            payload={
                "updated_fields": ["concurrency_limit"],
                "updates": {
                    "concurrency_limit": {
                        "from": None,
                        "to": 3,
                    }
                },
            },
        )

    async def test_update_work_queue_to_unpaused_when_already_unpaused_does_not_emit_event(
        self,
        client,
        ready_work_queue,
    ):
        assert ready_work_queue.status == "READY"

        # Only count events from the update below, not work-queue creation
        AssertingEventsClient.reset()

        new_data = schemas.actions.WorkQueueUpdate(
            is_paused=False,
            concurrency_limit=3,  # type: ignore
        ).model_dump(mode="json", exclude_unset=True)
        work_queue_response = await client.patch(
            f"/work_queues/{ready_work_queue.id}",
            json=new_data,
        )

        assert work_queue_response.status_code == 204

        work_queue_response = await client.get(f"/work_queues/{ready_work_queue.id}")

        assert work_queue_response.json()["is_paused"] is False
        assert work_queue_response.json()["concurrency_limit"] == 3
        assert work_queue_response.status_code == 200
        assert work_queue_response.json()["status"] == "READY"

        # Since concurrency_limit changed, we should get an updated event
        # (status didn't change, so no status event)
        AssertingEventsClient.assert_emitted_event_count(1)
        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-queue.updated",
            resource={
                "prefect.resource.id": f"prefect.work-queue.{ready_work_queue.id}",
                "prefect.resource.name": ready_work_queue.name,
                "prefect.resource.role": "work-queue",
            },
            payload={
                "updated_fields": ["concurrency_limit"],
                "updates": {
                    "concurrency_limit": {
                        "from": None,
                        "to": 3,
                    }
                },
            },
        )

    async def test_update_work_queue_to_unpaused_with_no_last_polled_sets_not_ready_status(
        self,
        client,
        work_queue_1,
        work_pool,
    ):
        # first, pause the work pool queue with no last_polled
        pause_data = schemas.actions.WorkQueueUpdate(is_paused=True).model_dump(  # type: ignore
            mode="json", exclude_unset=True
        )

        response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
            json=pause_data,
        )
        assert response.status_code == 204, response.text
        response = await client.get(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
        )
        paused_work_queue_response = response.json()
        assert paused_work_queue_response["status"] == "PAUSED"
        assert paused_work_queue_response["is_paused"] is True
        assert paused_work_queue_response["last_polled"] is None

        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-queue.paused",
            resource={
                "prefect.resource.id": f"prefect.work-queue.{work_queue_1.id}",
                "prefect.resource.name": work_queue_1.name,
            },
            related=[
                {
                    "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                    "prefect.resource.name": work_pool.name,
                    "prefect.work-pool.type": work_pool.type,
                    "prefect.resource.role": "work-pool",
                }
            ],
        )

        # now unpause the work pool queue with no last_polled
        unpause_data = schemas.actions.WorkQueueUpdate(  # type: ignore
            is_paused=False, concurrency_limit=3
        ).model_dump(mode="json", exclude_unset=True)
        response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
            json=unpause_data,
        )
        assert response.status_code == 204, response.text
        unpaused_data_response = await client.get(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
        )
        assert unpaused_data_response.json()["is_paused"] is False
        assert unpaused_data_response.json()["concurrency_limit"] == 3
        assert unpaused_data_response.json()["status"] == "NOT_READY"
        assert unpaused_data_response.json()["last_polled"] is None

        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-queue.not-ready",
            resource={
                "prefect.resource.id": f"prefect.work-queue.{work_queue_1.id}",
                "prefect.resource.name": work_queue_1.name,
            },
            related=[
                {
                    "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                    "prefect.resource.name": work_pool.name,
                    "prefect.work-pool.type": work_pool.type,
                    "prefect.resource.role": "work-pool",
                }
            ],
        )

    async def test_update_work_queue_to_unpaused_with_expired_last_polled_sets_not_ready_status(
        self,
        client,
        work_queue_1,
        work_pool,
    ):
        # first, pause the work pool queue with a expired last_polled
        pause_data = schemas.actions.WorkQueueUpdate(  # type: ignore
            last_polled=datetime.now(timezone.utc) - timedelta(minutes=2),
            is_paused=True,
        ).model_dump(mode="json", exclude_unset=True)

        response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
            json=pause_data,
        )
        assert response.status_code == 204, response.text
        response = await client.get(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
        )
        paused_work_queue_response = response.json()
        assert paused_work_queue_response["status"] == "PAUSED"
        assert paused_work_queue_response["is_paused"] is True
        assert paused_work_queue_response["last_polled"] is not None

        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-queue.paused",
            resource={
                "prefect.resource.id": f"prefect.work-queue.{work_queue_1.id}",
                "prefect.resource.name": work_queue_1.name,
            },
            related=[
                {
                    "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                    "prefect.resource.name": work_pool.name,
                    "prefect.work-pool.type": work_pool.type,
                    "prefect.resource.role": "work-pool",
                }
            ],
        )

        # now unpause the work pool queue with expired last_polled
        unpause_data = schemas.actions.WorkQueueUpdate(  # type: ignore
            is_paused=False, concurrency_limit=3
        ).model_dump(mode="json", exclude_unset=True)
        response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
            json=unpause_data,
        )
        assert response.status_code == 204, response.text
        unpaused_data_response = await client.get(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
        )
        assert unpaused_data_response.json()["is_paused"] is False
        assert unpaused_data_response.json()["concurrency_limit"] == 3
        assert unpaused_data_response.json()["status"] == "NOT_READY"

        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-queue.not-ready",
            resource={
                "prefect.resource.id": f"prefect.work-queue.{work_queue_1.id}",
                "prefect.resource.name": work_queue_1.name,
            },
            related=[
                {
                    "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                    "prefect.resource.name": work_pool.name,
                    "prefect.work-pool.type": work_pool.type,
                    "prefect.resource.role": "work-pool",
                }
            ],
        )

    async def test_update_work_queue_to_unpaused_with_recent_last_polled_sets_ready_status(
        self,
        client,
        work_queue_1,
        work_pool,
    ):
        # first, pause the work pool queue with a recent last_polled
        pause_data = schemas.actions.WorkQueueUpdate(  # type: ignore
            last_polled=datetime.now(timezone.utc), is_paused=True
        ).model_dump(mode="json", exclude_unset=True)

        response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
            json=pause_data,
        )
        assert response.status_code == 204, response.text
        response = await client.get(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
        )
        paused_work_queue_response = response.json()
        assert paused_work_queue_response["status"] == "PAUSED"
        assert paused_work_queue_response["last_polled"] is not None
        assert paused_work_queue_response["is_paused"] is True

        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-queue.paused",
            resource={
                "prefect.resource.id": f"prefect.work-queue.{work_queue_1.id}",
                "prefect.resource.name": work_queue_1.name,
            },
            related=[
                {
                    "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                    "prefect.resource.name": work_pool.name,
                    "prefect.work-pool.type": work_pool.type,
                    "prefect.resource.role": "work-pool",
                }
            ],
        )

        # now unpause a recently polled work pool queue
        unpause_data = schemas.actions.WorkQueueUpdate(  # type: ignore
            is_paused=False, concurrency_limit=3
        ).model_dump(mode="json", exclude_unset=True)
        response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
            json=unpause_data,
        )
        assert response.status_code == 204, response.text
        unpaused_data_response = await client.get(
            f"/work_pools/{work_pool.name}/queues/{work_queue_1.name}",
        )
        assert unpaused_data_response.json()["is_paused"] is False
        assert unpaused_data_response.json()["concurrency_limit"] == 3
        assert unpaused_data_response.json()["status"] == "READY"

        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-queue.ready",
            resource={
                "prefect.resource.id": f"prefect.work-queue.{work_queue_1.id}",
                "prefect.resource.name": work_queue_1.name,
            },
            related=[
                {
                    "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                    "prefect.resource.name": work_pool.name,
                    "prefect.work-pool.type": work_pool.type,
                    "prefect.resource.role": "work-pool",
                }
            ],
        )

    async def test_update_work_queue_via_work_pool_emits_updated_event(
        self, client, work_pool
    ):
        """Test that updating work queue via work pool endpoint emits updated event."""
        # Create work pool queue
        create_response = await client.post(
            f"/work_pools/{work_pool.name}/queues",
            json=dict(name="test-queue"),
        )
        assert create_response.status_code == status.HTTP_201_CREATED
        create_result = parse_obj_as(WorkQueue, create_response.json())

        # Update concurrency limit
        update_response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/test-queue",
            json=dict(concurrency_limit=15),
        )
        assert update_response.status_code == status.HTTP_204_NO_CONTENT

        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-queue.updated",
            resource={
                "prefect.resource.id": f"prefect.work-queue.{create_result.id}",
                "prefect.resource.name": "test-queue",
                "prefect.resource.role": "work-queue",
            },
            payload={
                "updated_fields": ["concurrency_limit"],
                "updates": {
                    "concurrency_limit": {
                        "from": None,
                        "to": 15,
                    }
                },
            },
            related=[
                {
                    "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                    "prefect.resource.name": work_pool.name,
                    "prefect.work-pool.type": work_pool.type,
                    "prefect.resource.role": "work-pool",
                }
            ],
        )


class TestWorkQueueSnapshotInvalidations:
    async def test_work_pool_queue_changes_do_not_publish_snapshot_invalidation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client: AsyncClient,
        work_pool,
    ) -> None:
        publish = AsyncMock()
        monkeypatch.setattr(
            worker_channel_utils,
            "publish_snapshot_invalidation",
            publish,
        )

        create_response = await client.post(
            f"/work_pools/{work_pool.name}/queues",
            json={"name": "selected"},
        )
        assert create_response.status_code == status.HTTP_201_CREATED, (
            create_response.text
        )

        update_response = await client.patch(
            f"/work_pools/{work_pool.name}/queues/selected",
            json={"is_paused": True},
        )
        assert update_response.status_code == status.HTTP_204_NO_CONTENT, (
            update_response.text
        )

        delete_response = await client.delete(
            f"/work_pools/{work_pool.name}/queues/selected"
        )
        assert delete_response.status_code == status.HTTP_204_NO_CONTENT, (
            delete_response.text
        )
        publish.assert_not_awaited()

    async def test_work_queue_id_routes_do_not_publish_snapshot_invalidation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client: AsyncClient,
        session: AsyncSession,
        work_pool,
    ) -> None:
        queue = await models.workers.create_work_queue(
            session=session,
            work_pool_id=work_pool.id,
            work_queue=schemas.actions.WorkQueueCreate(name="selected"),
        )
        await session.commit()
        publish = AsyncMock()
        monkeypatch.setattr(
            worker_channel_utils,
            "publish_snapshot_invalidation",
            publish,
        )

        update_response = await client.patch(
            f"/work_queues/{queue.id}",
            json={"is_paused": True},
        )
        assert update_response.status_code == status.HTTP_204_NO_CONTENT, (
            update_response.text
        )

        delete_response = await client.delete(f"/work_queues/{queue.id}")
        assert delete_response.status_code == status.HTTP_204_NO_CONTENT, (
            delete_response.text
        )
        publish.assert_not_awaited()


class TestUpdateWorkPoolEvents:
    async def test_update_work_pool_emits_updated_event_for_description(
        self, client, work_pool
    ):
        """Test that updating work pool description emits prefect.work-pool.updated event."""
        original_description = work_pool.description

        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json={"description": "Updated description"},
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT

        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-pool.updated",
            resource={
                "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                "prefect.resource.name": work_pool.name,
                "prefect.work-pool.type": work_pool.type,
                "prefect.resource.role": "work-pool",
            },
            payload={
                "updated_fields": ["description"],
                "updates": {
                    "description": {
                        "from": original_description,
                        "to": "Updated description",
                    }
                },
            },
        )

    async def test_update_work_pool_emits_updated_event_for_concurrency_limit(
        self, client, work_pool
    ):
        """Test that updating work pool concurrency_limit emits prefect.work-pool.updated event."""
        original_concurrency_limit = work_pool.concurrency_limit

        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json={"concurrency_limit": 25},
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT

        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-pool.updated",
            resource={
                "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                "prefect.resource.name": work_pool.name,
                "prefect.work-pool.type": work_pool.type,
                "prefect.resource.role": "work-pool",
            },
            payload={
                "updated_fields": ["concurrency_limit"],
                "updates": {
                    "concurrency_limit": {
                        "from": original_concurrency_limit,
                        "to": 25,
                    }
                },
            },
        )

    async def test_update_work_pool_emits_updated_event_for_multiple_fields(
        self, client, work_pool
    ):
        """Test that updating multiple work pool fields emits single event with all changes."""
        original_description = work_pool.description
        original_concurrency_limit = work_pool.concurrency_limit

        response = await client.patch(
            f"/work_pools/{work_pool.name}",
            json={
                "description": "Multi update",
                "concurrency_limit": 30,
            },
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT

        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-pool.updated",
            resource={
                "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                "prefect.resource.name": work_pool.name,
                "prefect.work-pool.type": work_pool.type,
                "prefect.resource.role": "work-pool",
            },
            payload={
                "updated_fields": ["description", "concurrency_limit"],
                "updates": {
                    "description": {
                        "from": original_description,
                        "to": "Multi update",
                    },
                    "concurrency_limit": {
                        "from": original_concurrency_limit,
                        "to": 30,
                    },
                },
            },
        )


class TestWorkPoolStatus:
    async def test_work_pool_status_with_online_worker(self, client, work_pool):
        """Work pools with an online work should have a status of READY."""
        await client.post(
            f"/work_pools/{work_pool.name}/workers/heartbeat",
            json=dict(name="test-worker"),
        )

        response = await client.get(f"/work_pools/{work_pool.name}")
        assert response.status_code == status.HTTP_200_OK, response.text

        result = parse_obj_as(WorkPool, response.json())
        assert result.status == schemas.statuses.WorkPoolStatus.READY

    async def test_work_pool_status_with_offline_worker(
        self, client, work_pool, session, db
    ):
        """Work pools with only offline workers should have a status of NOT_READY."""
        now = datetime.now(timezone.utc)

        insert_stmt = db.queries.insert(db.Worker).values(
            name="old-worker",
            work_pool_id=work_pool.id,
            last_heartbeat_time=now - timedelta(minutes=5),
        )

        await session.execute(insert_stmt)
        await session.commit()

        response = await client.get(f"/work_pools/{work_pool.name}")
        result = parse_obj_as(WorkPool, response.json())

        assert result.status == schemas.statuses.WorkPoolStatus.NOT_READY

    async def test_work_pool_status_with_no_workers(self, client, work_pool):
        """Work pools with no workers should have a status of NOT_READY."""
        response = await client.get(f"/work_pools/{work_pool.name}")
        result = parse_obj_as(WorkPool, response.json())

        assert result.status == schemas.statuses.WorkPoolStatus.NOT_READY

    async def test_work_pool_status_for_paused_work_pool(self, client, work_pool):
        """Work pools that are paused should have a status of PAUSED."""
        # Pause work pool
        await client.patch(f"/work_pools/{work_pool.name}", json=dict(is_paused=True))

        # Heartbeat worker
        await client.post(
            f"/work_pools/{work_pool.name}/workers/heartbeat",
            json=dict(name="test-worker"),
        )

        response = await client.get(f"/work_pools/{work_pool.name}")
        assert response.status_code == status.HTTP_200_OK, response.text

        result = parse_obj_as(WorkPool, response.json())
        assert result.is_paused
        assert result.status == schemas.statuses.WorkPoolStatus.PAUSED

    async def test_work_pool_status_for_prefect_agent_work_pool(
        self, client, prefect_agent_work_pool
    ):
        """Work pools that are Prefect Agent work pools should have `null` for status."""
        response = await client.get(f"/work_pools/{prefect_agent_work_pool.name}")
        assert response.status_code == status.HTTP_200_OK, response.text

        result = parse_obj_as(WorkPool, response.json())
        assert result.status is None


class TestWorkerChannelConnect:
    async def test_successful_setup_sends_ready_snapshot_and_records_heartbeat(
        self, test_client: TestClient, session: AsyncSession, work_pool
    ):
        extra_queue = await models.workers.create_work_queue(
            session=session,
            work_pool_id=work_pool.id,
            work_queue=schemas.actions.WorkQueueCreate(name="extra"),
        )
        await session.commit()

        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            hello = _worker_hello_frame()
            websocket.send_json(hello)

            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

        assert ready.payload.consumer_id == uuid.UUID(hello["payload"]["consumer_id"])
        assert ready.payload.accepted_capabilities == [
            WORKER_HEARTBEAT_CAPABILITY,
            WORK_POOL_SNAPSHOT_CAPABILITY,
        ]
        assert ready.payload.rejected_capabilities == []
        assert ready.payload.effective_heartbeat_interval_seconds == 30
        assert ready.payload.effective_max_cleanup_concurrency == 0
        assert {queue.name for queue in ready.payload.resolved_work_queues} == {
            "default",
            extra_queue.name,
        }
        assert ready.payload.initial_snapshot.snapshot_sequence == 1
        assert ready.payload.initial_snapshot.reason == "initial"
        assert ready.payload.initial_snapshot.work_pool.id == work_pool.id
        assert (
            ready.payload.initial_snapshot.work_pool.status
            == schemas.statuses.WorkPoolStatus.READY
        )

        worker = await models.workers.read_worker_by_name(
            session=session,
            work_pool_id=work_pool.id,
            worker_name="test-worker",
        )
        assert worker is not None
        assert ready.payload.worker_id == worker.id
        assert worker.heartbeat_interval_seconds == 30

        assert_status_events(work_pool.name, ["prefect.work-pool.ready"])

    def test_connect_accepts_prefect_subprotocol_from_comma_separated_offers(
        self, test_client: TestClient, work_pool
    ):
        with _connect_worker_channel(
            test_client,
            work_pool.name,
            subprotocols=("json", "prefect"),
        ) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(_worker_hello_frame())

            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

        assert ready.payload.initial_snapshot.work_pool.id == work_pool.id

    def test_connect_accepts_prefect_subprotocol_from_repeated_headers(
        self, test_client: TestClient, work_pool
    ):
        headers = Headers(
            [
                ("sec-websocket-protocol", "json"),
                ("sec-websocket-protocol", "prefect"),
            ]
        )

        with _connect_worker_channel(
            test_client,
            work_pool.name,
            subprotocols=None,
            headers=headers,
        ) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(_worker_hello_frame())

            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

        assert ready.payload.initial_snapshot.work_pool.id == work_pool.id

    def test_connect_requires_prefect_subprotocol(
        self, test_client: TestClient, work_pool
    ):
        with pytest.raises(WebSocketDisconnect) as exception:
            with test_client.websocket_connect(
                f"/api/work_pools/{work_pool.name}/workers/connect",
                subprotocols=[],
            ):
                pass

        assert exception.value.code == WS_1008_POLICY_VIOLATION
        assert (
            exception.value.reason
            == WorkerChannelCloseReason.AUTHENTICATION_FAILED.value
        )

    def test_connect_requires_auth_before_protocol_frames(
        self, test_client: TestClient, work_pool
    ):
        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                websocket.send_json(_worker_hello_frame())
                websocket.receive_json()

        assert exception.value.code == WS_1008_POLICY_VIOLATION
        assert (
            exception.value.reason
            == WorkerChannelCloseReason.AUTHENTICATION_FAILED.value
        )

    def test_connect_rejects_invalid_auth_token(
        self, test_client: TestClient, work_pool
    ):
        with temporary_settings({PREFECT_SERVER_API_AUTH_STRING: "valid-token"}):
            with pytest.raises(WebSocketDisconnect) as exception:
                with _connect_worker_channel(test_client, work_pool.name) as websocket:
                    websocket.send_json({"type": "auth", "token": "invalid-token"})
                    websocket.receive_json()

        assert exception.value.code == WS_1008_POLICY_VIOLATION
        assert (
            exception.value.reason
            == WorkerChannelCloseReason.AUTHENTICATION_FAILED.value
        )

    def test_connect_rejects_invalid_hello(self, test_client: TestClient, work_pool):
        hello = _worker_hello_frame()
        del hello["payload"]["worker_name"]

        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                _authenticate_worker_channel(websocket)
                websocket.send_json(hello)
                websocket.receive_json()

        assert exception.value.code == WS_1002_PROTOCOL_ERROR
        assert exception.value.reason == WorkerChannelCloseReason.PROTOCOL_ERROR.value

    def test_connect_rejects_missing_required_capability(
        self, test_client: TestClient, work_pool
    ):
        hello = _worker_hello_frame(
            requested_capabilities=[WORKER_HEARTBEAT_CAPABILITY]
        )

        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                _authenticate_worker_channel(websocket)
                websocket.send_json(hello)
                websocket.receive_json()

        assert exception.value.code == WS_1002_PROTOCOL_ERROR
        assert exception.value.reason == WorkerChannelCloseReason.PROTOCOL_ERROR.value

    def test_connect_rejects_unsupported_channel_version(
        self, test_client: TestClient, work_pool
    ):
        hello = _worker_hello_frame(
            supported_channel_versions=["work_pool_worker_channel.v999"]
        )

        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                _authenticate_worker_channel(websocket)
                websocket.send_json(hello)
                websocket.receive_json()

        assert exception.value.code == WS_1008_POLICY_VIOLATION
        assert (
            exception.value.reason == WorkerChannelCloseReason.UNSUPPORTED_VERSION.value
        )

    def test_connect_rejects_missing_queue(self, test_client: TestClient, work_pool):
        hello = _worker_hello_frame(work_queue_names=["missing"])

        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                _authenticate_worker_channel(websocket)
                websocket.send_json(hello)
                websocket.receive_json()

        assert exception.value.code == WS_1008_POLICY_VIOLATION
        assert (
            exception.value.reason
            == WorkerChannelCloseReason.AUTHORIZATION_FAILED.value
        )

    async def test_connect_rolls_back_created_pool_without_status_event_on_failure(
        self, test_client: TestClient, session: AsyncSession
    ):
        def status_event_count() -> int:
            # Lifecycle created/updated/deleted events are emitted inline and are
            # not the subject of this test, which checks for status events.
            return sum(
                1
                for client in AssertingEventsClient.all
                for event in getattr(client, "events", [])
                if not event.event.endswith((".created", ".updated", ".deleted"))
            )

        event_count_before = status_event_count()
        hello = _worker_hello_frame(
            create_pool_if_not_found=True,
            default_base_job_template=_valid_base_job_template(),
            work_queue_names=["missing"],
        )

        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, "rolled-back-pool") as websocket:
                _authenticate_worker_channel(websocket)
                websocket.send_json(hello)
                websocket.receive_json()

        assert (
            exception.value.reason
            == WorkerChannelCloseReason.AUTHORIZATION_FAILED.value
        )
        created = await models.workers.read_work_pool_by_name(
            session=session, work_pool_name="rolled-back-pool"
        )
        assert created is None
        event_count_after = status_event_count()
        assert event_count_after == event_count_before

    async def test_connect_handles_concurrent_missing_work_pool_creation(
        self,
        test_client: TestClient,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        base_job_template = _valid_base_job_template()
        await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(
                name="raced-pool",
                type="process",
                base_job_template=base_job_template,
            ),
        )
        await session.commit()

        original_read_work_pool_by_name = models.workers.read_work_pool_by_name
        stale_read_used = False

        async def read_work_pool_by_name_with_stale_miss(
            session: AsyncSession,
            work_pool_name: str,
        ) -> prefect.server.database.orm_models.WorkPool | None:
            nonlocal stale_read_used
            if work_pool_name == "raced-pool" and not stale_read_used:
                stale_read_used = True
                return None

            return await original_read_work_pool_by_name(
                session=session,
                work_pool_name=work_pool_name,
            )

        monkeypatch.setattr(
            models.workers,
            "read_work_pool_by_name",
            read_work_pool_by_name_with_stale_miss,
        )

        hello = _worker_hello_frame(
            create_pool_if_not_found=True,
            default_base_job_template=base_job_template,
        )

        with _connect_worker_channel(test_client, "raced-pool") as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(hello)
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

        assert stale_read_used
        assert ready.payload.initial_snapshot.work_pool.name == "raced-pool"
        assert (
            ready.payload.initial_snapshot.work_pool.base_job_template
            == base_job_template
        )

        created = await models.workers.read_work_pool_by_name(
            session=session, work_pool_name="raced-pool"
        )
        assert created is not None
        assert created.status == schemas.statuses.WorkPoolStatus.READY

    async def test_connect_rolls_back_template_update_without_event_on_failure(
        self, test_client: TestClient, session: AsyncSession
    ):
        work_pool = await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(
                name="rolled-back-template-pool",
                type="process",
            ),
        )
        await session.commit()

        event_count_before = sum(
            len(getattr(client, "events", [])) for client in AssertingEventsClient.all
        )
        hello = _worker_hello_frame(
            default_base_job_template=_valid_base_job_template(),
            work_queue_names=["missing"],
        )

        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                _authenticate_worker_channel(websocket)
                websocket.send_json(hello)
                websocket.receive_json()

        assert (
            exception.value.reason
            == WorkerChannelCloseReason.AUTHORIZATION_FAILED.value
        )

        session.expunge_all()
        updated = await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool.id
        )
        assert updated is not None
        assert not updated.base_job_template
        event_count_after = sum(
            len(getattr(client, "events", [])) for client in AssertingEventsClient.all
        )
        assert event_count_after == event_count_before

    async def test_connect_rolls_back_template_update_without_event_on_heartbeat_failure(
        self,
        test_client: TestClient,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ):
        work_pool = await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(
                name="template-heartbeat-failure-pool",
                type="process",
            ),
        )
        await session.commit()

        async def fail_worker_heartbeat(*args: object, **kwargs: object) -> None:
            raise RuntimeError("heartbeat failed")

        monkeypatch.setattr(
            models.workers,
            "record_worker_heartbeat",
            fail_worker_heartbeat,
        )

        event_count_before = sum(
            len(getattr(client, "events", [])) for client in AssertingEventsClient.all
        )
        hello = _worker_hello_frame(
            default_base_job_template=_valid_base_job_template(),
        )

        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                _authenticate_worker_channel(websocket)
                websocket.send_json(hello)
                websocket.receive_json()

        assert exception.value.code == WS_1011_INTERNAL_ERROR
        assert (
            exception.value.reason
            == WorkerChannelCloseReason.HEARTBEAT_PERSISTENCE_FAILED.value
        )

        session.expunge_all()
        updated = await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool.id
        )
        assert updated is not None
        assert not updated.base_job_template
        event_count_after = sum(
            len(getattr(client, "events", [])) for client in AssertingEventsClient.all
        )
        assert event_count_after == event_count_before

    def test_connect_accepts_optional_cleanup_delivery_for_capable_worker(
        self, test_client: TestClient, work_pool
    ):
        hello = _worker_hello_frame(
            requested_capabilities=[
                WORKER_HEARTBEAT_CAPABILITY,
                WORK_POOL_SNAPSHOT_CAPABILITY,
                CLEANUP_DELIVERY_CAPABILITY,
            ],
            handled_cleanup_kinds=["cancelling_timeout_teardown.v1"],
            max_cleanup_concurrency=1,
        )

        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(hello)
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

        assert ready.payload.accepted_capabilities == [
            WORKER_HEARTBEAT_CAPABILITY,
            WORK_POOL_SNAPSHOT_CAPABILITY,
            CLEANUP_DELIVERY_CAPABILITY,
        ]
        assert ready.payload.rejected_capabilities == []
        assert ready.payload.effective_max_cleanup_concurrency == 1

    def test_connect_rejects_unknown_optional_capability(
        self, test_client: TestClient, work_pool
    ):
        future_capability = "future_optional_capability.v1"
        hello = _worker_hello_frame(
            requested_capabilities=[
                WORKER_HEARTBEAT_CAPABILITY,
                WORK_POOL_SNAPSHOT_CAPABILITY,
                future_capability,
            ],
        )

        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(hello)
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

        assert future_capability in ready.payload.rejected_capabilities
        assert future_capability not in ready.payload.accepted_capabilities

    async def test_connect_creates_missing_work_pool_when_requested(
        self, test_client: TestClient, session: AsyncSession
    ):
        base_job_template = _valid_base_job_template()
        hello = _worker_hello_frame(
            create_pool_if_not_found=True,
            default_base_job_template=base_job_template,
        )

        with _connect_worker_channel(test_client, "created-pool") as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(hello)
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

        assert ready.payload.initial_snapshot.work_pool.name == "created-pool"
        assert ready.payload.initial_snapshot.work_pool.type == "process"
        assert (
            ready.payload.initial_snapshot.work_pool.base_job_template
            == base_job_template
        )

        created = await models.workers.read_work_pool_by_name(
            session=session, work_pool_name="created-pool"
        )
        assert created is not None
        assert created.base_job_template == base_job_template
        assert created.status == schemas.statuses.WorkPoolStatus.READY

        assert_status_events(
            "created-pool",
            ["prefect.work-pool.ready"],
        )

    async def test_connect_initializes_empty_base_job_template(
        self, test_client: TestClient, session: AsyncSession
    ):
        work_pool = await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(
                name="empty-template-pool",
                type="process",
            ),
        )
        await session.commit()

        base_job_template = _valid_base_job_template()
        hello = _worker_hello_frame(default_base_job_template=base_job_template)

        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(hello)
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

        assert (
            ready.payload.initial_snapshot.work_pool.base_job_template
            == base_job_template
        )

        session.expunge_all()
        updated = await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool.id
        )
        assert updated.base_job_template == base_job_template
        AssertingEventsClient.assert_emitted_event_with(
            event="prefect.work-pool.updated",
            resource={
                "prefect.resource.id": f"prefect.work-pool.{work_pool.id}",
                "prefect.resource.name": work_pool.name,
                "prefect.work-pool.type": work_pool.type,
                "prefect.resource.role": "work-pool",
            },
            payload={
                "updated_fields": ["base_job_template"],
                "updates": {
                    "base_job_template": {
                        "from": {},
                        "to": base_job_template,
                    }
                },
            },
        )

    async def test_connect_does_not_overwrite_existing_base_job_template(
        self, test_client: TestClient, session: AsyncSession
    ):
        existing_template = _valid_base_job_template(["echo", "existing"])
        requested_template = _valid_base_job_template(["echo", "requested"])
        work_pool = await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(
                name="templated-pool",
                type="process",
                base_job_template=existing_template,
            ),
        )
        await session.commit()

        hello = _worker_hello_frame(default_base_job_template=requested_template)
        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(hello)
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

        assert (
            ready.payload.initial_snapshot.work_pool.base_job_template
            == existing_template
        )

        session.expunge_all()
        updated = await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool.id
        )
        assert updated.base_job_template == existing_template

    async def test_channel_heartbeats_update_worker_state(
        self, test_client: TestClient, session: AsyncSession, work_pool
    ):
        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                _authenticate_worker_channel(websocket)
                hello = _worker_hello_frame()
                websocket.send_json(hello)
                ready = WorkerReadyFrame.model_validate(websocket.receive_json())
                websocket.send_json(
                    _worker_heartbeat_frame(
                        str(ready.payload.consumer_id),
                        heartbeat_interval_seconds=45,
                    )
                )
                websocket.send_json({"type": "unexpected"})
                websocket.receive_json()

        assert exception.value.code == WS_1002_PROTOCOL_ERROR
        assert exception.value.reason == WorkerChannelCloseReason.PROTOCOL_ERROR.value

        async for attempt in retry_asserts(max_attempts=10, delay=0.1):
            with attempt:
                worker = await models.workers.read_worker_by_name(
                    session=session,
                    work_pool_id=work_pool.id,
                    worker_name="test-worker",
                )
                assert worker is not None
                assert worker.heartbeat_interval_seconds == 45

    async def test_channel_heartbeat_preserves_work_pool_ready_side_effect(
        self, test_client: TestClient, session: AsyncSession, work_pool
    ):
        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            hello = _worker_hello_frame()
            websocket.send_json(hello)
            WorkerReadyFrame.model_validate(websocket.receive_json())

        session.expunge_all()
        updated = await models.workers.read_work_pool(
            session=session, work_pool_id=work_pool.id
        )
        assert updated.status == schemas.statuses.WorkPoolStatus.READY
        assert_status_events(work_pool.name, ["prefect.work-pool.ready"])

    async def test_work_pool_update_sends_snapshot(
        self, test_client: TestClient, client: AsyncClient, work_pool
    ) -> None:
        updated_base_job_template = _valid_base_job_template(["echo", "updated"])

        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(_worker_hello_frame())
            WorkerReadyFrame.model_validate(websocket.receive_json())

            response = await client.patch(
                f"/work_pools/{work_pool.name}",
                json=schemas.actions.WorkPoolUpdate(
                    base_job_template=updated_base_job_template
                ).model_dump(mode="json", exclude_unset=True),
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

            snapshot = WorkPoolSnapshotFrame.model_validate(websocket.receive_json())

        assert snapshot.payload.snapshot_sequence == 2
        assert snapshot.payload.reason == "work_pool_updated"
        assert snapshot.payload.work_pool.id == work_pool.id
        assert snapshot.payload.work_pool.base_job_template == updated_base_job_template

    async def test_setup_queues_snapshot_invalidations_published_during_ready_build(
        self,
        monkeypatch: pytest.MonkeyPatch,
        test_client: TestClient,
        session: AsyncSession,
        work_pool,
    ) -> None:
        initial_base_job_template = _valid_base_job_template(["echo", "initial"])
        latest_base_job_template = _valid_base_job_template(["echo", "latest"])
        await models.workers.update_work_pool(
            session=session,
            work_pool_id=work_pool.id,
            work_pool=schemas.actions.WorkPoolUpdate(
                base_job_template=initial_base_job_template
            ),
        )
        await session.commit()

        original_build_snapshot = (
            worker_channel_utils.build_worker_channel_work_pool_snapshot
        )
        published_invalidation = False

        async def build_snapshot_and_update_work_pool(
            session: AsyncSession,
            work_pool: prefect.server.database.orm_models.WorkPool,
        ) -> WorkPoolSnapshot:
            nonlocal published_invalidation
            snapshot = await original_build_snapshot(
                session=session,
                work_pool=work_pool,
            )

            if not published_invalidation:
                published_invalidation = True
                work_pool.base_job_template = latest_base_job_template
                await session.flush()
                await worker_channel_utils.publish_snapshot_invalidation(
                    worker_channel_utils.WorkerChannelSnapshotInvalidation(
                        work_pool_id=work_pool.id,
                        reason="work_pool_updated",
                    )
                )

            return snapshot

        monkeypatch.setattr(
            worker_channel_utils,
            "build_worker_channel_work_pool_snapshot",
            build_snapshot_and_update_work_pool,
        )

        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(_worker_hello_frame())
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())
            snapshot = WorkPoolSnapshotFrame.model_validate(websocket.receive_json())

        assert (
            ready.payload.initial_snapshot.work_pool.base_job_template
            == initial_base_job_template
        )
        assert snapshot.payload.snapshot_sequence == 2
        assert snapshot.payload.reason == "work_pool_updated"
        assert snapshot.payload.work_pool.base_job_template == latest_base_job_template

    async def test_rapid_work_pool_updates_coalesce_to_latest_snapshot(
        self,
        monkeypatch: pytest.MonkeyPatch,
        test_client: TestClient,
        client: AsyncClient,
        work_pool,
    ) -> None:
        monkeypatch.setattr(
            "prefect.server.utilities.worker_channel._WORKER_CHANNEL_SNAPSHOT_COALESCE_SECONDS",
            0.2,
        )
        stale_base_job_template = _valid_base_job_template(["echo", "stale"])
        latest_base_job_template = _valid_base_job_template(["echo", "latest"])

        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(_worker_hello_frame())
            WorkerReadyFrame.model_validate(websocket.receive_json())

            first_response = await client.patch(
                f"/work_pools/{work_pool.name}",
                json=schemas.actions.WorkPoolUpdate(
                    base_job_template=stale_base_job_template
                ).model_dump(mode="json", exclude_unset=True),
            )
            assert first_response.status_code == status.HTTP_204_NO_CONTENT
            second_response = await client.patch(
                f"/work_pools/{work_pool.name}",
                json=schemas.actions.WorkPoolUpdate(
                    base_job_template=latest_base_job_template
                ).model_dump(mode="json", exclude_unset=True),
            )
            assert second_response.status_code == status.HTTP_204_NO_CONTENT

            snapshot = WorkPoolSnapshotFrame.model_validate(websocket.receive_json())

        assert snapshot.payload.snapshot_sequence == 2
        assert snapshot.payload.work_pool.base_job_template == latest_base_job_template

    async def test_heartbeat_after_missed_update_triggers_reconciliation_snapshot(
        self, test_client: TestClient, session: AsyncSession, work_pool
    ) -> None:
        """Update the pool directly (simulating a lost invalidation), then
        send a heartbeat.  The server should detect the stale timestamp and
        push a reconciliation snapshot."""
        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(_worker_hello_frame())
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

            updated_template = _valid_base_job_template(["echo", "updated"])
            await models.workers.update_work_pool(
                session=session,
                work_pool_id=work_pool.id,
                work_pool=schemas.actions.WorkPoolUpdate(
                    base_job_template=updated_template,
                ),
            )
            await session.commit()

            websocket.send_json(_worker_heartbeat_frame(str(ready.payload.consumer_id)))
            snapshot = WorkPoolSnapshotFrame.model_validate(websocket.receive_json())

        assert snapshot.payload.snapshot_sequence == 2
        assert snapshot.payload.reason == "heartbeat_reconciliation"
        assert snapshot.payload.work_pool.base_job_template == updated_template

    async def test_heartbeat_with_unchanged_pool_sends_no_snapshot(
        self, test_client: TestClient, client: AsyncClient, work_pool
    ) -> None:
        """A heartbeat on an unchanged pool should not produce a snapshot.
        Verified by sending a heartbeat, then triggering a real update; the
        next frame must be the update snapshot, not a reconciliation."""
        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(_worker_hello_frame())
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

            websocket.send_json(_worker_heartbeat_frame(str(ready.payload.consumer_id)))

            # Trigger a real update via API (publishes invalidation)
            probe_template = _valid_base_job_template(["echo", "probe"])
            response = await client.patch(
                f"/work_pools/{work_pool.name}",
                json=schemas.actions.WorkPoolUpdate(
                    base_job_template=probe_template,
                ).model_dump(mode="json", exclude_unset=True),
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT

            snapshot = WorkPoolSnapshotFrame.model_validate(websocket.receive_json())

        # If the heartbeat had queued a reconciliation, it would have
        # arrived before the invalidation-driven snapshot.
        assert snapshot.payload.snapshot_sequence == 2
        assert snapshot.payload.reason == "work_pool_updated"

    async def test_heartbeat_after_normal_invalidation_does_not_duplicate_snapshot(
        self,
        test_client: TestClient,
        client: AsyncClient,
        work_pool,
    ) -> None:
        """After a snapshot delivered via the normal invalidation path, a
        heartbeat should NOT trigger a duplicate push because the tracked
        timestamp was refreshed in _build_snapshot_frame."""
        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(_worker_hello_frame())
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

            first_template = _valid_base_job_template(["echo", "first"])
            response = await client.patch(
                f"/work_pools/{work_pool.name}",
                json=schemas.actions.WorkPoolUpdate(
                    base_job_template=first_template,
                ).model_dump(mode="json", exclude_unset=True),
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT

            snapshot = WorkPoolSnapshotFrame.model_validate(websocket.receive_json())
            assert snapshot.payload.reason == "work_pool_updated"

            # Heartbeat after the delivered snapshot
            websocket.send_json(_worker_heartbeat_frame(str(ready.payload.consumer_id)))

            # Trigger another real update as a probe
            probe_template = _valid_base_job_template(["echo", "probe"])
            response = await client.patch(
                f"/work_pools/{work_pool.name}",
                json=schemas.actions.WorkPoolUpdate(
                    base_job_template=probe_template,
                ).model_dump(mode="json", exclude_unset=True),
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT

            probe_snapshot = WorkPoolSnapshotFrame.model_validate(
                websocket.receive_json()
            )

        # If the heartbeat had queued a reconciliation, it would have
        # arrived before the probe snapshot.
        assert probe_snapshot.payload.snapshot_sequence == 3
        assert probe_snapshot.payload.reason == "work_pool_updated"
        assert probe_snapshot.payload.work_pool.base_job_template == probe_template

    async def test_two_heartbeats_after_change_produce_exactly_one_reconciliation(
        self,
        test_client: TestClient,
        client: AsyncClient,
        session: AsyncSession,
        work_pool,
    ) -> None:
        """Two consecutive heartbeats after a missed update should produce
        exactly one reconciliation snapshot (no re-push loop)."""
        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(_worker_hello_frame())
            ready = WorkerReadyFrame.model_validate(websocket.receive_json())

            updated_template = _valid_base_job_template(["echo", "updated"])
            await models.workers.update_work_pool(
                session=session,
                work_pool_id=work_pool.id,
                work_pool=schemas.actions.WorkPoolUpdate(
                    base_job_template=updated_template,
                ),
            )
            await session.commit()

            # First heartbeat triggers reconciliation
            websocket.send_json(_worker_heartbeat_frame(str(ready.payload.consumer_id)))
            snapshot = WorkPoolSnapshotFrame.model_validate(websocket.receive_json())
            assert snapshot.payload.reason == "heartbeat_reconciliation"

            # Second heartbeat — should NOT produce another snapshot
            websocket.send_json(_worker_heartbeat_frame(str(ready.payload.consumer_id)))

            # Trigger a real update as a probe to confirm no duplicate
            probe_template = _valid_base_job_template(["echo", "probe"])
            response = await client.patch(
                f"/work_pools/{work_pool.name}",
                json=schemas.actions.WorkPoolUpdate(
                    base_job_template=probe_template,
                ).model_dump(mode="json", exclude_unset=True),
            )
            assert response.status_code == status.HTTP_204_NO_CONTENT

            probe_snapshot = WorkPoolSnapshotFrame.model_validate(
                websocket.receive_json()
            )

        assert probe_snapshot.payload.snapshot_sequence == 3
        assert probe_snapshot.payload.reason == "work_pool_updated"
        assert probe_snapshot.payload.work_pool.base_job_template == probe_template

    async def test_work_pool_delete_closes_connection_without_snapshot(
        self, test_client: TestClient, client: AsyncClient, work_pool
    ) -> None:
        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                _authenticate_worker_channel(websocket)
                websocket.send_json(_worker_hello_frame())
                WorkerReadyFrame.model_validate(websocket.receive_json())

                response = await client.delete(f"/work_pools/{work_pool.name}")
                assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
                websocket.receive_json()

        assert exception.value.code == WS_1008_POLICY_VIOLATION
        assert (
            exception.value.reason
            == WorkerChannelCloseReason.AUTHORIZATION_FAILED.value
        )

    async def test_setup_heartbeat_waits_for_concurrent_sqlite_write(
        self,
        test_client: TestClient,
        session: AsyncSession,
        work_pool,
        commit_after_work_pool_read: list[threading.Thread],
    ):
        with _connect_worker_channel(test_client, work_pool.name) as websocket:
            _authenticate_worker_channel(websocket)
            websocket.send_json(_worker_hello_frame())
            WorkerReadyFrame.model_validate(websocket.receive_json())

        assert commit_after_work_pool_read
        worker = await models.workers.read_worker_by_name(
            session=session,
            work_pool_id=work_pool.id,
            worker_name="test-worker",
        )
        assert worker is not None

    async def test_channel_heartbeat_waits_for_concurrent_sqlite_write(
        self,
        test_client: TestClient,
        session: AsyncSession,
        work_pool,
        commit_after_work_pool_read: list[threading.Thread],
    ):
        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                _authenticate_worker_channel(websocket)
                websocket.send_json(_worker_hello_frame())
                ready = WorkerReadyFrame.model_validate(websocket.receive_json())
                websocket.send_json(
                    _worker_heartbeat_frame(
                        str(ready.payload.consumer_id),
                        heartbeat_interval_seconds=45,
                    )
                )
                websocket.send_json({"type": "unexpected"})
                websocket.receive_json()

        # The channel stays open through the heartbeat and closes only on the
        # unexpected frame.
        assert exception.value.reason == WorkerChannelCloseReason.PROTOCOL_ERROR.value
        assert len(commit_after_work_pool_read) == 2
        worker = await models.workers.read_worker_by_name(
            session=session,
            work_pool_id=work_pool.id,
            worker_name="test-worker",
        )
        assert worker is not None
        assert worker.heartbeat_interval_seconds == 45

    def test_channel_closes_when_heartbeat_persistence_fails(
        self, monkeypatch: pytest.MonkeyPatch, test_client: TestClient, work_pool
    ):
        original_record_worker_heartbeat = models.workers.record_worker_heartbeat
        calls = 0

        async def fail_after_setup(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls > 1:
                raise RuntimeError("heartbeat failed")
            return await original_record_worker_heartbeat(*args, **kwargs)

        monkeypatch.setattr(
            models.workers,
            "record_worker_heartbeat",
            fail_after_setup,
        )

        with pytest.raises(WebSocketDisconnect) as exception:
            with _connect_worker_channel(test_client, work_pool.name) as websocket:
                _authenticate_worker_channel(websocket)
                hello = _worker_hello_frame()
                websocket.send_json(hello)
                ready = WorkerReadyFrame.model_validate(websocket.receive_json())
                websocket.send_json(
                    _worker_heartbeat_frame(str(ready.payload.consumer_id))
                )
                websocket.receive_json()

        assert exception.value.code == WS_1011_INTERNAL_ERROR
        assert (
            exception.value.reason
            == WorkerChannelCloseReason.HEARTBEAT_PERSISTENCE_FAILED.value
        )


class TestWorkerProcess:
    async def test_heartbeat_return_id_is_optional_in_openapi(
        self, client: AsyncClient
    ):
        response = await client.get("/openapi.json")
        assert response.status_code == status.HTTP_200_OK
        openapi = response.json()
        path = openapi["paths"]["/work_pools/{work_pool_name}/workers/heartbeat"]
        schema_ref = path["post"]["requestBody"]["content"]["application/json"][
            "schema"
        ]["$ref"]
        schema = openapi["components"]["schemas"][schema_ref.rsplit("/", 1)[-1]]
        return_id = schema["properties"]["return_id"]
        assert "return_id" not in schema["required"]
        assert return_id["type"] == "boolean"
        assert return_id["default"] is False

    async def test_heartbeat_returns_worker_id_on_request(
        self, client: AsyncClient, work_pool: WorkPool
    ):
        heartbeat_url = f"/work_pools/{work_pool.name}/workers/heartbeat"
        body = {"name": "test-worker", "return_id": True}
        first = await client.post(heartbeat_url, json=body)
        assert first.status_code == status.HTTP_200_OK
        second = await client.post(heartbeat_url, json=body)
        assert second.status_code == status.HTTP_200_OK

        workers = await client.post(f"/work_pools/{work_pool.name}/workers/filter")
        [worker] = workers.json()
        assert first.text == second.text == worker["id"]

    async def test_heartbeat_worker(self, client, work_pool):
        workers_response = await client.post(
            f"/work_pools/{work_pool.name}/workers/filter"
        )
        assert workers_response.status_code == status.HTTP_200_OK
        assert len(workers_response.json()) == 0

        dt = datetime.now(timezone.utc)
        response = await client.post(
            f"/work_pools/{work_pool.name}/workers/heartbeat",
            json=dict(name="test-worker"),
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text

        workers_response = await client.post(
            f"/work_pools/{work_pool.name}/workers/filter"
        )
        assert workers_response.status_code == status.HTTP_200_OK
        assert len(workers_response.json()) == 1
        assert workers_response.json()[0]["name"] == "test-worker"
        assert (
            datetime.fromisoformat(
                workers_response.json()[0]["last_heartbeat_time"].replace("Z", "+00:00")
            )
            > dt
        )
        assert workers_response.json()[0]["status"] == "ONLINE"

        assert_status_events(work_pool.name, ["prefect.work-pool.ready"])

    async def test_heartbeat_waits_for_concurrent_sqlite_write(
        self,
        client: AsyncClient,
        work_pool,
        commit_after_work_pool_read: list[threading.Thread],
    ):
        response = await client.post(
            f"/work_pools/{work_pool.name}/workers/heartbeat",
            json=dict(name="test-worker"),
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
        assert len(commit_after_work_pool_read) == 1

    async def test_worker_heartbeat_updates_work_pool_status(self, client, work_pool):
        # Verify that the work pool is not ready
        work_pool_response = await client.get(f"/work_pools/{work_pool.name}")
        assert work_pool_response.status_code == status.HTTP_200_OK
        assert (
            work_pool_response.json()["status"]
            == schemas.statuses.WorkPoolStatus.NOT_READY.value
        )

        # Heartbeat a worker
        heartbeat_response = await client.post(
            f"/work_pools/{work_pool.name}/workers/heartbeat",
            json=dict(name="test-worker"),
        )
        assert heartbeat_response.status_code == status.HTTP_204_NO_CONTENT

        # Verify that the work pool is ready
        work_pool_response = await client.get(f"/work_pools/{work_pool.name}")
        assert work_pool_response.status_code == status.HTTP_200_OK
        assert (
            work_pool_response.json()["status"]
            == schemas.statuses.WorkPoolStatus.READY.value
        )

        assert_status_events(work_pool.name, ["prefect.work-pool.ready"])

    async def test_worker_heartbeat_does_not_publish_snapshot_invalidation(
        self,
        monkeypatch: pytest.MonkeyPatch,
        client: AsyncClient,
        work_pool,
    ) -> None:
        publish = AsyncMock()
        monkeypatch.setattr(
            worker_channel_utils,
            "publish_snapshot_invalidation",
            publish,
        )

        response = await client.post(
            f"/work_pools/{work_pool.name}/workers/heartbeat",
            json={"name": "test-worker"},
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
        publish.assert_not_awaited()

    async def test_worker_heartbeat_does_not_updates_work_pool_status_if_paused(
        self, client, work_pool
    ):
        # Pause the work pool
        await client.patch(
            f"/work_pools/{work_pool.name}",
            json=schemas.actions.WorkPoolUpdate(is_paused=True).model_dump(
                mode="json", exclude_unset=True
            ),
        )

        # Verify that the work pool is paused
        work_pool_response = await client.get(f"/work_pools/{work_pool.name}")
        assert work_pool_response.status_code == status.HTTP_200_OK
        assert (
            work_pool_response.json()["status"]
            == schemas.statuses.WorkPoolStatus.PAUSED.value
        )

        # Heartbeat a worker
        heartbeat_response = await client.post(
            f"/work_pools/{work_pool.name}/workers/heartbeat",
            json=dict(name="test-worker"),
        )
        assert heartbeat_response.status_code == status.HTTP_204_NO_CONTENT

        # Verify that the work pool is still paused
        work_pool_response = await client.get(f"/work_pools/{work_pool.name}")
        assert work_pool_response.status_code == status.HTTP_200_OK
        assert (
            work_pool_response.json()["status"]
            == schemas.statuses.WorkPoolStatus.PAUSED.value
        )

        assert_status_events(work_pool.name, ["prefect.work-pool.paused"])

    async def test_heartbeat_worker_requires_name(self, client, work_pool):
        response = await client.post(f"/work_pools/{work_pool.name}/workers/heartbeat")
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY, (
            response.text
        )
        assert b'"missing","loc":["body","name"]' in response.content

    async def test_heartbeat_worker_upserts_for_same_name(self, client, work_pool):
        for name in ["test-worker", "test-worker", "test-worker", "another-worker"]:
            await client.post(
                f"/work_pools/{work_pool.name}/workers/heartbeat",
                json=dict(name=name),
            )

        workers_response = await client.post(
            f"/work_pools/{work_pool.name}/workers/filter"
        )
        assert workers_response.status_code == status.HTTP_200_OK
        assert len(workers_response.json()) == 2

    async def test_heartbeat_worker_limit(self, client, work_pool):
        for name in ["test-worker", "test-worker", "test-worker", "another-worker"]:
            await client.post(
                f"/work_pools/{work_pool.name}/workers/heartbeat",
                json=dict(name=name),
            )

        workers_response = await client.post(
            f"/work_pools/{work_pool.name}/workers/filter",
            json=dict(limit=1),
        )
        assert workers_response.status_code == status.HTTP_200_OK
        assert len(workers_response.json()) == 1
        assert workers_response.json()[0]["name"] == "another-worker"

    async def test_heartbeat_accepts_heartbeat_interval(self, client, work_pool):
        await client.post(
            f"/work_pools/{work_pool.name}/workers/heartbeat",
            json=dict(name="test-worker", heartbeat_interval_seconds=60),
        )

        workers_response = await client.post(
            f"/work_pools/{work_pool.name}/workers/filter",
        )
        assert len(workers_response.json()) == 1
        assert workers_response.json()[0]["heartbeat_interval_seconds"] == 60

    async def test_worker_with_old_heartbeat_has_offline_status(
        self, client, work_pool, session, db
    ):
        now = datetime.now(timezone.utc)

        insert_stmt = db.queries.insert(db.Worker).values(
            name="old-worker",
            work_pool_id=work_pool.id,
            last_heartbeat_time=now - timedelta(minutes=5),
        )

        await session.execute(insert_stmt)
        await session.commit()

        workers_response = await client.post(
            f"/work_pools/{work_pool.name}/workers/filter",
        )
        assert len(workers_response.json()) == 1
        assert workers_response.json()[0]["status"] == "OFFLINE"

    async def test_worker_status_accounts_for_heartbeat_interval(
        self, client, work_pool, session, db
    ):
        """
        Worker status should use the heartbeat interval to determine if a worker is
        offline.

        This test sets an abnormally small heartbeat interval and then checks that the
        worker is still considered offline than it would by default.
        """
        now = datetime.now(timezone.utc)

        insert_stmt = db.queries.insert(db.Worker).values(
            name="old-worker",
            work_pool_id=work_pool.id,
            last_heartbeat_time=now - timedelta(seconds=10),
            heartbeat_interval_seconds=1,
        )

        await session.execute(insert_stmt)
        await session.commit()

        workers_response = await client.post(
            f"/work_pools/{work_pool.name}/workers/filter",
        )
        assert len(workers_response.json()) == 1
        assert workers_response.json()[0]["status"] == "OFFLINE"


class TestReadWorkers:
    @pytest.fixture
    async def setup_workers(self, session, db, work_pool):
        # Create an ONLINE worker via heartbeat
        await models.workers.worker_heartbeat(
            session=session,
            work_pool_id=work_pool.id,
            worker_name="online-worker",
        )

        insert_stmt = db.queries.insert(db.Worker).values(
            name="offline-worker",
            work_pool_id=work_pool.id,
            status="OFFLINE",
        )
        await session.execute(insert_stmt)

        await session.commit()

    async def test_read_workers(self, client, work_pool):
        response = await client.post(f"/work_pools/{work_pool.name}/workers/filter")
        assert response.status_code == status.HTTP_200_OK

    @pytest.mark.usefixtures("setup_workers")
    @pytest.mark.parametrize("worker_status", ["ONLINE", "OFFLINE"])
    async def test_read_workers_filter_by_status(
        self, client, work_pool, worker_status
    ):
        response = await client.post(
            f"/work_pools/{work_pool.name}/workers/filter",
            json=dict(workers=dict(status=dict(any_=[worker_status]))),
        )
        assert response.status_code == status.HTTP_200_OK, response.text
        assert len(data := response.json()) == 1, data
        assert data[0]["status"] == worker_status


class TestDeleteWorker:
    async def test_delete_worker(self, client, work_pool, session, db):
        work_pool_id = work_pool.id
        deleted_worker_name = "worker1"
        for i in range(2):
            insert_stmt = (db.queries.insert(db.Worker)).values(
                name=f"worker{i}",
                work_pool_id=work_pool_id,
                last_heartbeat_time=datetime.now(timezone.utc),
            )
            await session.execute(insert_stmt)
            await session.commit()

        response = await client.delete(
            f"/work_pools/{work_pool.name}/workers/{deleted_worker_name}"
        )
        assert response.status_code == status.HTTP_204_NO_CONTENT, response.text
        remaining_workers = await models.workers.read_workers(
            session=session,
            work_pool_id=work_pool_id,
        )
        assert deleted_worker_name not in map(lambda x: x.name, remaining_workers)

    async def test_nonexistent_worker(self, client, session, db):
        worker_name = "worker1"
        wp = await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(name="A"),
        )
        insert_stmt = (db.queries.insert(db.Worker)).values(
            name=worker_name,
            work_pool_id=wp.id,
            last_heartbeat_time=datetime.now(timezone.utc),
        )
        await session.execute(insert_stmt)
        await session.commit()

        response = await client.delete(f"/work_pools/{wp.name}/workers/does-not-exist")
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.text


class TestWorkPoolConcurrencyStatus:
    @pytest.fixture
    async def setup(
        self, session: AsyncSession, flow: prefect.server.database.orm_models.Flow
    ) -> dict:
        wp = await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(
                name="concurrency-pool", type="test", concurrency_limit=10
            ),
        )
        wq_a = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp.id,
            work_queue=schemas.actions.WorkQueueCreate(
                name="queue-a", concurrency_limit=5
            ),
        )
        wq_b = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp.id,
            work_queue=schemas.actions.WorkQueueCreate(name="queue-b"),
        )
        # Create running flow runs in queue-a
        for _ in range(2):
            await models.flow_runs.create_flow_run(
                session=session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    state=schemas.states.Running(),
                    work_queue_id=wq_a.id,
                ),
            )
        # Create a pending flow run in queue-b
        await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                state=schemas.states.Pending(),
                work_queue_id=wq_b.id,
            ),
        )
        # Create a cancelling flow run in queue-b (work-pool scheduler
        # does NOT count CANCELLING, so this should not appear)
        await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                state=schemas.states.Cancelling(),
                work_queue_id=wq_b.id,
            ),
        )
        # Create a completed flow run in queue-a (should NOT appear)
        await models.flow_runs.create_flow_run(
            session=session,
            flow_run=schemas.core.FlowRun(
                flow_id=flow.id,
                state=schemas.states.Completed(),
                work_queue_id=wq_a.id,
            ),
        )
        await session.commit()
        return {"work_pool": wp, "wq_a": wq_a, "wq_b": wq_b}

    async def test_happy_path(self, client: AsyncClient, setup: dict) -> None:
        wp = setup["work_pool"]
        response = await client.post(f"/work_pools/{wp.name}/concurrency_status")
        assert response.status_code == status.HTTP_200_OK, response.text
        data = response.json()
        assert data["active_slots"] == 3
        assert data["concurrency_limit"] == 10
        assert data["page"] == 1
        assert data["count"] >= 2

        queue_a = next(q for q in data["queues"] if q["queue_name"] == "queue-a")
        queue_b = next(q for q in data["queues"] if q["queue_name"] == "queue-b")
        assert queue_a["active_slots"] == 2
        assert queue_a["concurrency_limit"] == 5
        assert len(queue_a["flow_runs"]) == 2
        assert queue_a["flow_run_count"] == 2
        # queue-b has 1 pending (CANCELLING excluded by work-pool scheduler)
        assert queue_b["active_slots"] == 1
        assert len(queue_b["flow_runs"]) == 1

        # Verify flow run summary shape
        run = queue_a["flow_runs"][0]
        assert "id" in run
        assert "name" in run
        assert run["state_type"] == "RUNNING"
        assert run["state_name"] == "Running"

    async def test_response_shape_flow_run_summary(
        self, client: AsyncClient, setup: dict
    ) -> None:
        wp = setup["work_pool"]
        response = await client.post(f"/work_pools/{wp.name}/concurrency_status")
        data = response.json()
        for queue in data["queues"]:
            for run in queue["flow_runs"]:
                assert "state_timestamp" in run
                assert "time_in_current_state" in run
                assert "start_time" in run

    async def test_404_for_missing_pool(self, client: AsyncClient) -> None:
        response = await client.post("/work_pools/nonexistent-pool/concurrency_status")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    async def test_excludes_terminal_states(
        self, client: AsyncClient, setup: dict
    ) -> None:
        wp = setup["work_pool"]
        response = await client.post(f"/work_pools/{wp.name}/concurrency_status")
        data = response.json()
        all_state_types = [
            run["state_type"] for queue in data["queues"] for run in queue["flow_runs"]
        ]
        assert "COMPLETED" not in all_state_types
        assert "FAILED" not in all_state_types
        assert "CANCELLED" not in all_state_types
        assert "CANCELLING" not in all_state_types

    async def test_empty_pool(self, session: AsyncSession, client: AsyncClient) -> None:
        wp = await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(name="empty-pool", type="test"),
        )
        await session.commit()
        response = await client.post(f"/work_pools/{wp.name}/concurrency_status")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["active_slots"] == 0
        assert data["concurrency_limit"] is None
        assert data["page"] == 1
        assert data["count"] >= 0

    async def test_queue_pagination(self, client: AsyncClient, setup: dict) -> None:
        wp = setup["work_pool"]
        # Page 1, limit 1
        response = await client.post(
            f"/work_pools/{wp.name}/concurrency_status",
            json={"page": 1, "limit": 1},
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["queues"]) == 1
        assert data["page"] == 1
        assert data["limit"] == 1
        assert data["count"] >= 2
        assert data["pages"] >= 2
        # active_slots reflects total, not just this page
        assert data["active_slots"] == 3

        # Page 2, limit 1 — different queue
        response2 = await client.post(
            f"/work_pools/{wp.name}/concurrency_status",
            json={"page": 2, "limit": 1},
        )
        data2 = response2.json()
        assert len(data2["queues"]) == 1
        assert data2["page"] == 2
        assert data2["queues"][0]["queue_id"] != data["queues"][0]["queue_id"]

    async def test_page_beyond_results(self, client: AsyncClient, setup: dict) -> None:
        wp = setup["work_pool"]
        response = await client.post(
            f"/work_pools/{wp.name}/concurrency_status",
            json={"page": 999, "limit": 10},
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["queues"]) == 0
        assert data["page"] == 999
        assert data["active_slots"] == 3

    async def test_flow_run_limit(self, client: AsyncClient, setup: dict) -> None:
        wp = setup["work_pool"]
        response = await client.post(
            f"/work_pools/{wp.name}/concurrency_status",
            json={"flow_run_limit": 0},
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        queue_a = next(q for q in data["queues"] if q["queue_name"] == "queue-a")
        assert len(queue_a["flow_runs"]) == 0
        assert queue_a["active_slots"] == 2
        assert queue_a["flow_run_count"] == 2


class TestGetScheduledRuns:
    @pytest.fixture(autouse=True)
    async def setup(self, session, flow):
        """
        Creates:
        - Three different work pools ("A", "B", "C")
        - Three different queues in each pool ("AA", "AB", "AC", "BA", "BB", "BC", "CA", "CB", "CC")
        - One pending run, one running run, and 5 scheduled runs in each queue
        """

        # create three different work pools
        wp_a = await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(name="A"),
        )
        wp_b = await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(name="B"),
        )
        wp_c = await models.workers.create_work_pool(
            session=session,
            work_pool=schemas.actions.WorkPoolCreate(name="C"),
        )

        # create three different work queues for each config
        wq_aa = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp_a.id,
            work_queue=schemas.actions.WorkQueueCreate(name="AA"),
        )
        wq_ab = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp_a.id,
            work_queue=schemas.actions.WorkQueueCreate(name="AB"),
        )
        wq_ac = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp_a.id,
            work_queue=schemas.actions.WorkQueueCreate(name="AC"),
        )
        wq_ba = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp_b.id,
            work_queue=schemas.actions.WorkQueueCreate(name="BA"),
        )
        wq_bb = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp_b.id,
            work_queue=schemas.actions.WorkQueueCreate(name="BB"),
        )
        wq_bc = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp_b.id,
            work_queue=schemas.actions.WorkQueueCreate(name="BC"),
        )
        wq_ca = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp_c.id,
            work_queue=schemas.actions.WorkQueueCreate(name="CA"),
        )
        wq_cb = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp_c.id,
            work_queue=schemas.actions.WorkQueueCreate(name="CB"),
        )
        wq_cc = await models.workers.create_work_queue(
            session=session,
            work_pool_id=wp_c.id,
            work_queue=schemas.actions.WorkQueueCreate(name="CC"),
        )

        # create flow runs
        for wq in [wq_aa, wq_ab, wq_ac, wq_ba, wq_bb, wq_bc, wq_ca, wq_cb, wq_cc]:
            # create a running run
            await models.flow_runs.create_flow_run(
                session=session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    state=prefect.server.schemas.states.Running(),
                    work_queue_id=wq.id,
                ),
            )

            # create a pending run
            await models.flow_runs.create_flow_run(
                session=session,
                flow_run=schemas.core.FlowRun(
                    flow_id=flow.id,
                    state=prefect.server.schemas.states.Pending(),
                    work_queue_id=wq.id,
                ),
            )

            # create 5 scheduled runs from two hours ago to three hours in the future
            # we insert them in reverse order to ensure that sorting is taking
            # place (and not just returning the database order)
            for i in range(3, -2, -1):
                await models.flow_runs.create_flow_run(
                    session=session,
                    flow_run=schemas.core.FlowRun(
                        flow_id=flow.id,
                        state=prefect.server.schemas.states.Scheduled(
                            scheduled_time=datetime.now(timezone.utc)
                            + timedelta(hours=i)
                        ),
                        work_queue_id=wq.id,
                    ),
                )
        await session.commit()

        return dict(
            work_pools=dict(wp_a=wp_a, wp_b=wp_b, wp_c=wp_c),
            work_queues=dict(
                wq_aa=wq_aa,
                wq_ab=wq_ab,
                wq_ac=wq_ac,
                wq_ba=wq_ba,
                wq_bb=wq_bb,
                wq_bc=wq_bc,
                wq_ca=wq_ca,
                wq_cb=wq_cb,
                wq_cc=wq_cc,
            ),
        )

    @pytest.fixture
    def work_pools(self, setup):
        return setup["work_pools"]

    @pytest.fixture
    def work_queues(self, setup):
        return setup["work_queues"]

    @pytest.fixture
    async def deployment(self, setup, session, flow):
        deployment = await models.deployments.create_deployment(
            session=session,
            deployment=schemas.core.Deployment(
                name="My Deployment",
                tags=["test"],
                flow_id=flow.id,
                work_queue_id=setup["work_queues"]["wq_aa"].id,
            ),
        )
        await session.commit()
        return deployment

    async def test_get_all_runs(self, hosted_api_client, work_pools):
        response = await hosted_api_client.post(
            f"/work_pools/{work_pools['wp_a'].name}/get_scheduled_flow_runs",
        )
        assert response.status_code == status.HTTP_200_OK, response.text

        data = parse_obj_as(
            List[schemas.responses.WorkerFlowRunResponse], response.json()
        )
        assert len(data) == 15

        # runs are not sorted by time because they're sorted by queue priority
        assert data != sorted(data, key=lambda r: r.flow_run.next_scheduled_start_time)

    async def test_get_all_runs_limit(self, hosted_api_client, work_pools):
        response = await hosted_api_client.post(
            f"/work_pools/{work_pools['wp_a'].name}/get_scheduled_flow_runs",
            json=dict(limit=7),
        )

        data = parse_obj_as(
            List[schemas.responses.WorkerFlowRunResponse], response.json()
        )
        assert len(data) == 7

    async def test_get_all_runs_wq_aa(self, hosted_api_client, work_pools, work_queues):
        response = await hosted_api_client.post(
            f"/work_pools/{work_pools['wp_a'].name}/get_scheduled_flow_runs",
            json=dict(work_queue_names=[work_queues["wq_aa"].name]),
        )

        data = parse_obj_as(
            List[schemas.responses.WorkerFlowRunResponse], response.json()
        )
        assert len(data) == 5

    async def test_get_all_runs_wq_aa_wq_ab(
        self, hosted_api_client, work_pools, work_queues
    ):
        response = await hosted_api_client.post(
            f"/work_pools/{work_pools['wp_a'].name}/get_scheduled_flow_runs",
            json=dict(
                work_queue_names=[
                    work_queues["wq_aa"].name,
                    work_queues["wq_ab"].name,
                ]
            ),
        )

        data = parse_obj_as(
            List[schemas.responses.WorkerFlowRunResponse], response.json()
        )
        assert len(data) == 10

    async def test_get_all_runs_wq_ba_wrong_pool(
        self, hosted_api_client, work_pools, work_queues
    ):
        response = await hosted_api_client.post(
            f"/work_pools/{work_pools['wp_a'].name}/get_scheduled_flow_runs",
            json=dict(work_queue_names=[work_queues["wq_ba"].name]),
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.text

    async def test_get_all_runs_scheduled_before(
        self, hosted_api_client, work_pools, work_queues
    ):
        response = await hosted_api_client.post(
            f"/work_pools/{work_pools['wp_a'].name}/get_scheduled_flow_runs",
            json=dict(scheduled_before=datetime.now(timezone.utc).isoformat()),
        )

        data = parse_obj_as(
            List[schemas.responses.WorkerFlowRunResponse], response.json()
        )
        assert len(data) == 6

    async def test_get_all_runs_scheduled_after(self, hosted_api_client, work_pools):
        response = await hosted_api_client.post(
            f"/work_pools/{work_pools['wp_a'].name}/get_scheduled_flow_runs",
            json=dict(scheduled_after=datetime.now(timezone.utc).isoformat()),
        )

        data = parse_obj_as(
            List[schemas.responses.WorkerFlowRunResponse], response.json()
        )
        assert len(data) == 9

    async def test_get_all_runs_scheduled_before_and_after(
        self, hosted_api_client, work_pools
    ):
        response = await hosted_api_client.post(
            f"/work_pools/{work_pools['wp_a'].name}/get_scheduled_flow_runs",
            json=dict(
                scheduled_before=str(datetime.now(timezone.utc) - timedelta(hours=1)),
                scheduled_after=str(datetime.now(timezone.utc)),
            ),
        )

        data = parse_obj_as(
            List[schemas.responses.WorkerFlowRunResponse], response.json()
        )
        assert len(data) == 0

    async def test_updates_last_polled_on_a_single_work_queue(
        self, hosted_api_client, work_queues, work_pools
    ):
        now = datetime.now(timezone.utc)
        poll_response = await hosted_api_client.post(
            f"/work_pools/{work_pools['wp_a'].name}/get_scheduled_flow_runs",
            json=dict(work_queue_names=[work_queues["wq_aa"].name]),
        )
        assert poll_response.status_code == status.HTTP_200_OK

        work_queue_response = await hosted_api_client.get(
            f"/work_pools/{work_pools['wp_a'].name}/queues/{work_queues['wq_aa'].name}"
        )
        assert work_queue_response.status_code == status.HTTP_200_OK

        work_queue = parse_obj_as(WorkQueue, work_queue_response.json())

        async for attempt in retry_asserts(max_attempts=10, delay=0.5):
            with attempt:
                work_queues_response = await hosted_api_client.post(
                    f"/work_pools/{work_pools['wp_a'].name}/queues/filter"
                )
                assert work_queues_response.status_code == status.HTTP_200_OK

                work_queues = parse_obj_as(List[WorkQueue], work_queues_response.json())

                for work_queue in work_queues:
                    if work_queue.name == "AA":
                        assert work_queue.last_polled is not None
                        assert work_queue.last_polled > now
                    else:
                        assert work_queue.last_polled is None

    async def test_updates_last_polled_on_a_multiple_work_queues(
        self, hosted_api_client, work_queues, work_pools
    ):
        now = datetime.now(timezone.utc)
        poll_response = await hosted_api_client.post(
            f"/work_pools/{work_pools['wp_a'].name}/get_scheduled_flow_runs",
            json=dict(
                work_queue_names=[
                    work_queues["wq_aa"].name,
                    work_queues["wq_ab"].name,
                ]
            ),
        )
        assert poll_response.status_code == status.HTTP_200_OK

        async for attempt in retry_asserts(max_attempts=10, delay=0.5):
            with attempt:
                work_queues_response = await hosted_api_client.post(
                    f"/work_pools/{work_pools['wp_a'].name}/queues/filter"
                )
                assert work_queues_response.status_code == status.HTTP_200_OK

                work_queues = parse_obj_as(List[WorkQueue], work_queues_response.json())

                for work_queue in work_queues:
                    if work_queue.name == "AA" or work_queue.name == "AB":
                        assert work_queue.last_polled is not None
                        assert work_queue.last_polled > now
                    else:
                        assert work_queue.last_polled is None

    async def test_updates_last_polled_on_a_full_work_pool(
        self, hosted_api_client, session, work_queues, work_pools
    ):
        work_pool = work_pools["wp_a"]
        work_queues["wq_aa"].status = WorkQueueStatus.NOT_READY
        work_queues["wq_ab"].status = WorkQueueStatus.PAUSED
        work_queues["wq_ac"].status = WorkQueueStatus.READY
        await session.commit()

        now = datetime.now(timezone.utc)
        poll_response = await hosted_api_client.post(
            f"/work_pools/{work_pool.name}/get_scheduled_flow_runs",
        )
        assert poll_response.status_code == status.HTTP_200_OK

        async for attempt in retry_asserts(max_attempts=10, delay=0.5):
            with attempt:
                work_queues_response = await hosted_api_client.post(
                    f"/work_pools/{work_pool.name}/queues/filter"
                )
                assert work_queues_response.status_code == status.HTTP_200_OK

                work_queues = parse_obj_as(List[WorkQueue], work_queues_response.json())

                for work_queue in work_queues:
                    assert work_queue.last_polled is not None, (
                        "Work queue should have updated last_polled"
                    )
                    assert work_queue.last_polled > now

    async def test_updates_statuses_on_a_full_work_pool(
        self,
        hosted_api_client,
        session,
        work_queues,
        work_pools,
        flow,
    ):
        async def create_deployment_for_work_queue(work_queue_id):
            return await models.deployments.create_deployment(
                session=session,
                deployment=schemas.core.Deployment(
                    name="My Deployment",
                    tags=["test"],
                    flow_id=flow.id,
                    work_queue_id=work_queue_id,
                ),
            )

        work_pool = work_pools["wp_a"]

        wq_not_ready = work_queues["wq_aa"]
        wq_not_ready.status = WorkQueueStatus.NOT_READY

        wq_paused = work_queues["wq_ab"]
        wq_paused.status = WorkQueueStatus.PAUSED

        wq_ready = work_queues["wq_ac"]
        wq_ready.status = WorkQueueStatus.READY

        deployments = [
            await create_deployment_for_work_queue(wq.id)
            for wq in (wq_not_ready, wq_paused, wq_ready)
        ]

        await session.commit()

        poll_response = await hosted_api_client.post(
            f"/work_pools/{work_pool.name}/get_scheduled_flow_runs",
        )
        assert poll_response.status_code == status.HTTP_200_OK

        async for attempt in retry_asserts(max_attempts=10, delay=0.5):
            with attempt:
                work_queues_response = await hosted_api_client.post(
                    f"/work_pools/{work_pool.name}/queues/filter"
                )
                assert work_queues_response.status_code == status.HTTP_200_OK

                work_queues = parse_obj_as(List[WorkQueue], work_queues_response.json())

                for work_queue in work_queues:
                    if work_queue.id == wq_not_ready.id:
                        assert work_queue.status == WorkQueueStatus.READY
                    elif work_queue.id == wq_paused.id:
                        # paused work queues should stay paused
                        assert work_queue.status == WorkQueueStatus.PAUSED
                    elif work_queue.id == wq_ready.id:
                        assert work_queue.status == WorkQueueStatus.READY

        async for attempt in retry_asserts(max_attempts=10, delay=0.5):
            with attempt:
                for deployment in deployments:
                    await session.refresh(deployment)
                    assert deployment.status == DeploymentStatus.READY

    async def test_ensure_deployments_associated_with_work_pool_have_deployment_status_of_ready(
        self, hosted_api_client, work_pools, deployment
    ):
        assert deployment.last_polled is None
        deployment_response = await hosted_api_client.get(
            f"/deployments/{deployment.id}"
        )
        assert deployment_response.status_code == status.HTTP_200_OK
        assert deployment_response.json()["status"] == "NOT_READY"

        # trigger a poll of the work queue, which should update the deployment status
        deployment_work_pool_name = work_pools["wp_a"].name
        # Use a longer retry window to account for eventual consistency under CI load
        async for attempt in retry_asserts(max_attempts=20, delay=1.0):
            with attempt:
                queue_response = await hosted_api_client.post(
                    f"/work_pools/{deployment_work_pool_name}/get_scheduled_flow_runs",
                )
                assert queue_response.status_code == status.HTTP_200_OK

                # get the updated deployment
                updated_deployment_response = await hosted_api_client.get(
                    f"/deployments/{deployment.id}"
                )
                assert updated_deployment_response.status_code == status.HTTP_200_OK
                assert updated_deployment_response.json()["status"] == "READY"
