from uuid import uuid4

import httpx2
import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

import prefect
from prefect.blocks.core import Block
from prefect.blocks.system import Secret
from prefect.filesystems import LocalFileSystem
from prefect.server import models, schemas
from prefect.server.models.block_registration import (
    register_block_schema,
    register_block_type,
)
from prefect.settings import temporary_settings

pytestmark = pytest.mark.clear_db


async def create_server_block_document(
    session: AsyncSession,
    block: Block,
    name: str,
) -> str:
    block_type_id = await register_block_type(
        session=session,
        block_type=block._to_block_type(),
    )
    block_schema_id = await register_block_schema(
        session=session,
        block_schema=block._to_block_schema(block_type_id=block_type_id),
    )
    block_document = block._to_block_document(
        name=name,
        block_schema_id=block_schema_id,
        block_type_id=block_type_id,
        include_secrets=True,
    )

    created_block_document = await models.block_documents.create_block_document(
        session=session,
        block_document=schemas.actions.BlockDocumentCreate(
            name=block_document.name,
            data=block_document.data,
            block_schema_id=block_document.block_schema_id,
            block_type_id=block_document.block_type_id,
            is_anonymous=block_document.is_anonymous,
        ),
    )
    await session.commit()

    return str(created_block_document.id)


async def test_version(client: httpx2.AsyncClient) -> None:
    response = await client.get("/admin/version")
    assert response.status_code == status.HTTP_200_OK
    assert prefect.__version__
    assert response.json() == prefect.__version__


class TestSettings:
    async def test_read_settings(self, client: httpx2.AsyncClient) -> None:
        from prefect.settings import Settings, get_current_settings

        response = await client.get("/admin/settings")
        assert response.status_code == status.HTTP_200_OK
        parsed_settings = Settings.model_validate(response.json())
        prefect_settings = get_current_settings()

        assert parsed_settings.model_dump(mode="json") == prefect_settings.model_dump(
            mode="json"
        )

    async def test_read_settings_masks_docket_url(self, client: httpx2.AsyncClient):
        with temporary_settings(
            {"server.docket.url": "redis://user:password@redis.example.invalid:6379/0"}
        ):
            response = await client.get("/admin/settings")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["server"]["docket"]["url"] == "**********"


class TestServerDefaultResultStorage:
    async def test_read_server_default_result_storage_when_unset(
        self, client: httpx2.AsyncClient
    ) -> None:
        response = await client.get("/admin/storage")

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"default_result_storage_block_id": None}

    async def test_update_and_clear_server_default_result_storage(
        self, client: httpx2.AsyncClient, session: AsyncSession
    ) -> None:
        block_document_id = await create_server_block_document(
            session=session,
            block=LocalFileSystem(basepath="/tmp"),
            name=f"result-storage-{uuid4()}",
        )

        update_response = await client.put(
            "/admin/storage",
            json={"default_result_storage_block_id": block_document_id},
        )
        assert update_response.status_code == status.HTTP_200_OK
        assert update_response.json() == {
            "default_result_storage_block_id": block_document_id
        }

        read_response = await client.get("/admin/storage")
        assert read_response.status_code == status.HTTP_200_OK
        assert read_response.json() == {
            "default_result_storage_block_id": block_document_id
        }

        clear_response = await client.delete("/admin/storage")
        assert clear_response.status_code == status.HTTP_204_NO_CONTENT

        read_cleared_response = await client.get("/admin/storage")
        assert read_cleared_response.status_code == status.HTTP_200_OK
        assert read_cleared_response.json() == {"default_result_storage_block_id": None}

    async def test_update_server_default_result_storage_rejects_missing_block_document(
        self, client: httpx2.AsyncClient
    ) -> None:
        block_document_id = str(uuid4())

        response = await client.put(
            "/admin/storage",
            json={"default_result_storage_block_id": block_document_id},
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json() == {
            "detail": f"Block document {block_document_id} not found."
        }

    async def test_update_server_default_result_storage_requires_block_document_id(
        self, client: httpx2.AsyncClient
    ) -> None:
        response = await client.put("/admin/storage", json={})

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    async def test_update_server_default_result_storage_rejects_non_storage_block(
        self, client: httpx2.AsyncClient, session: AsyncSession
    ) -> None:
        block_document_id = await create_server_block_document(
            session=session,
            block=Secret(value="super-secret"),
            name=f"not-storage-{uuid4()}",
        )

        response = await client.put(
            "/admin/storage",
            json={"default_result_storage_block_id": block_document_id},
        )

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert response.json() == {
            "detail": (
                f"Block document {block_document_id} cannot be used for result storage."
            )
        }
