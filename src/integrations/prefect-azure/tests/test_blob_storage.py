import stat
import uuid
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from azure.core.exceptions import ResourceExistsError
from prefect_azure.blob_storage import (
    AzureBlobStorageContainer,
    blob_storage_download,
    blob_storage_list,
    blob_storage_upload,
)
from prefect_azure.credentials import AzureBlobStorageCredentials

from prefect import flow


async def test_blob_storage_download_flow(blob_storage_credentials):
    @flow
    async def blob_storage_download_flow():
        return await blob_storage_download(
            container="prefect",
            blob="prefect.txt",
            blob_storage_credentials=blob_storage_credentials,
        )

    data = await blob_storage_download_flow()
    assert data.decode() == "prefect_works"


def is_valid_uuid(val):
    try:
        uuid.UUID(str(val))
        return True
    except ValueError:
        return False


@pytest.mark.parametrize("blob_expected", [None, "prefect.txt", "prefect_new.txt"])
async def test_blob_storage_upload_flow(blob_expected, blob_storage_credentials):
    @flow
    async def blob_storage_upload_flow():
        return await blob_storage_upload(
            b"prefect_works",
            container="prefect",
            blob=blob_expected,
            overwrite=True,
            blob_storage_credentials=blob_storage_credentials,
        )

    blob_result = await blob_storage_upload_flow()
    if blob_expected is None:
        is_valid_uuid(blob_expected)
    else:
        assert blob_expected == blob_result


async def test_blob_storage_upload_blob_exists_flow(
    blob_storage_credentials,
):
    @flow
    async def blob_storage_upload_flow():
        return await blob_storage_upload(
            b"prefect_works",
            container="prefect",
            blob="prefect.txt",
            overwrite=False,
            blob_storage_credentials=blob_storage_credentials,
        )

    with pytest.raises(ResourceExistsError):
        (await blob_storage_upload_flow())


async def test_blob_storage_list_flow(blob_storage_credentials):
    @flow
    async def blob_storage_list_flow():
        return await blob_storage_list(
            container="prefect",
            blob_storage_credentials=blob_storage_credentials,
        )

    blobs = await blob_storage_list_flow()
    assert blobs == [
        {"name": "fakefolder", "metadata": None},
        *[{"name": f"fakefolder/file{i}", "metadata": None} for i in range(4)],
    ]


async def test_blob_storage_list_flow_with_name(blob_storage_credentials):
    @flow
    async def blob_storage_list_flow():
        return await blob_storage_list(
            container="prefect",
            blob_storage_credentials=blob_storage_credentials,
            name_starts_with="fakefolder/",
        )

    blobs = await blob_storage_list_flow()
    assert blobs == [
        {"name": f"fakefolder/file{i}", "metadata": None} for i in range(4)
    ]


async def test_blob_storage_list_flow_with_include(blob_storage_credentials):
    @flow
    async def blob_storage_list_flow():
        return await blob_storage_list(
            container="prefect",
            blob_storage_credentials=blob_storage_credentials,
            include=["metadata"],
        )

    blobs = await blob_storage_list_flow()
    assert len(blobs) == 5
    for blob_data in blobs:
        assert isinstance(blob_data["metadata"], dict)


