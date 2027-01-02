"""Tests for async_dispatch migration in prefect-azure blob_storage."""

import asyncio
import inspect
from collections.abc import Coroutine
from io import BytesIO
from pathlib import Path
from typing import get_type_hints
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from azure.core.exceptions import ResourceNotFoundError
from prefect_azure.blob_storage import AzureBlobStorageContainer
from prefect_azure.credentials import AzureBlobStorageCredentials

from prefect import flow

MIGRATED_METHODS = [
    ("download_folder_to_path", "adownload_folder_to_path"),
    ("download_object_to_file_object", "adownload_object_to_file_object"),
    ("download_object_to_path", "adownload_object_to_path"),
    ("upload_from_file_object", "aupload_from_file_object"),
    ("upload_from_path", "aupload_from_path"),
    ("upload_from_folder", "aupload_from_folder"),
    ("get_directory", "aget_directory"),
    ("put_directory", "aput_directory"),
    ("read_path", "aread_path"),
    ("write_path", "awrite_path"),
    ("list_blobs", "alist_blobs"),
]


class TestAzureBlobStorageContainerAsyncDispatchMetadata:
    """Verify explicit async methods, .aio compatibility, and clean return annotations."""

    @pytest.mark.parametrize(("sync_name", "async_name"), MIGRATED_METHODS)
    def test_async_method_and_aio_alias_exposed(self, sync_name, async_name):
        async_method = getattr(AzureBlobStorageContainer, async_name)
        sync_method = getattr(AzureBlobStorageContainer, sync_name)

        assert inspect.iscoroutinefunction(async_method)
        assert sync_method.aio is async_method

    @pytest.mark.parametrize(
        ("method_name", "expected_return"),
        [
            ("adownload_folder_to_path", Path),
            ("download_folder_to_path", Path),
            ("adownload_object_to_path", Path),
            ("download_object_to_path", Path),
            ("aupload_from_file_object", str),
            ("upload_from_file_object", str),
            ("aupload_from_path", str),
            ("upload_from_path", str),
            ("aupload_from_folder", str),
            ("upload_from_folder", str),
            ("aread_path", bytes),
            ("read_path", bytes),
            ("alist_blobs", list[str]),
            ("list_blobs", list[str]),
        ],
    )
    def test_return_type_annotations_are_not_coroutines(
        self, method_name, expected_return
    ):
        method = getattr(AzureBlobStorageContainer, method_name)
        hints = get_type_hints(method)
        return_hint = hints["return"]
        assert return_hint is not Coroutine
        assert getattr(return_hint, "__origin__", None) is not Coroutine
        if method_name in ("alist_blobs", "list_blobs"):
            assert list(getattr(return_hint, "__args__", ())) == [str]
        else:
            assert return_hint is expected_return


class TestAzureBlobStorageContainerSyncAndAsyncDispatch:
    """Verify sync contexts return values directly and async contexts await cleanly."""

    def test_list_blobs_sync_context_returns_list_not_coroutine(
        self, mock_blob_storage_credentials
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )

        @flow
        def sync_flow():
            result = container.list_blobs()
            assert not isinstance(result, Coroutine)
            return result

        assert sync_flow() == ["folder/prefect.txt"]

    async def test_list_blobs_async_flow_and_direct_async_method(
        self, mock_blob_storage_credentials
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )

        @flow
        async def async_flow():
            via_dispatch = await container.list_blobs()
            via_explicit = await container.alist_blobs()
            return via_dispatch, via_explicit

        via_dispatch, via_explicit = await async_flow()
        assert via_dispatch == ["folder/prefect.txt"]
        assert via_explicit == ["folder/prefect.txt"]

    async def test_sync_flow_called_from_async_context_returns_value(
        self, mock_blob_storage_credentials
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )

        @flow
        def sync_flow():
            result = container.list_blobs()
            assert not isinstance(result, Coroutine)
            return result

        assert sync_flow() == ["folder/prefect.txt"]

    async def test_force_sync_and_force_async_overrides(
        self, mock_blob_storage_credentials
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )

        forced_sync = container.list_blobs(_sync=True)
        assert not isinstance(forced_sync, Coroutine)
        assert forced_sync == ["folder/prefect.txt"]

        forced_async = container.list_blobs(_sync=False)
        assert isinstance(forced_async, Coroutine)
        assert await forced_async == ["folder/prefect.txt"]

    def test_upload_and_download_object_sync_flow(
        self, mock_blob_storage_credentials, tmp_path
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        src_file = tmp_path / "source.txt"
        src_file.write_bytes(b"sync-upload-data")
        dst_file = tmp_path / "downloaded.txt"

        @flow
        def sync_flow():
            uploaded_from_path = container.upload_from_path(src_file, "sync-path.txt")
            assert not isinstance(uploaded_from_path, Coroutine)

            uploaded_from_obj = container.upload_from_file_object(
                BytesIO(b"sync-stream-data"), "sync-stream.txt"
            )
            assert not isinstance(uploaded_from_obj, Coroutine)

            downloaded_path = container.download_object_to_path(
                "sync-path.txt", dst_file
            )
            assert not isinstance(downloaded_path, Coroutine)

            buf = BytesIO()
            downloaded_obj = container.download_object_to_file_object(
                "sync-stream.txt", buf
            )
            assert not isinstance(downloaded_obj, Coroutine)
            return (
                uploaded_from_path,
                uploaded_from_obj,
                downloaded_path,
                buf.getvalue(),
            )

        uploaded_from_path, uploaded_from_obj, downloaded_path, streamed_bytes = (
            sync_flow()
        )
        assert uploaded_from_path == "sync-path.txt"
        assert uploaded_from_obj == "sync-stream.txt"
        assert downloaded_path == dst_file
        assert dst_file.read_bytes() == b"sync-upload-data"
        assert streamed_bytes == b"sync-stream-data"

    def test_read_and_write_path_sync_flow(self, mock_blob_storage_credentials):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )

        @flow
        def sync_flow():
            write_result = container.write_path("sync-rw.txt", b"hello-sync")
            assert not isinstance(write_result, Coroutine)
            read_result = container.read_path("sync-rw.txt")
            assert not isinstance(read_result, Coroutine)
            return read_result

        assert sync_flow() == b"hello-sync"

    def test_folder_and_directory_methods_sync_flow(
        self, mock_blob_storage_credentials, tmp_path
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        local_src = tmp_path / "src"
        local_src.mkdir()
        (local_src / "a.txt").write_bytes(b"alpha")
        local_dl = tmp_path / "dl"
        local_dir = tmp_path / "dir"

        @flow
        def sync_flow():
            upload_res = container.upload_from_folder(local_src, "sync-folder")
            assert not isinstance(upload_res, Coroutine)

            download_res = container.download_folder_to_path("folder", local_dl)
            assert not isinstance(download_res, Coroutine)

            get_res = container.get_directory("folder", str(local_dir))
            assert not isinstance(get_res, Coroutine)

            put_res = container.put_directory(
                local_path=str(local_src), to_path="sync-put"
            )
            assert not isinstance(put_res, Coroutine)
            return upload_res, download_res

        upload_res, download_res = sync_flow()
        assert upload_res == "sync-folder"
        assert download_res == local_dl
        assert (local_dl / "prefect.txt").read_bytes() == b"prefect_works"
        assert (local_dir / "prefect.txt").read_bytes() == b"prefect_works"

    async def test_async_methods_delegate_to_explicit_async_siblings(self, tmp_path):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=AzureBlobStorageCredentials(connection_string="mock"),
        )
        (tmp_path / "item.txt").write_bytes(b"payload")

        with patch.object(
            AzureBlobStorageContainer,
            "adownload_folder_to_path",
            new_callable=AsyncMock,
        ) as mock_dl_folder:
            await container.aget_directory("remote", "local")
            mock_dl_folder.assert_awaited_once_with("remote", "local")

        with patch.object(
            AzureBlobStorageContainer, "awrite_path", new_callable=AsyncMock
        ) as mock_write:
            await container.aput_directory(local_path=str(tmp_path), to_path="dest")
            mock_write.assert_awaited_once_with("dest/item.txt", content=b"payload")

        with patch.object(
            AzureBlobStorageContainer,
            "adownload_object_to_file_object",
            new_callable=AsyncMock,
        ) as mock_dl_obj:
            result = await container.aread_path("item.txt")
            assert result == b""
            mock_dl_obj.assert_awaited_once()

        with patch.object(
            AzureBlobStorageContainer,
            "aupload_from_file_object",
            new_callable=AsyncMock,
        ) as mock_upload_obj:
            await container.awrite_path("item.txt", b"payload")
            mock_upload_obj.assert_awaited_once()
            assert mock_upload_obj.await_args.args[1] == "item.txt"
            assert mock_upload_obj.await_args.kwargs == {"overwrite": True}

    def test_sync_call_propagates_wrapped_resource_not_found(self):
        missing_client = MagicMock()
        missing_client.__aenter__ = AsyncMock(return_value=missing_client)
        missing_client.__aexit__ = AsyncMock(return_value=False)
        missing_error = ResourceNotFoundError("not found")
        missing_error.reason = "ContainerNotFound"
        missing_client.download_blob = AsyncMock(side_effect=missing_error)

        creds = AzureBlobStorageCredentials(connection_string="mock")
        creds.get_blob_client = MagicMock(return_value=missing_client)
        container = AzureBlobStorageContainer(
            container_name="missing-container",
            credentials=creds,
        )

        with pytest.raises(RuntimeError, match="missing-container: ContainerNotFound"):
            container.read_path("missing.txt")

    def test_aio_call_runs_explicit_async_method(self, mock_blob_storage_credentials):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        coro = container.list_blobs.aio(container)
        assert isinstance(coro, Coroutine)
        assert asyncio.run(coro) == ["folder/prefect.txt"]