class TestAzureBlobStorageContainer:
    async def test_download_folder_to_path(
        self, mock_blob_storage_credentials, tmp_path
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        await container.download_folder_to_path("folder", tmp_path / "folder")

        assert (tmp_path / "folder").exists()
        assert (tmp_path / "folder" / "prefect.txt").exists()
        with open(tmp_path / "folder" / "prefect.txt", "rb") as f:
            assert f.read() == b"prefect_works"

    async def test_download_object_to_file_object(
        self, mock_blob_storage_credentials, tmp_path
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        file_path = tmp_path / "file.txt"
        with open(file_path, "wb") as f:
            await container.download_object_to_file_object(
                from_path="prefect.txt", to_file_object=f
            )

        assert file_path.exists()
        with open(file_path, "rb") as f:
            assert f.read() == b"prefect_works"

    async def test_download_object_to_path(
        self, mock_blob_storage_credentials, tmp_path
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        from_path = "prefect.txt"
        to_path = tmp_path / "file.txt"

        await container.download_object_to_path(from_path, to_path)

        assert to_path.exists()
        with open(to_path, "rb") as f:
            assert f.read() == b"prefect_works"

    async def test_upload_from_file_object(
        self, mock_blob_storage_credentials, tmp_path
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        file_content = b"prefect_works_again"
        file_object = BytesIO(file_content)
        to_path = "object"

        uploaded_path = await container.upload_from_file_object(
            from_file_object=file_object,
            to_path=to_path,
        )

        assert uploaded_path == to_path

        await container.download_object_to_path("object", tmp_path / "file.txt")

        with open(tmp_path / "file.txt", "rb") as f:
            assert f.read() == b"prefect_works_again"

    async def test_upload_from_path(self, mock_blob_storage_credentials, tmp_path):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        from_path = tmp_path / "file.txt"
        to_path = "object-from-path"

        with open(from_path, "wb") as f:
            f.write(b"prefect_works_yet_again")

        uploaded_path = await container.upload_from_path(
            from_path=from_path,
            to_path=to_path,
        )

        assert uploaded_path == to_path

        await container.download_object_to_path(to_path, tmp_path / "file.txt")

        with open(tmp_path / "file.txt", "rb") as f:
            assert f.read() == b"prefect_works_yet_again"

    async def test_upload_from_folder(
        self, mock_blob_storage_credentials, tmp_path: Path
    ):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        from_folder = tmp_path / "local_folder"
        from_folder.mkdir(parents=True, exist_ok=True)
        to_folder = "folder"

        file1_path = from_folder / "file1.txt"
        file2_path = from_folder / "file2.txt"
        file1_path.write_bytes(b"file1_content")
        file2_path.write_bytes(b"file2_content")

        await container.upload_from_folder(
            from_folder=from_folder,
            to_folder=to_folder,
        )

        await container.download_object_to_path(
            "folder/file1.txt", tmp_path / "read_file1.txt"
        )

        with open(tmp_path / "read_file1.txt", "rb") as f:
            assert f.read() == b"file1_content"

        await container.download_object_to_path(
            "folder/file2.txt", tmp_path / "read_file2.txt"
        )

        with open(tmp_path / "read_file2.txt", "rb") as f:
            assert f.read() == b"file2_content"

    async def test_get_directory(slef, mock_blob_storage_credentials, tmp_path):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        from_path = "folder"
        local_path = str(tmp_path / "local_directory")

        await container.get_directory(from_path, local_path)

        assert (tmp_path / "local_directory").exists()
        assert (tmp_path / "local_directory" / "prefect.txt").exists()
        with open(tmp_path / "local_directory" / "prefect.txt", "rb") as f:
            assert f.read() == b"prefect_works"

    async def test_put_directory_skips_special_files(
        self, mock_blob_storage_credentials, tmp_path, monkeypatch
    ):
        (tmp_path / "data.txt").write_bytes(b"data")
        special = tmp_path / "local.sock"
        special.touch()
        original_stat = Path.stat

        def stat_entry(path, *args, **kwargs):
            if path == special:
                return Mock(st_mode=stat.S_IFSOCK)
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat_entry)
        container = AzureBlobStorageContainer(
            container_name="container", credentials=mock_blob_storage_credentials
        )
        with patch.object(
            AzureBlobStorageContainer, "awrite_path", new_callable=AsyncMock
        ) as write:
            await container.put_directory(local_path=str(tmp_path))
            write.assert_awaited_once_with("data.txt", content=b"data")

    async def test_put_directory(self, mock_blob_storage_credentials, tmp_path):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        local_path = tmp_path / "local_directory"
        to_path = "destination_directory"

        local_path.mkdir()
        file1_path = local_path / "file1.txt"
        file2_path = local_path / "file2.txt"
        file1_path.write_bytes(b"file1_content")
        file2_path.write_bytes(b"file2_content")

        await container.put_directory(local_path=str(local_path), to_path=to_path)

        await container.download_object_to_path(
            "destination_directory/file1.txt", tmp_path / "read_file1.txt"
        )
        with open(tmp_path / "read_file1.txt", "rb") as f:
            assert f.read() == b"file1_content"

        await container.download_object_to_path(
            "destination_directory/file2.txt", tmp_path / "read_file2.txt"
        )
        with open(tmp_path / "read_file2.txt", "rb") as f:
            assert f.read() == b"file2_content"

    async def test_read_path(self, mock_blob_storage_credentials):
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )
        path = "file.txt"
        file_content = b"prefect_works"
        await container.upload_from_file_object(BytesIO(file_content), path)

        result = await container.read_path(path)

        assert result == file_content

    async def test_blob_storage_write_path(self, mock_blob_storage_credentials):
        container = AzureBlobStorageContainer(
            container_name="prefect",
            credentials=mock_blob_storage_credentials,
        )
        await container.write_path("prefect-write-path.txt", b"write_path_works")

        result = await container.read_path("prefect-write-path.txt")

        assert result == b"write_path_works"

    async def test_blob_storage_write_path_overwrites_existing(
        self, mock_blob_storage_credentials
    ):
        # Regression test for #19411: writing to an existing key (e.g. when a
        # task runs with `refresh_cache=True`) must overwrite the blob instead
        # of raising `ResourceExistsError`.
        container = AzureBlobStorageContainer(
            container_name="prefect",
            credentials=mock_blob_storage_credentials,
        )
        await container.write_path("prefect-write-path.txt", b"original")
        await container.write_path("prefect-write-path.txt", b"overwritten")

        result = await container.read_path("prefect-write-path.txt")

        assert result == b"overwritten"

    async def test_list_blobs(self, mock_blob_storage_credentials):
        blob_container = AzureBlobStorageContainer(
            container_name="container",
            credentials=mock_blob_storage_credentials,
        )

        blob_result = await blob_container.list_blobs()

        assert sorted(blob_result) == ["folder/prefect.txt"]


class TestAzureBlobStorageContainerFolderPrefixBoundary:
    """Regression tests for sibling-prefix isolation in Azure folder downloads."""

    @staticmethod
    def _make_credentials():
        objects = {
            "flows/": b"",
            "flows/flow.py": b"flows",
            "flows/sub/flow.py": b"nested",
            "flows-old/flow.py": b"sibling-folder",
            "flows.py": b"sibling-file",
            "root.py": b"root",
            "/leading/file.py": b"leading",
        }
        seen_prefixes = []

        class _AsyncIter:
            def __init__(self, items):
                self._items = items

            async def __aiter__(self):
                for item in self._items:
                    yield item

        class FakeBlobClient:
            def __init__(self, name: str):
                self.name = name

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def download_blob(self, **kwargs):
                data = objects[self.name]
                return SimpleNamespace(
                    readinto=AsyncMock(side_effect=lambda f: f.write(data)),
                    download_to_stream=AsyncMock(side_effect=lambda f: f.write(data)),
                )

        class FakeContainerClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def list_blobs(self, name_starts_with=None, **kwargs):
                seen_prefixes.append(name_starts_with)
                items = [
                    SimpleNamespace(name=name)
                    for name in objects
                    if not name_starts_with or name.startswith(name_starts_with)
                ]
                return _AsyncIter(items)

            def get_blob_client(self, blob_name: str):
                return FakeBlobClient(blob_name)

        creds = AzureBlobStorageCredentials(connection_string="mock")
        creds.get_container_client = Mock(return_value=FakeContainerClient())
        return creds, seen_prefixes

    @pytest.mark.parametrize(
        ("base_folder", "from_folder"),
        [
            (None, "flows"),
            (None, "flows/"),
            ("flows", ""),
            ("flows/", ""),
            ("flows", None),
        ],
    )
    async def test_download_folder_to_path_excludes_siblings(
        self, tmp_path, base_folder, from_folder
    ):
        creds, seen_prefixes = self._make_credentials()
        target = tmp_path / "target"
        target.mkdir()

        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
            base_folder=base_folder,
        )
        await container.download_folder_to_path(from_folder, target)

        written = sorted(
            str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
        )
        assert seen_prefixes == ["flows/"]
        assert written == ["target/flow.py", "target/sub/flow.py"]

    @pytest.mark.parametrize(
        ("base_folder", "from_path"),
        [
            (None, "flows"),
            (None, "flows/"),
            ("flows", None),
            ("flows", ""),
        ],
    )
    async def test_get_directory_excludes_siblings(
        self, tmp_path, base_folder, from_path
    ):
        creds, seen_prefixes = self._make_credentials()
        target = tmp_path / "target"
        target.mkdir()

        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
            base_folder=base_folder,
        )
        await container.get_directory(from_path, str(target))

        written = sorted(
            str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
        )
        assert seen_prefixes == ["flows/"]
        assert written == ["target/flow.py", "target/sub/flow.py"]

    def test_get_directory_sync_excludes_siblings(self, tmp_path):
        creds, seen_prefixes = self._make_credentials()
        target = tmp_path / "target"
        target.mkdir()

        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
        )
        container.get_directory("flows", str(target))

        written = sorted(
            str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
        )
        assert seen_prefixes == ["flows/"]
        assert written == ["target/flow.py", "target/sub/flow.py"]

    @pytest.mark.parametrize("from_folder", ["", None, "."])
    async def test_download_folder_to_path_container_root(self, tmp_path, from_folder):
        creds, seen_prefixes = self._make_credentials()
        target = tmp_path / "target"
        target.mkdir()

        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
        )
        await container.download_folder_to_path(from_folder, target)

        written = sorted(
            str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()
        )
        assert seen_prefixes == [""]
        assert written == [
            "flows-old/flow.py",
            "flows.py",
            "flows/flow.py",
            "flows/sub/flow.py",
            "leading/file.py",
            "root.py",
        ]

    async def test_leading_slash_base_folder_preserved(self, tmp_path):
        objects = {
            "/flows/flow.py": b"leading-slash",
            "/flows-old/flow.py": b"leading-slash-sibling",
            "flows/flow.py": b"no-leading-slash",
        }
        seen_prefixes = []

        class _AsyncIter:
            def __init__(self, items):
                self._items = items

            async def __aiter__(self):
                for item in self._items:
                    yield item

        class FakeBlobClient:
            def __init__(self, name: str):
                self.name = name

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def download_blob(self, **kwargs):
                data = objects[self.name]
                return SimpleNamespace(
                    readinto=AsyncMock(side_effect=lambda f: f.write(data)),
                    download_to_stream=AsyncMock(side_effect=lambda f: f.write(data)),
                )

        class FakeContainerClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def list_blobs(self, name_starts_with=None, **kwargs):
                seen_prefixes.append(name_starts_with)
                items = [
                    SimpleNamespace(name=name)
                    for name in objects
                    if not name_starts_with or name.startswith(name_starts_with)
                ]
                return _AsyncIter(items)

            def get_blob_client(self, blob_name: str):
                return FakeBlobClient(blob_name)

        creds = AzureBlobStorageCredentials(connection_string="mock")
        creds.get_container_client = Mock(return_value=FakeContainerClient())

        target = tmp_path / "target"
        target.mkdir()
        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
            base_folder="/flows",
        )
        await container.download_folder_to_path("", target)

        assert seen_prefixes == ["/flows/"]
        assert sorted(
            str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
        ) == ["target/flow.py"]
        assert (target / "flow.py").read_bytes() == b"leading-slash"

    async def test_slash_base_folder_preserved(self, tmp_path):
        objects = {
            "/flow.py": b"slash-prefixed",
            "flow.py": b"unprefixed",
        }
        seen_prefixes = []

        class _AsyncIter:
            def __init__(self, items):
                self._items = items

            async def __aiter__(self):
                for item in self._items:
                    yield item

        class FakeBlobClient:
            def __init__(self, name: str):
                self.name = name

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def download_blob(self, **kwargs):
                data = objects[self.name]
                return SimpleNamespace(
                    readinto=AsyncMock(side_effect=lambda f: f.write(data)),
                    download_to_stream=AsyncMock(side_effect=lambda f: f.write(data)),
                )

        class FakeContainerClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def list_blobs(self, name_starts_with=None, **kwargs):
                seen_prefixes.append(name_starts_with)
                items = [
                    SimpleNamespace(name=name)
                    for name in objects
                    if not name_starts_with or name.startswith(name_starts_with)
                ]
                return _AsyncIter(items)

            def get_blob_client(self, blob_name: str):
                return FakeBlobClient(blob_name)

        creds = AzureBlobStorageCredentials(connection_string="mock")
        creds.get_container_client = Mock(return_value=FakeContainerClient())

        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
            base_folder="/",
        )

        for idx, from_arg in enumerate([None, "", ".", "/"]):
            target_get = tmp_path / f"target_get_{idx}"
            target_get.mkdir()
            await container.get_directory(from_path=from_arg, local_path=target_get)
            assert (target_get / "flow.py").read_bytes() == b"slash-prefixed"
            assert sorted(
                str(p.relative_to(target_get))
                for p in target_get.rglob("*")
                if p.is_file()
            ) == ["flow.py"]

        for idx, from_arg in enumerate(["", ".", "/"]):
            target_dl = tmp_path / f"target_dl_{idx}"
            target_dl.mkdir()
            await container.download_folder_to_path(from_arg, target_dl)
            assert (target_dl / "flow.py").read_bytes() == b"slash-prefixed"
            assert sorted(
                str(p.relative_to(target_dl))
                for p in target_dl.rglob("*")
                if p.is_file()
            ) == ["flow.py"]

        assert seen_prefixes == ["/"] * 7

    async def test_multiple_trailing_slashes_preserved(self, tmp_path):
        objects = {
            "flows//flow.py": b"double-slash",
            "flows/flow.py": b"single-slash",
        }
        seen_prefixes = []

        class _AsyncIter:
            def __init__(self, items):
                self._items = items

            async def __aiter__(self):
                for item in self._items:
                    yield item

        class FakeBlobClient:
            def __init__(self, name: str):
                self.name = name

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def download_blob(self, **kwargs):
                data = objects[self.name]
                return SimpleNamespace(
                    readinto=AsyncMock(side_effect=lambda f: f.write(data)),
                    download_to_stream=AsyncMock(side_effect=lambda f: f.write(data)),
                )

        class FakeContainerClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def list_blobs(self, name_starts_with=None, **kwargs):
                seen_prefixes.append(name_starts_with)
                items = [
                    SimpleNamespace(name=name)
                    for name in objects
                    if not name_starts_with or name.startswith(name_starts_with)
                ]
                return _AsyncIter(items)

            def get_blob_client(self, blob_name: str):
                return FakeBlobClient(blob_name)

        creds = AzureBlobStorageCredentials(connection_string="mock")
        creds.get_container_client = Mock(return_value=FakeContainerClient())

        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
            base_folder="flows//",
        )

        target_get = tmp_path / "target_get"
        target_get.mkdir()
        await container.get_directory(local_path=target_get)
        assert (target_get / "flow.py").read_bytes() == b"double-slash"
        assert sorted(
            str(p.relative_to(target_get)) for p in target_get.rglob("*") if p.is_file()
        ) == ["flow.py"]

        assert seen_prefixes == ["flows//"]

    @pytest.mark.parametrize("from_path", [None, "", ".", "./"])
    async def test_dot_slash_base_folder_preserved(self, tmp_path, from_path):
        objects = {
            "./flow.py": b"dot-slash",
            "flow.py": b"unprefixed",
        }
        seen_prefixes = []

        class _AsyncIter:
            def __init__(self, items):
                self._items = items

            async def __aiter__(self):
                for item in self._items:
                    yield item

        class FakeBlobClient:
            def __init__(self, name: str):
                self.name = name

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def download_blob(self, **kwargs):
                data = objects[self.name]
                return SimpleNamespace(
                    readinto=AsyncMock(side_effect=lambda f: f.write(data)),
                    download_to_stream=AsyncMock(side_effect=lambda f: f.write(data)),
                )

        class FakeContainerClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def list_blobs(self, name_starts_with=None, **kwargs):
                seen_prefixes.append(name_starts_with)
                items = [
                    SimpleNamespace(name=name)
                    for name in objects
                    if not name_starts_with or name.startswith(name_starts_with)
                ]
                return _AsyncIter(items)

            def get_blob_client(self, blob_name: str):
                return FakeBlobClient(blob_name)

        creds = AzureBlobStorageCredentials(connection_string="mock")
        creds.get_container_client = Mock(return_value=FakeContainerClient())

        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
            base_folder="./",
        )

        target_get = tmp_path / "target_get"
        target_get.mkdir()
        await container.get_directory(from_path=from_path, local_path=target_get)
        assert (target_get / "flow.py").read_bytes() == b"dot-slash"
        assert sorted(
            str(p.relative_to(target_get)) for p in target_get.rglob("*") if p.is_file()
        ) == ["flow.py"]

        assert seen_prefixes == ["./"]

    async def test_root_download_collision_raises(self, tmp_path):
        objects = {
            "/flow.py": b"slash-prefixed",
            "flow.py": b"unprefixed",
        }

        class _AsyncIter:
            def __init__(self, items):
                self._items = items

            async def __aiter__(self):
                for item in self._items:
                    yield item

        class FakeBlobClient:
            def __init__(self, name: str):
                self.name = name

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def download_blob(self, **kwargs):
                data = objects[self.name]
                return SimpleNamespace(
                    readinto=AsyncMock(side_effect=lambda f: f.write(data)),
                    download_to_stream=AsyncMock(side_effect=lambda f: f.write(data)),
                )

        class FakeContainerClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def list_blobs(self, name_starts_with=None, **kwargs):
                items = [
                    SimpleNamespace(name=name)
                    for name in objects
                    if not name_starts_with or name.startswith(name_starts_with)
                ]
                return _AsyncIter(items)

            def get_blob_client(self, blob_name: str):
                return FakeBlobClient(blob_name)

        creds = AzureBlobStorageCredentials(connection_string="mock")
        creds.get_container_client = Mock(return_value=FakeContainerClient())

        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
        )

        target = tmp_path / "target"
        target.mkdir()
        with pytest.raises(ValueError, match="collides with blob"):
            await container.download_folder_to_path("", target)
        assert list(target.rglob("*")) == []

    @pytest.mark.parametrize(
        ("base_folder", "expected_key", "expected_prefix"),
        [
            ("flows//", "flows/flow.py", "flows/"),
            ("./flows/", "flows/flow.py", "flows/"),
            (".", "flow.py", ""),
        ],
    )
    async def test_upload_download_round_trip_and_object_reads(
        self, tmp_path, base_folder, expected_key, expected_prefix
    ):
        objects = {"flows-old/flow.py": b"sibling"}
        seen_prefixes = []

        class _AsyncIter:
            def __init__(self, items):
                self._items = items

            async def __aiter__(self):
                for item in self._items:
                    yield item

        class FakeBlobClient:
            def __init__(self, name: str):
                self.name = name

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def upload_blob(self, data, **kwargs):
                objects[self.name] = data if isinstance(data, bytes) else data.read()

            async def download_blob(self, **kwargs):
                data = objects[self.name]
                return SimpleNamespace(
                    readinto=AsyncMock(side_effect=lambda f: f.write(data)),
                    download_to_stream=AsyncMock(side_effect=lambda f: f.write(data)),
                )

        class FakeContainerClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def list_blobs(self, name_starts_with=None, **kwargs):
                seen_prefixes.append(name_starts_with)
                items = [
                    SimpleNamespace(name=name)
                    for name in objects
                    if not name_starts_with or name.startswith(name_starts_with)
                ]
                return _AsyncIter(items)

            def get_blob_client(self, blob_name: str):
                return FakeBlobClient(blob_name)

        creds = AzureBlobStorageCredentials(connection_string="mock")
        creds.get_container_client = Mock(return_value=FakeContainerClient())
        creds.get_blob_client = Mock(
            side_effect=lambda container, blob: FakeBlobClient(blob)
        )

        src = tmp_path / "src"
        src.mkdir()
        (src / "flow.py").write_bytes(b"uploaded-flow")
        (src / "sub").mkdir()
        (src / "sub" / "nested.py").write_bytes(b"nested-flow")

        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
            base_folder=base_folder,
        )

        await container.upload_from_folder(src, "")
        assert expected_key in objects

        dst_dl = tmp_path / "dst_dl"
        dst_dl.mkdir()
        await container.download_folder_to_path("", dst_dl)
        assert (dst_dl / "flow.py").read_bytes() == b"uploaded-flow"
        assert (dst_dl / "sub" / "nested.py").read_bytes() == b"nested-flow"
        if expected_prefix:
            assert not (dst_dl / "flows-old").exists()

        dst_sub = tmp_path / "dst_sub"
        dst_sub.mkdir()
        await container.get_directory("sub", local_path=dst_sub)
        assert (dst_sub / "nested.py").read_bytes() == b"nested-flow"

        await container.write_path("result.json", b'{"ok": true}')
        expected_result_key = (
            f"{expected_prefix}result.json" if expected_prefix else "result.json"
        )
        assert expected_result_key in objects
        assert await container.read_path("result.json") == b'{"ok": true}'

        assert seen_prefixes[0] == expected_prefix
        assert seen_prefixes[1] == (
            f"{expected_prefix}sub/" if expected_prefix else "sub/"
        )

    async def test_put_directory_dot_slash_round_trip_with_base_folder(self, tmp_path):
        objects = {"flows-old/flow.py": b"sibling"}
        seen_prefixes = []

        class _AsyncIter:
            def __init__(self, items):
                self._items = items

            async def __aiter__(self):
                for item in self._items:
                    yield item

        class FakeBlobClient:
            def __init__(self, name: str):
                self.name = name

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def upload_blob(self, data, **kwargs):
                objects[self.name] = data if isinstance(data, bytes) else data.read()

            async def download_blob(self, **kwargs):
                data = objects[self.name]
                return SimpleNamespace(
                    readinto=AsyncMock(side_effect=lambda f: f.write(data)),
                    download_to_stream=AsyncMock(side_effect=lambda f: f.write(data)),
                )

        class FakeContainerClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def list_blobs(self, name_starts_with=None, **kwargs):
                seen_prefixes.append(name_starts_with)
                items = [
                    SimpleNamespace(name=name)
                    for name in objects
                    if not name_starts_with or name.startswith(name_starts_with)
                ]
                return _AsyncIter(items)

            def get_blob_client(self, blob_name: str):
                return FakeBlobClient(blob_name)

        creds = AzureBlobStorageCredentials(connection_string="mock")
        creds.get_container_client = Mock(return_value=FakeContainerClient())
        creds.get_blob_client = Mock(
            side_effect=lambda container, blob: FakeBlobClient(blob)
        )

        src = tmp_path / "src"
        src.mkdir()
        (src / "flow.py").write_bytes(b"uploaded-flow")

        container = AzureBlobStorageContainer(
            container_name="container",
            credentials=creds,
            base_folder="flows",
        )

        await container.put_directory(local_path=src, to_path="./")
        assert "flows/flow.py" in objects

        dst = tmp_path / "dst"
        dst.mkdir()
        await container.get_directory("./", local_path=dst)
        assert (dst / "flow.py").read_bytes() == b"uploaded-flow"
        assert sorted(
            str(p.relative_to(dst)) for p in dst.rglob("*") if p.is_file()
        ) == ["flow.py"]
        assert seen_prefixes == ["flows/"]
